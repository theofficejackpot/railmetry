#' Anomaly flags and short-horizon forecast for a weekly series
#'
#' Method (kept deliberately simple so it can be explained end to end):
#' * Robust STL decomposition with annual seasonality (period 52 weeks) separates trend,
#'   seasonal pattern and remainder.
#' * A week is flagged anomalous when its remainder is more than `k` robust standard
#'   deviations (1.4826 x MAD) from the median remainder. MAD resists the very outliers
#'   we are trying to detect, unlike a plain standard deviation.
#' * The forecast is STL + ETS on the seasonally adjusted series (`forecast::stlf`), with
#'   80% and 95% intervals. It is a baseline, not a claim of operational accuracy.
#'
#' @param df data frame with `period_start` (Date, weekly) and `value`
#' @param k  anomaly threshold in robust SDs
#' @param h  forecast horizon in weeks
#' @return list(history = tibble with trend/seasonal/remainder/anomaly, forecast = tibble)
#' @export
rk_pulse <- function(df, k = 3.5, h = 8) {
  df <- df[!is.na(df$value) & !is.na(df$period_start), ]
  df <- df[order(df$period_start), ]
  df <- df[!duplicated(df$period_start), ]
  stopifnot(nrow(df) >= 104)                      # need two full years for annual seasonality
  # Reindex to a regular weekly grid, linearly interpolating a few missing weeks.
  grid <- seq(min(df$period_start), max(df$period_start), by = "7 days")
  stopifnot(length(grid) >= 104)
  # Reporting weeks can drift by a day (e.g. Saturday vs Friday starts): snap to nearest grid week.
  g0 <- as.numeric(grid[1])
  idx <- pmin(pmax(as.integer(ceiling((as.numeric(df$period_start) - g0 - 3.5) / 7)) + 1L, 1L),
              length(grid))
  v <- rep(NA_real_, length(grid)); v[idx] <- df$value
  n_missing <- sum(is.na(v))
  v <- stats::approx(seq_along(v), v, seq_along(v), rule = 2)$y
  y <- stats::ts(v, frequency = 52)
  fit <- stats::stl(y, s.window = "periodic", robust = TRUE)
  rem <- as.numeric(fit$time.series[, "remainder"])
  # stats::mad() already applies constant = 1.4826 for Gaussian SD consistency.
  robust_sd <- stats::mad(rem)
  z <- if (is.na(robust_sd) || robust_sd == 0) {
    rep(NA_real_, length(rem))
  } else {
    (rem - stats::median(rem)) / robust_sd
  }
  history <- data.frame(
    period_start = grid, value = as.numeric(y),
    trend = as.numeric(fit$time.series[, "trend"]),
    seasonal = as.numeric(fit$time.series[, "seasonal"]),
    remainder = rem, z = z, anomaly = !is.na(z) & abs(z) > k)
  fc <- forecast::stlf(y, h = h, method = "ets", level = c(80, 95))
  forecast <- data.frame(
    period_start = max(grid) + 7 * seq_len(h),
    mean = as.numeric(fc$mean),
    lo80 = as.numeric(fc$lower[, 1]), hi80 = as.numeric(fc$upper[, 1]),
    lo95 = as.numeric(fc$lower[, 2]), hi95 = as.numeric(fc$upper[, 2]))
  attr(history, "interpolated_weeks") <- n_missing
  list(history = history, forecast = forecast)
}

#' Latest reported value per series and the value reported about a year earlier
#'
#' Uses only reported rows (no interpolation). Reporting weeks can drift by a day or so, so the
#' year-ago row may be up to `tol` days from 52 weeks before the latest one; otherwise NA.
#'
#' @param df data frame with `railroad_mark`, `measure`, `period_start` (Date) and `value`
#' @return one row per series: railroad_mark, measure, week, now, year_ago
#' @export
rk_latest <- function(df, tol = 3) {
  df <- df[!is.na(df$value), ]
  out <- lapply(split(df, list(df$railroad_mark, df$measure), drop = TRUE), function(g) {
    i <- which.max(g$period_start)
    gap <- abs(as.numeric(g$period_start - (g$period_start[i] - 364)))
    j <- which.min(gap)
    data.frame(railroad_mark = g$railroad_mark[i], measure = g$measure[i],
               week = g$period_start[i], now = g$value[i],
               year_ago = if (gap[j] <= tol) g$value[j] else NA_real_)
  })
  out <- do.call(rbind, out)
  rownames(out) <- NULL
  out
}
