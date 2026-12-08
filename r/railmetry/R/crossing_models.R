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
  base$log_trains <- log1p(pmax(ifelse(is.na(base$trains_per_day), 0, base$trains_per_day), 0))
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
rk_fit_crossing_models <- function(d, nrounds = 300, seed = 42, nthread = 4L) {
  # Drop factors with a single level (cannot be estimated) so small/odd extracts still fit.
  cats <- Filter(function(v) nlevels(droplevels(d[[v]])) > 1, c("signal", "gates"))
  rhs <- paste(c("log_trains", "log_aadt", "aadt_missing", cats, "offset(log(years_train))"),
               collapse = " + ")
  f <- stats::as.formula(paste("y_train ~", rhs))
  pois <- stats::glm(f, family = stats::poisson(), data = d)
  nb <- if (length(pois$linear.predictors) == nrow(d)) {
    MASS::glm.nb(f, data = d, etastart = pois$linear.predictors,
                 control = stats::glm.control(maxit = 100))
  } else {
    MASS::glm.nb(f, data = d, control = stats::glm.control(maxit = 100))
  }
  xgb_formula <- stats::as.formula(paste(
    "~", paste(c("log_trains", "log_aadt", "aadt_missing", cats, "latitude", "longitude"),
               collapse = " + "), "- 1"))
  mf <- stats::model.frame(xgb_formula, data = d, na.action = stats::na.pass)
  xgb_terms <- attr(mf, "terms")
  xgb_xlevels <- stats::.getXlevels(xgb_terms, mf)
  X <- stats::model.matrix(xgb_terms, mf)
  set.seed(seed)
  dtrain <- xgboost::xgb.DMatrix(X, label = d$y_train)
  xgb <- xgboost::xgb.train(
    params = list(objective = "count:poisson", eta = 0.05, max_depth = 4, subsample = 0.8,
                  colsample_bytree = 0.8, min_child_weight = 5, nthread = as.integer(nthread)),
    data = dtrain, nrounds = nrounds, verbose = 0)
  list(pois = pois, nb = nb, xgb = xgb, X = X,
       xgb_terms = xgb_terms, xgb_xlevels = xgb_xlevels, xgb_cols = colnames(X),
       train_years = stats::median(d$years_train, na.rm = TRUE),
       dispersion = rk_dispersion(pois))
}

# Build an XGBoost design matrix aligned to the training columns of a fitted model.
xgb_design_matrix <- function(m, d) {
  mf <- stats::model.frame(m$xgb_terms, data = d, xlev = m$xgb_xlevels, na.action = stats::na.pass)
  X_new <- stats::model.matrix(m$xgb_terms, mf)
  if (!identical(colnames(X_new), m$xgb_cols)) {
    aligned <- matrix(0, nrow = nrow(X_new), ncol = length(m$xgb_cols),
                      dimnames = list(NULL, m$xgb_cols))
    common <- intersect(colnames(X_new), m$xgb_cols)
    if (length(common)) aligned[, common] <- X_new[, common, drop = FALSE]
    X_new <- aligned
  }
  X_new
}

#' Predicted incidents per year for every crossing, by model
#' @export
rk_predict_crossings <- function(m, d) {
  X_new <- if (!is.null(m$xgb_terms)) xgb_design_matrix(m, d) else m$X
  xgb_denom <- if (!is.null(m$train_years)) m$train_years else d$years_train
  data.frame(
    crossing_id = d$crossing_id,
    pois = as.numeric(stats::predict(m$pois, d, type = "response")) / d$years_train,
    nb   = as.numeric(stats::predict(m$nb,   d, type = "response")) / d$years_train,
    # XGBoost is trained on window totals (no offset), so divide by training window length -> per-year rate.
    xgb  = as.numeric(stats::predict(m$xgb, xgboost::xgb.DMatrix(X_new))) / xgb_denom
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
  trains <- if (is.null(d$trains_per_day)) 0 else ifelse(is.na(d$trains_per_day), 0, d$trains_per_day)
  bench <- trains * ifelse(is.na(d$aadt), 0, d$aadt)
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

#' Cluster-robust (HC1) standard errors and rate ratios for a fitted Poisson or NB GLM
#'
#' Crossings in the same county share unmeasured road, weather, and enforcement conditions, so
#' naive GLM standard errors are too optimistic. Uses `sandwich::vcovCL` when available and falls
#' back to the exact base-R Liang-Zeger / HC1 cluster sandwich.
#'
#' @param fit fitted `glm` or `MASS::glm.nb` object
#' @param cluster vector of cluster IDs aligned with the model rows (e.g. state + county)
#' @return data frame: term, estimate, se_naive, se_cluster, rr, ci_lo, ci_hi
#' @export
rk_cluster_se <- function(fit, cluster) {
  cluster <- as.character(cluster)
  cluster[is.na(cluster) | cluster == ""] <- "_missing_"
  if (requireNamespace("sandwich", quietly = TRUE)) {
    vc <- sandwich::vcovCL(fit, cluster = cluster, type = "HC1")
  } else {
    X <- stats::model.matrix(fit)
    y <- fit$y
    mu <- stats::fitted(fit)
    w_score <- if (!is.null(fit$theta)) 1 / (1 + mu / fit$theta) else rep(1, length(y))
    ef <- X * as.numeric((y - mu) * w_score)
    S <- rowsum(ef, cluster, reorder = FALSE)
    G <- nrow(S); N <- nrow(X); K <- ncol(X)
    adj <- (G / max(G - 1, 1)) * ((N - 1) / max(N - K, 1))
    B <- stats::vcov(fit)
    vc <- adj * (B %*% crossprod(S) %*% B)
  }
  est <- stats::coef(fit)
  se_n <- sqrt(diag(stats::vcov(fit)))
  se_c <- sqrt(pmax(diag(vc), 0))
  data.frame(
    term = names(est),
    estimate = as.numeric(est),
    se_naive = as.numeric(se_n),
    se_cluster = as.numeric(se_c),
    rr = exp(as.numeric(est)),
    ci_lo = exp(as.numeric(est) - 1.96 * as.numeric(se_c)),
    ci_hi = exp(as.numeric(est) + 1.96 * as.numeric(se_c)),
    stringsAsFactors = FALSE
  )
}

#' Paired bootstrap 95% confidence intervals for top-p incident capture and model differences
#'
#' Resamples test crossings with replacement (exact multinomial weights over pre-sorted score
#' rankings) so every model is evaluated on the identical bootstrap replicate.
#'
#' @param scores named list of numeric score vectors (all same length as `y`)
#' @param y numeric vector of held-out incident counts
#' @param tops numeric vector of top-share cutoffs (e.g. c(0.01, 0.05, 0.10))
#' @param pairs optional list of length-2 character vectors `c(a, b)` for paired difference `a - b`
#' @param B number of bootstrap replicates
#' @param seed RNG seed
#' @return list(capture = data.frame, diffs = data.frame)
#' @export
rk_bootstrap_capture <- function(scores, y, tops = c(0.01, 0.05, 0.10), pairs = list(),
                                 B = 500, seed = 42) {
  n <- length(y)
  stopifnot(n > 0, sum(y) > 0, length(scores) >= 1)
  nms <- names(scores)
  ords <- lapply(scores, function(s) order(s, decreasing = TRUE))
  ys_ord <- lapply(ords, function(o) y[o])
  targets <- ceiling(tops * n)

  # Point estimates
  pt <- matrix(NA_real_, nrow = length(nms), ncol = length(tops), dimnames = list(nms, NULL))
  tot0 <- sum(y)
  for (m in seq_along(nms)) {
    cs <- cumsum(ys_ord[[m]])
    pt[m, ] <- cs[targets] / tot0
  }

  # Exact bootstrap using multinomial draw counts over pre-sorted indices (zero re-sorting).
  # Only prefix `lim` (~1.15x max target) is scanned on the fast path; falls back to full vector
  # if a rare replicate has fewer than max(targets) total weight in the prefix (bit-identical).
  nz <- which(y > 0)
  y_nz <- y[nz]
  max_tgt <- max(targets)
  lim <- min(n, as.integer(ceiling(max_tgt * 1.15)) + 32L)
  ords_pre <- lapply(ords, `[`, seq_len(lim))
  ys_pre <- lapply(ys_ord, `[`, seq_len(lim))

  set.seed(seed)
  boot_vals <- array(NA_real_, dim = c(B, length(nms), length(tops)), dimnames = list(NULL, nms, NULL))
  for (b in seq_len(B)) {
    w <- tabulate(sample.int(n, n, replace = TRUE), nbins = n)
    tot_b <- sum(w[nz] * y_nz)
    if (tot_b <= 0) next
    for (m in seq_along(nms)) {
      wo <- w[ords_pre[[m]]]
      cs_n <- cumsum(wo)
      if (cs_n[lim] >= max_tgt) {
        yo <- ys_pre[[m]]
      } else {
        wo <- w[ords[[m]]]
        yo <- ys_ord[[m]]
        cs_n <- cumsum(wo)
      }
      cs_y <- cumsum(wo * yo)
      ks <- findInterval(targets - 1L, cs_n) + 1L
      prev_n <- ifelse(ks > 1L, cs_n[pmax(ks - 1L, 1L)], 0)
      prev_y <- ifelse(ks > 1L, cs_y[pmax(ks - 1L, 1L)], 0)
      boot_vals[b, m, ] <- (prev_y + (targets - prev_n) * yo[ks]) / tot_b
    }
  }

  cap_rows <- list()
  for (m in seq_along(nms)) {
    for (t_i in seq_along(tops)) {
      v <- boot_vals[, m, t_i]
      qs <- stats::quantile(v, c(0.025, 0.975), na.rm = TRUE, names = FALSE)
      cap_rows[[length(cap_rows) + 1L]] <- data.frame(
        model = nms[m], top = tops[t_i], capture = pt[m, t_i],
        ci_lo = qs[1], ci_hi = qs[2], stringsAsFactors = FALSE
      )
    }
  }

  diff_rows <- list()
  for (pr in pairs) {
    a <- pr[1]; b_nm <- pr[2]
    for (t_i in seq_along(tops)) {
      d_pt <- pt[a, t_i] - pt[b_nm, t_i]
      d_v <- boot_vals[, a, t_i] - boot_vals[, b_nm, t_i]
      qs <- stats::quantile(d_v, c(0.025, 0.975), na.rm = TRUE, names = FALSE)
      diff_rows[[length(diff_rows) + 1L]] <- data.frame(
        model_a = a, model_b = b_nm, top = tops[t_i],
        diff = d_pt, ci_lo = qs[1], ci_hi = qs[2],
        excludes_zero = (qs[1] > 0) || (qs[2] < 0),
        stringsAsFactors = FALSE
      )
    }
  }

  list(
    capture = do.call(rbind, cap_rows),
    diffs = if (length(diff_rows)) do.call(rbind, diff_rows) else data.frame()
  )
}
