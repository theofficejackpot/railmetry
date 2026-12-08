#!/usr/bin/env Rscript
# Fit and persist versioned crossing risk models (Stages 1-4) into mart.model_run,
# mart.crossing_model_eval, and mart.crossing_model_scores.
#
# Stages 2, 3, and 4 are evaluated on the IDENTICAL 2021-12-31 public at-grade test population
# (n ~ 127K) with paired bootstrap 95% CIs (B = 500) and county-clustered sandwich SEs on NB.
# Stage 1 (original all-open current snapshot, n ~ 242K) is stored separately to document what
# the original setup reported before the population and look-ahead fixes.

suppressPackageStartupMessages({
  library(railmetry)
  library(DBI)
  library(dplyr)
  library(MASS)
  library(xgboost)
  library(jsonlite)
  library(parallel)
})

con <- rk_connect()

data_as_of <- as.character(dbGetQuery(con, "SELECT max(revision_date)::date AS d FROM clean.fra_crossing_inventory")$d)
if (is.na(data_as_of) || !nzchar(data_as_of)) data_as_of <- as.character(Sys.Date())

train_years <- 2015:2021
test_years  <- 2022:2025
n_train_yrs <- length(train_years)
n_test_yrs  <- length(test_years)

# Hoist training-period incident lookup ONCE (sargable date bounds, avoids 3 identical scans).
tr_inc_all <- dbGetQuery(con, sprintf("
  SELECT crossing_id, count(*)::int AS y_tr
  FROM clean.fra_crossing_incidents
  WHERE crossing_id IS NOT NULL
    AND incident_date >= DATE '%d-01-01' AND incident_date < DATE '%d-01-01'
  GROUP BY 1
", min(train_years), max(train_years) + 1L))
y_tr_map <- setNames(as.integer(tr_inc_all$y_tr), tr_inc_all$crossing_id)

# County lookup for cluster-robust SEs (2,894 US counties, 99.99% coverage on public at-grade)
county_map <- dbGetQuery(con, "
  SELECT DISTINCT ON (crossing_id)
    crossing_id,
    COALESCE(state, '') || '::' || COALESCE(county_name, '') AS county_cluster
  FROM clean.fra_crossing_inventory
  ORDER BY crossing_id, revision_date DESC NULLS LAST
")

pull_snapshot <- function(as_of, y_start, y_end) {
  df <- dbGetQuery(con, sprintf("
    WITH inc AS (
      SELECT crossing_id, count(*)::int AS y
      FROM clean.fra_crossing_incidents
      WHERE crossing_id IS NOT NULL
        AND incident_date >= DATE '%d-01-01' AND incident_date < DATE '%d-01-01'
      GROUP BY 1
    )
    SELECT s.*, COALESCE(inc.y, 0)::int AS y
    FROM mart.crossing_snapshots s
    LEFT JOIN inc USING (crossing_id)
    WHERE s.as_of_date = '%s'
      AND s.is_open AND s.crossing_type = 'Public' AND s.crossing_position = 'At Grade'
      AND s.latitude IS NOT NULL AND s.longitude IS NOT NULL
    ORDER BY s.crossing_id
  ", y_start, y_end + 1L, as_of))
  left_join(df, county_map, by = "crossing_id")
}

# For Stage 2 (apples-to-apples look-ahead check): score the EXACT 2021-12-31 test crossing IDs
# using their 2099-12-31 (current) feature values.
pull_current_for_ids <- function(ids_df) {
  cur_all <- dbGetQuery(con, "SELECT * FROM mart.crossing_snapshots WHERE as_of_date = '2099-12-31'")
  # Join onto the exact test ordering; fall back to 2021-12-31 row if any ID absent from current
  m <- left_join(ids_df[, c("crossing_id", "y", "county_cluster")], cur_all, by = "crossing_id")
  miss <- is.na(m$latitude) | is.na(m$longitude)
  if (any(miss)) {
    for (col in setdiff(names(cur_all), "crossing_id")) {
      m[[col]][miss] <- ids_df[[col]][miss]
    }
  }
  m
}

prep_frame <- function(df, years, rich = FALSE, ref = NULL) {
  med_spd <- if (is.null(ref)) median(df$max_timetable_speed, na.rm = TRUE) else ref$med_spd
  mk_fac <- function(x, nm) {
    x <- ifelse(is.na(x) | x == "", "Unknown", as.character(x))
    if (is.null(ref)) {
      tb <- sort(table(x), decreasing = TRUE)
      keep <- names(tb)[tb >= 200]
      if (!length(keep)) keep <- names(tb)[1]
      factor(ifelse(x %in% keep, x, keep[1]), levels = keep)
    } else {
      lv <- ref$levels[[nm]]
      factor(ifelse(x %in% lv, x, lv[1]), levels = lv)
    }
  }
  out <- data.frame(
    crossing_id = df$crossing_id,
    state = df$state,
    county_cluster = ifelse(is.na(df$county_cluster) | df$county_cluster == "::",
                            paste0(df$state, "::unknown"), df$county_cluster),
    y = as.numeric(df$y),
    years = years,
    latitude = df$latitude,
    longitude = df$longitude,
    trains_per_day = df$trains_per_day,
    aadt = df$aadt,
    log_trains = log1p(pmax(coalesce(df$trains_per_day, 0), 0)),
    log_aadt = log1p(pmax(coalesce(df$aadt, 0), 0)),
    aadt_missing = is.na(df$aadt),
    wd = mk_fac(df$wd_code, "wd"),
    stringsAsFactors = FALSE
  )
  if (rich) {
    out$max_speed     <- coalesce(df$max_timetable_speed, med_spd)
    out$speed_missing <- is.na(df$max_timetable_speed)
    out$log_tracks    <- log1p(pmax(coalesce(df$main_tracks, 1), 0))
    out$lanes         <- coalesce(df$traffic_lanes, 2)
    out$angle         <- mk_fac(df$crossing_angle, "angle")
    out$dev           <- mk_fac(df$development_type, "dev")
    out$hwy_near      <- mk_fac(df$highway_near, "hwy_near")
    out$paved         <- mk_fac(df$highway_paved, "paved")
  }
  attr(out, "ref") <- list(med_spd = med_spd, levels = lapply(Filter(is.factor, out), levels))
  out
}

poisson_dev <- function(mu_per_yr, y_test, yrs_test) {
  m <- pmax(mu_per_yr * yrs_test, 1e-9)
  2 * mean(ifelse(y_test > 0, y_test * log(y_test / m), 0) - (y_test - m))
}

fit_stage <- function(tr_raw, te_raw, rich = FALSE, nrounds = 300, seed = 42) {
  tr <- prep_frame(tr_raw, n_train_yrs, rich = rich)
  te <- prep_frame(te_raw, n_test_yrs, rich = rich, ref = attr(tr, "ref"))

  base_feats <- c("log_trains", "log_aadt", "aadt_missing", "wd")
  if (rich) {
    base_feats <- c(base_feats, "max_speed", "speed_missing", "log_tracks", "lanes",
                    "angle", "dev", "hwy_near", "paved")
  }
  # Drop constant/single-level or ultra-rare (<50 TRUE) terms to avoid complete separation
  feats <- Filter(function(v) {
    col <- tr[[v]]
    if (is.factor(col)) nlevels(droplevels(col)) > 1
    else if (is.logical(col)) sum(col, na.rm = TRUE) >= 50 && sum(!col, na.rm = TRUE) >= 50
    else TRUE
  }, base_feats)

  f <- as.formula(paste("y ~", paste(c(feats, "offset(log(years))"), collapse = " + ")))
  pois <- glm(f, family = poisson(), data = tr)
  nb   <- glm.nb(f, data = tr, etastart = pois$linear.predictors, control = glm.control(maxit = 100))
  disp <- rk_dispersion(pois)
  cl_se <- rk_cluster_se(nb, tr$county_cluster)

  xgb_f <- as.formula(paste("~", paste(c(feats, "latitude", "longitude"), collapse = " + "), "- 1"))
  Xtr <- model.matrix(xgb_f, data = model.frame(xgb_f, data = tr, na.action = stats::na.pass))
  Xte <- model.matrix(xgb_f, data = model.frame(xgb_f, data = te, na.action = stats::na.pass))
  dc <- parallel::detectCores(logical = TRUE)
  if (is.na(dc)) dc <- 1L
  n_thr <- max(1L, min(8L, dc))
  set.seed(seed)
  xgb <- xgb.train(
    params = list(objective = "count:poisson", eta = 0.05, max_depth = 4, subsample = 0.8,
                  colsample_bytree = 0.8, min_child_weight = 5, nthread = n_thr),
    data = xgb.DMatrix(Xtr, label = tr$y), nrounds = nrounds, verbose = 0
  )

  te1 <- te; te1$years <- 1
  p_pois <- as.numeric(predict(pois, te1, type = "response"))
  p_nb   <- as.numeric(predict(nb,   te1, type = "response"))
  p_xgb  <- as.numeric(predict(xgb,  xgb.DMatrix(Xte))) / n_train_yrs
  bench  <- coalesce(te$trains_per_day, 0) * coalesce(te$aadt, 0)

  # Training-period crash history at every test crossing (reuses hoisted y_tr_map)
  y_train_for_te <- as.integer(coalesce(unname(y_tr_map[te$crossing_id]), 0L))

  beta_aadt <- unname(coef(nb)["log_aadt"])
  list(
    tr = tr, te = te, feats = feats,
    pois = p_pois, nb = p_nb, xgb = p_xgb, exposure_only = bench,
    y_train_for_te = y_train_for_te,
    dispersion = disp, nb_theta = as.numeric(nb$theta),
    beta_aadt = if (is.na(beta_aadt)) 0.25 else as.numeric(beta_aadt),
    deviance = c(
      pois = poisson_dev(p_pois, te$y, n_test_yrs),
      nb   = poisson_dev(p_nb,   te$y, n_test_yrs),
      xgb  = poisson_dev(p_xgb,  te$y, n_test_yrs)
    ),
    cluster_rr = cl_se,
    n_clusters = length(unique(tr$county_cluster)),
    n_train = nrow(tr), inc_train = sum(tr$y),
    n_test = nrow(te), inc_test = sum(te$y)
  )
}

cat("== Fitting Stage 1 (original current all-open baseline)\n")
panel_orig <- dbGetQuery(con, "SELECT * FROM mart.crossing_counts")
d1 <- rk_crossing_frame(panel_orig, train_years, test_years)
m1 <- rk_fit_crossing_models(d1)
p1 <- rk_predict_crossings(m1, d1)
ev1 <- rk_evaluate(p1, d1)

cat("== Loading snapshots for Stages 2-4 (identical 2021-12-31 public at-grade test population)\n")
cur_tr_raw  <- pull_snapshot("2099-12-31", min(train_years), max(train_years))
asof_tr_raw <- pull_snapshot("2014-12-31", min(train_years), max(train_years))
asof_te_raw <- pull_snapshot("2021-12-31", min(test_years),  max(test_years))
cur_te_same <- pull_current_for_ids(asof_te_raw)

stopifnot(identical(cur_te_same$crossing_id, asof_te_raw$crossing_id))

cat("== Fitting Stage 2 (current snapshot features, evaluated on identical 2021-12-31 test set)\n")
s2 <- fit_stage(cur_tr_raw, cur_te_same, rich = FALSE)

cat("== Fitting Stage 3 (as-of 2014->2021 snapshots, wd_code only)\n")
s3 <- fit_stage(asof_tr_raw, asof_te_raw, rich = FALSE)

cat("== Fitting Stage 4 (as-of 2014->2021 snapshots + structural Form 71 features)\n")
s4 <- fit_stage(asof_tr_raw, asof_te_raw, rich = TRUE)

cat("== Running paired bootstrap (B = 500) on identical test set (n =", nrow(asof_te_raw), ")\n")
boot <- rk_bootstrap_capture(
  scores = list(
    s2_xgb = s2$xgb, s2_nb = s2$nb, s2_pois = s2$pois, s2_exp = s2$exposure_only,
    s3_xgb = s3$xgb, s3_nb = s3$nb, s3_pois = s3$pois, s3_exp = s3$exposure_only,
    s4_xgb = s4$xgb, s4_nb = s4$nb, s4_pois = s4$pois, s4_exp = s4$exposure_only
  ),
  y = asof_te_raw$y,
  tops = c(0.01, 0.05, 0.10),
  pairs = list(
    c("s4_xgb", "s4_exp"),
    c("s4_nb",  "s4_exp"),
    c("s4_xgb", "s4_nb"),
    c("s4_xgb", "s3_xgb"),
    c("s2_xgb", "s3_xgb"),
    c("s4_xgb", "s2_xgb")
  ),
  B = 500, seed = 42
)

cat("\n=== Paired Bootstrap Capture (Top 10% & Top 1%, identical n =", nrow(asof_te_raw), ") ===\n")
print(boot$capture |> filter(top %in% c(0.01, 0.10), model %in% c("s2_xgb","s3_xgb","s3_exp","s4_xgb","s4_nb","s4_exp")) |>
        mutate(across(c(capture, ci_lo, ci_hi), ~ round(100 * .x, 2))))
cat("\n=== Paired Bootstrap Differences (pp, 95% CI) ===\n")
print(boot$diffs |> filter(top %in% c(0.01, 0.10)) |>
        mutate(across(c(diff, ci_lo, ci_hi), ~ round(100 * .x, 2))))

cat("\n=== Stage 4 NB Rate Ratios with County-Clustered 95% CIs (", s4$n_clusters, "counties) ===\n")
print(s4$cluster_rr |> filter(term != "(Intercept)") |>
        mutate(across(c(rr, ci_lo, ci_hi), ~ round(.x, 2)),
               se_inflate = round(se_cluster / se_naive, 2)) |>
        dplyr::select(term, rr, ci_lo, ci_hi, se_inflate), row.names = FALSE)

# Persist all 4 runs atomically into mart.model_run / mart.crossing_model_eval / mart.crossing_model_scores
persist_stage <- function(variant, stage_obj, boot_prefix, params_list, extra_metrics = list(), write_scores = FALSE) {
  b_cap <- boot$capture |> filter(startsWith(model, paste0(boot_prefix, "_"))) |>
    mutate(model = sub(paste0("^", boot_prefix, "_"), "", model),
           model = recode(model, exp = "exposure_only"))
  metrics <- c(
    list(
      n_train = stage_obj$n_train, inc_train = stage_obj$inc_train,
      n_test = stage_obj$n_test, inc_test = stage_obj$inc_test,
      dispersion = round(stage_obj$dispersion, 4),
      nb_theta = stage_obj$nb_theta,
      beta_aadt = stage_obj$beta_aadt,
      n_clusters = stage_obj$n_clusters,
      cluster_rr = stage_obj$cluster_rr,
      bootstrap_capture = b_cap
    ),
    extra_metrics
  )
  rid <- dbGetQuery(con, "
    INSERT INTO mart.model_run (model_family, variant, data_as_of, train_start, train_end, test_start, test_end, params, metrics)
    VALUES ('crossing_risk', $1, $2::date, $3, $4, $5, $6, $7::jsonb, $8::jsonb)
    RETURNING run_id
  ", params = list(
    variant, data_as_of, min(train_years), max(train_years), min(test_years), max(test_years),
    toJSON(params_list, auto_unbox = TRUE), toJSON(metrics, auto_unbox = TRUE, digits = 6)
  ))$run_id[1]

  for (i in seq_len(nrow(b_cap))) {
    r <- b_cap[i, ]
    dv <- if (r$model %in% names(stage_obj$deviance)) unname(stage_obj$deviance[[r$model]]) else NA_real_
    dbExecute(con, "
      INSERT INTO mart.crossing_model_eval
        (run_id, model, top_share, capture, poisson_deviance, dispersion, nb_theta, n_crossings, n_incidents_test)
      VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
    ", params = list(rid, r$model, r$top, r$capture, dv, stage_obj$dispersion, stage_obj$nb_theta,
                     stage_obj$n_test, stage_obj$inc_test))
  }

  if (write_scores) {
    sc <- data.frame(
      run_id = rep(rid, nrow(stage_obj$te)),
      crossing_id = stage_obj$te$crossing_id,
      state = stage_obj$te$state,
      latitude = stage_obj$te$latitude,
      longitude = stage_obj$te$longitude,
      trains_per_day = stage_obj$te$trains_per_day,
      aadt = stage_obj$te$aadt,
      y_train = stage_obj$y_train_for_te,
      y_test = as.integer(stage_obj$te$y),
      pred_pois = stage_obj$pois,
      pred_nb = stage_obj$nb,
      pred_xgb = stage_obj$xgb
    )
    dbWriteTable(con, Id(schema = "mart", table = "crossing_model_scores"), sc, append = TRUE, row.names = FALSE)
  }
  rid
}

dbWithTransaction(con, {
  dbExecute(con, "DELETE FROM mart.model_run WHERE model_family = 'crossing_risk'")

  # Stage 1 (original baseline)
  rid1 <- dbGetQuery(con, "
    INSERT INTO mart.model_run (model_family, variant, data_as_of, train_start, train_end, test_start, test_end, params, metrics)
    VALUES ('crossing_risk', 'stage1_original_all_open', $1::date, $2, $3, $4, $5, $6::jsonb, $7::jsonb)
    RETURNING run_id
  ", params = list(
    data_as_of, min(train_years), max(train_years), min(test_years), max(test_years),
    toJSON(list(population = "current_all_open", features = c("log_trains", "log_aadt", "aadt_missing", "signal", "gates")), auto_unbox = TRUE),
    toJSON(list(n_test = ev1$n_crossings, inc_test = ev1$n_incidents, dispersion = round(m1$dispersion, 4), nb_theta = round(m1$nb$theta, 4)), auto_unbox = TRUE)
  ))$run_id[1]
  dv1 <- setNames(ev1$deviance$poisson_deviance, ev1$deviance$model)
  for (i in seq_len(nrow(ev1$capture))) {
    r <- ev1$capture[i, ]
    dv <- if (r$model %in% names(dv1)) unname(dv1[[r$model]]) else NA_real_
    dbExecute(con, "
      INSERT INTO mart.crossing_model_eval
        (run_id, model, top_share, capture, poisson_deviance, dispersion, nb_theta, n_crossings, n_incidents_test)
      VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
    ", params = list(rid1, r$model, r$top, r$capture, dv, m1$dispersion, m1$nb$theta, ev1$n_crossings, ev1$n_incidents))
  }

  rid2 <- persist_stage(
    "stage2_current_public_atgrade", s2, "s2",
    list(population = "public_atgrade_2021_test_ids", feature_source = "current_2099", features = s2$feats)
  )
  rid3 <- persist_stage(
    "stage3_asof_public_atgrade", s3, "s3",
    list(population = "public_atgrade_asof", train_as_of = "2014-12-31", test_as_of = "2021-12-31", features = s3$feats)
  )
  rid4 <- persist_stage(
    "stage4_asof_structural", s4, "s4",
    list(population = "public_atgrade_asof", train_as_of = "2014-12-31", test_as_of = "2021-12-31", features = s4$feats, bootstrap_B = 500, se_cluster = "state_county"),
    extra_metrics = list(paired_bootstrap_diffs = boot$diffs),
    write_scores = TRUE
  )
  cat(sprintf("\nPersisted crossing_risk runs: stage1=%s, stage2=%s, stage3=%s, stage4=%s (with %d crossing scores)\n",
              as.character(rid1), as.character(rid2), as.character(rid3), as.character(rid4), nrow(s4$te)))
})
dbDisconnect(con)