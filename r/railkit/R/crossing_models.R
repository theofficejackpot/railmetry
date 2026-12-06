# Crossing incident count models: Poisson vs negative binomial vs gradient boosting.
#
# Design choices (each kept simple enough to explain):
# * Unit = open crossing. Outcome = incidents in a TRAIN window; evaluation = incidents in
#   LATER, HELD-OUT years. Random splits would leak: a crossing's own future is not available
#   when ranking crossings for next year's work plan.
# * Exposure enters as log(trains/day) and log(AADT) covariates. Their coefficients are
#   exposure elasticities (collision risk is roughly proportional to the product, i.e. both
#   near 1 on the log scale; the data decide). A fixed 1:1 offset on trains x vehicles would
#   force that and drop crossings with zero trains or missing AADT.
# * Offset = log(years in window), so counts in windows of different length are comparable.
# * Poisson assumes variance = mean. Crash counts are overdispersed (unmeasured site
#   differences), so Poisson standard errors are too small. Negative binomial adds a dispersion
#   parameter theta. We TEST overdispersion (Pearson chi2 / df) instead of assuming it.
# * Zero-inflation / hurdle models only if diagnostics show excess zeros AND there is a physical
#   reason; most crossings are simply low risk, which NB already handles.
# * XGBoost (Poisson objective) is for RANKING which crossings to fix first; NB is for
#   explaining WHY (interpretable, relative-risk coefficients).

#' Build the crossing modeling frame from the panel view
#' @param panel data frame from mart.crossing_counts (crossing_id, yr, incidents, ...)
#' @export
rk_crossing_frame <- function(panel, train_years, test_years) {
  stopifnot(length(intersect(train_years, test_years)) == 0, max(train_years) < min(test_years))
  collapse <- function(x, n = 6) {
    x[is.na(x) | x == ""] <- "Unknown"
    top <- names(sort(table(x), decreasing = TRUE))[seq_len(min(n, length(unique(x))))]
    factor(ifelse(x %in% top, x, "Other"))
  }
  # Defensive: bigint columns arrive as integer64, which breaks arithmetic.
  for (v in c("incidents", "yr")) panel[[v]] <- as.numeric(as.character(panel[[v]]))
  base <- panel[!duplicated(panel$crossing_id),
                c("crossing_id", "state", "latitude", "longitude", "trains_per_day", "aadt",
                  "signs_or_signals", "gate_configuration")]
  cnt <- function(yrs) {
    p <- panel[!is.na(panel$yr) & panel$yr %in% yrs, ]
    tapply(p$incidents, p$crossing_id, sum)
  }
  ytr <- cnt(train_years); yte <- cnt(test_years)
  base$y_train <- as.numeric(ytr[base$crossing_id]); base$y_train[is.na(base$y_train)] <- 0
  base$y_test  <- as.numeric(yte[base$crossing_id]); base$y_test[is.na(base$y_test)] <- 0
  base$years_train <- length(train_years)
  base$years_test  <- length(test_years)
  base$log_trains <- log1p(pmax(base$trains_per_day, 0))
  base$aadt_missing <- is.na(base$aadt)
  base$log_aadt <- log1p(pmax(ifelse(is.na(base$aadt), 0, base$aadt), 0))
  base$signal <- collapse(base$signs_or_signals)
  base$gates <- collapse(base$gate_configuration)
  base
}

#' Overdispersion check for a fitted Poisson GLM (Pearson chi2 / residual df; ~1 means fine)
#' @export
rk_dispersion <- function(fit) sum(stats::residuals(fit, "pearson")^2) / fit$df.residual

#' Fit Poisson, negative binomial, and XGBoost to the training window
#' @export
rk_fit_crossing_models <- function(d, nrounds = 300, seed = 42) {
  # Drop factors with a single level (cannot be estimated) so small/odd extracts still fit.
  cats <- Filter(function(v) nlevels(droplevels(d[[v]])) > 1, c("signal", "gates"))
  rhs <- paste(c("log_trains", "log_aadt", "aadt_missing", cats, "offset(log(years_train))"),
               collapse = " + ")
  f <- stats::as.formula(paste("y_train ~", rhs))
  pois <- stats::glm(f, family = stats::poisson(), data = d)
  nb <- MASS::glm.nb(f, data = d, control = stats::glm.control(maxit = 100))
  X <- stats::model.matrix(stats::as.formula(paste(
    "~", paste(c("log_trains", "log_aadt", "aadt_missing", cats, "latitude", "longitude"),
               collapse = " + "), "- 1")), data = d)
  set.seed(seed)
  dtrain <- xgboost::xgb.DMatrix(X, label = d$y_train)
  xgb <- xgboost::xgb.train(
    params = list(objective = "count:poisson", eta = 0.05, max_depth = 4, subsample = 0.8,
                  colsample_bytree = 0.8, min_child_weight = 5, nthread = 4),
    data = dtrain, nrounds = nrounds, verbose = 0)
  list(pois = pois, nb = nb, xgb = xgb, X = X, dispersion = rk_dispersion(pois))
}

#' Predicted incidents per year for every crossing, by model
#' @export
rk_predict_crossings <- function(m, d) {
  data.frame(
    crossing_id = d$crossing_id,
    pois = as.numeric(stats::predict(m$pois, d, type = "response")) / d$years_train,
    nb   = as.numeric(stats::predict(m$nb,   d, type = "response")) / d$years_train,
    # XGBoost is trained on window totals (no offset), so divide by window length -> per-year rate.
    xgb  = as.numeric(stats::predict(m$xgb, xgboost::xgb.DMatrix(m$X))) / d$years_train
  )
}

#' Held-out evaluation: ranking capture and count-fit
#'
#' capture@p = share of all held-out incidents that fall in the top p of crossings by predicted
#' risk (what a work plan cares about). Poisson deviance (per crossing-year) measures count fit.
#' A "trains x AADT" exposure-only ranking is the benchmark any model must beat.
#' @export
rk_evaluate <- function(pred, d, tops = c(0.01, 0.05, 0.10)) {
  y <- d$y_test; total <- sum(y)
  bench <- (d$trains_per_day %||% 0) * ifelse(is.na(d$aadt), 0, d$aadt)
  scores <- cbind(pred[c("pois", "nb", "xgb")], exposure_only = bench)
  cap <- do.call(rbind, lapply(names(scores), function(nm) {
    o <- order(scores[[nm]], decreasing = TRUE)
    data.frame(model = nm, top = tops,
               capture = vapply(tops, function(p) sum(y[o[seq_len(ceiling(p * length(y)))]]) / total, 0))
  }))
  dev <- function(mu) {
    mu <- pmax(mu * d$years_test, 1e-9)
    2 * mean(ifelse(y > 0, y * log(y / mu), 0) - (y - mu))
  }
  list(capture = cap,
       deviance = data.frame(model = c("pois", "nb", "xgb"),
                             poisson_deviance = c(dev(pred$pois), dev(pred$nb), dev(pred$xgb))),
       n_crossings = length(y), n_incidents = total)
}

`%||%` <- function(a, b) if (is.null(a)) b else a
