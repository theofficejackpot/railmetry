#!/usr/bin/env Rscript
# Fit leak-free Stage 4 NB + HSM Empirical Bayes predictions across 4 non-overlapping 4-year
# rolling origins (2010-2013, 2014-2017, 2018-2021, 2022-2025) plus one 10-year long-horizon
# origin (2016-2025), writing per-origin CSVs to the requested output directory.

suppressPackageStartupMessages({
  library(railmetry)
  library(DBI)
  library(dplyr)
  library(MASS)
  library(jsonlite)
  library(parallel)
})

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 1 || !nzchar(args[1])) {
  stop("Usage: Rscript fit_rolling_origins.R <output_dir>")
}
out_dir <- args[1]
dir.create(out_dir, recursive = TRUE, showWarnings = FALSE)

con <- rk_connect()

origins <- list(
  list(name = "origin_2009", train_snap = "2002-12-31", tr_s = 2003L, tr_e = 2009L,
       alloc_snap = "2009-12-31", te_s = 2010L, te_e = 2013L, regime = "2010-2013"),
  list(name = "origin_2013", train_snap = "2006-12-31", tr_s = 2007L, tr_e = 2013L,
       alloc_snap = "2013-12-31", te_s = 2014L, te_e = 2017L, regime = "2014-2017"),
  list(name = "origin_2017", train_snap = "2010-12-31", tr_s = 2011L, tr_e = 2017L,
       alloc_snap = "2017-12-31", te_s = 2018L, te_e = 2021L, regime = "2018-2021"),
  list(name = "origin_2021", train_snap = "2014-12-31", tr_s = 2015L, tr_e = 2021L,
       alloc_snap = "2021-12-31", te_s = 2022L, te_e = 2025L, regime = "2022-2025"),
  list(name = "long10_2015", train_snap = "2008-12-31", tr_s = 2009L, tr_e = 2015L,
       alloc_snap = "2015-12-31", te_s = 2016L, te_e = 2025L, regime = "2016-2025 (10-year)")
)

# Fetch yearly incident counts ONCE across all origins (sargable date range; replaces 15 scans).
all_inc <- dbGetQuery(con, "
  SELECT crossing_id, extract(year FROM incident_date)::int AS yr, count(*)::int AS n
  FROM clean.fra_crossing_incidents
  WHERE crossing_id IS NOT NULL
    AND incident_date >= DATE '2003-01-01' AND incident_date < DATE '2026-01-01'
  GROUP BY 1, 2
")

sum_inc <- function(y_start, y_end) {
  sub <- all_inc[all_inc$yr >= y_start & all_inc$yr <= y_end, , drop = FALSE]
  if (!nrow(sub)) return(setNames(integer(0), character(0)))
  agg <- stats::aggregate(n ~ crossing_id, data = sub, FUN = sum)
  setNames(as.integer(agg$n), agg$crossing_id)
}

# Fetch all required snapshot cutoffs ONCE in a single SQL query.
need_snaps <- unique(unlist(lapply(origins, function(o) c(o$train_snap, o$alloc_snap))))
snap_list_sql <- paste(sprintf("DATE '%s'", need_snaps), collapse = ", ")
all_snaps <- dbGetQuery(con, sprintf("
  SELECT *
  FROM mart.crossing_snapshots
  WHERE as_of_date IN (%s)
    AND is_open AND crossing_type = 'Public' AND crossing_position = 'At Grade'
    AND latitude IS NOT NULL AND longitude IS NOT NULL
  ORDER BY as_of_date, crossing_id
", snap_list_sql))
all_snaps$as_of_date <- as.character(all_snaps$as_of_date)
# Disconnect before fork() so libpq sockets are never shared across mclapply workers.
dbDisconnect(con)

pull_snap <- function(as_of, y_start, y_end) {
  df <- all_snaps[all_snaps$as_of_date == as_of, , drop = FALSE]
  ymap <- sum_inc(y_start, y_end)
  df$y <- as.integer(coalesce(unname(ymap[df$crossing_id]), 0L))
  df
}

prep <- function(df, years, ref = NULL) {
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
    y = as.numeric(df$y),
    years = years,
    log_trains = log1p(pmax(coalesce(df$trains_per_day, 0), 0)),
    log_aadt = log1p(pmax(coalesce(df$aadt, 0), 0)),
    aadt_missing = is.na(df$aadt),
    wd = mk_fac(df$wd_code, "wd"),
    max_speed = coalesce(df$max_timetable_speed, med_spd),
    speed_missing = is.na(df$max_timetable_speed),
    log_tracks = log1p(pmax(coalesce(df$main_tracks, 1), 0)),
    lanes = coalesce(df$traffic_lanes, 2),
    angle = mk_fac(df$crossing_angle, "angle"),
    dev = mk_fac(df$development_type, "dev"),
    hwy_near = mk_fac(df$highway_near, "hwy_near"),
    paved = mk_fac(df$highway_paved, "paved"),
    stringsAsFactors = FALSE
  )
  attr(out, "ref") <- list(med_spd = med_spd, levels = lapply(Filter(is.factor, out), levels))
  out
}

fit_one_origin <- function(o) {
  n_tr_yrs <- o$tr_e - o$tr_s + 1L
  n_te_yrs <- o$te_e - o$te_s + 1L
  tr_raw <- pull_snap(o$train_snap, o$tr_s, o$tr_e)
  te_raw <- pull_snap(o$alloc_snap, o$te_s, o$te_e)
  if (nrow(tr_raw) == 0L || nrow(te_raw) == 0L) {
    stop(sprintf(
      "Missing crossing snapshot for %s (train=%s: %d rows, alloc=%s: %d rows). Run: railmetry build-crossing-snapshots --all-origins",
      o$name, o$train_snap, nrow(tr_raw), o$alloc_snap, nrow(te_raw)
    ))
  }
  # Training crash history at each allocation-cutoff crossing (reuses hoisted all_inc)
  tr_map <- sum_inc(o$tr_s, o$tr_e)
  te_raw$y_hist <- as.integer(coalesce(unname(tr_map[te_raw$crossing_id]), 0L))

  tr <- prep(tr_raw, n_tr_yrs)
  te <- prep(te_raw, n_te_yrs, ref = attr(tr, "ref"))
  base_feats <- c("log_trains", "log_aadt", "aadt_missing", "wd", "max_speed", "speed_missing",
                  "log_tracks", "lanes", "angle", "dev", "hwy_near", "paved")
  feats <- Filter(function(v) {
    col <- tr[[v]]
    if (is.factor(col)) nlevels(droplevels(col)) > 1
    else if (is.logical(col)) sum(col, na.rm = TRUE) >= 50 && sum(!col, na.rm = TRUE) >= 50
    else TRUE
  }, base_feats)
  f <- as.formula(paste("y ~", paste(c(feats, "offset(log(years))"), collapse = " + ")))
  pois <- glm(f, family = poisson(), data = tr)
  nb <- glm.nb(f, data = tr, etastart = pois$linear.predictors, control = glm.control(maxit = 100))
  te1 <- te; te1$years <- 1
  pred_nb <- as.numeric(predict(nb, te1, type = "response"))
  theta <- as.numeric(nb$theta)
  beta_aadt <- unname(coef(nb)["log_aadt"])
  beta_aadt <- if (is.na(beta_aadt)) 0.25 else as.numeric(beta_aadt)
  w_eb <- 1 / (1 + (n_tr_yrs * pred_nb) / theta)
  pred_eb <- w_eb * pred_nb + (1 - w_eb) * (te_raw$y_hist / n_tr_yrs)

  out_df <- data.frame(
    crossing_id = te_raw$crossing_id,
    state = coalesce(te_raw$state, "Unknown"),
    latitude = te_raw$latitude,
    longitude = te_raw$longitude,
    trains_per_day = te_raw$trains_per_day,
    aadt = te_raw$aadt,
    wd_code = coalesce(te_raw$wd_code, "Unknown"),
    highway_near = coalesce(te_raw$highway_near, ""),
    y_train = te_raw$y_hist,
    y_test = te_raw$y,
    pred_nb = pred_nb,
    pred_eb = pred_eb,
    stringsAsFactors = FALSE
  )
  csv_path <- file.path(out_dir, paste0(o$name, ".csv"))
  write.csv(out_df, csv_path, row.names = FALSE)

  cal_ratio <- sum(n_te_yrs * pred_eb) / max(sum(te_raw$y), 1)
  list(
    log_line = sprintf("  %-12s | train=%s (%d-%d, n=%d) | alloc=%s (n=%d) | test=%d-%d (inc=%d) | theta=%.3f | beta_aadt=%.3f | cal=%.3f\n",
                       o$name, o$train_snap, o$tr_s, o$tr_e, nrow(tr_raw), o$alloc_snap, nrow(te_raw),
                       o$te_s, o$te_e, sum(te_raw$y), theta, beta_aadt, cal_ratio),
    meta = c(o, list(n_train = nrow(tr_raw), n_alloc = nrow(te_raw),
                     inc_train = sum(tr_raw$y), inc_test = sum(te_raw$y),
                     nb_theta = theta, beta_aadt = beta_aadt,
                     cal_ratio = round(cal_ratio, 3),
                     csv = csv_path))
  )
}

dc <- parallel::detectCores(logical = TRUE)
if (is.na(dc)) dc <- 1L
n_cores <- max(1L, min(length(origins), dc - 1L, 5L))
origin_res <- if (.Platform$OS.type == "unix" && n_cores > 1L) {
  parallel::mclapply(origins, fit_one_origin, mc.cores = n_cores)
} else {
  lapply(origins, fit_one_origin)
}
failed <- vapply(origin_res, function(x) is.null(x) || inherits(x, "try-error"), logical(1))
if (any(failed)) {
  msgs <- vapply(which(failed), function(idx) {
    x <- origin_res[[idx]]
    lbl <- origins[[idx]]$name
    if (is.null(x)) {
      sprintf("%s: worker returned NULL (likely killed or crashed)", lbl)
    } else {
      cond <- attr(x, "condition")
      msg <- if (!is.null(cond)) conditionMessage(cond) else as.character(x)[1]
      sprintf("%s: %s", lbl, trimws(msg))
    }
  }, character(1))
  stop("Rolling-origin worker(s) failed:\n", paste(msgs, collapse = "\n"))
}
meta <- list()
for (idx in seq_along(origins)) {
  r <- origin_res[[idx]]
  cat(r$log_line)
  meta[[origins[[idx]]$name]] <- r$meta
}
writeLines(toJSON(meta, auto_unbox = TRUE, pretty = TRUE), file.path(out_dir, "manifest.json"))
