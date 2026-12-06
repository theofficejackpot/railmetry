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
  df <- df[order(df$period_start), ]
  df <- df[!is.na(df$value), ]
  stopifnot(nrow(df) >= 104)                      # need two full years for annual seasonality
  # Reindex to a regular weekly grid, linearly interpolating a few missing weeks.
  grid <- seq(min(df$period_start), max(df$period_start), by = "7 days")
  # Reporting weeks can drift by a day (e.g. Saturday vs Friday starts): snap to nearest grid week.
  idx <- vapply(df$period_start, function(d) which.min(abs(as.numeric(grid - d))), integer(1))
  v <- rep(NA_real_, length(grid)); v[idx] <- df$value
  n_missing <- sum(is.na(v))
  v <- stats::approx(seq_along(v), v, seq_along(v), rule = 2)$y
  y <- stats::ts(v, frequency = 52)
  fit <- stats::stl(y, s.window = "periodic", robust = TRUE)
  rem <- as.numeric(fit$time.series[, "remainder"])
  robust_sd <- 1.4826 * stats::mad(rem)
  z <- (rem - stats::median(rem)) / robust_sd
  history <- data.frame(
    period_start = grid, value = as.numeric(y),
    trend = as.numeric(fit$time.series[, "trend"]),
    seasonal = as.numeric(fit$time.series[, "seasonal"]),
    remainder = rem, z = z, anomaly = abs(z) > k)
  fc <- forecast::stlf(y, h = h, method = "ets", level = c(80, 95))
  forecast <- data.frame(
    period_start = max(grid) + 7 * seq_len(h),
    mean = as.numeric(fc$mean),
    lo80 = as.numeric(fc$lower[, 1]), hi80 = as.numeric(fc$upper[, 1]),
    lo95 = as.numeric(fc$lower[, 2]), hi95 = as.numeric(fc$upper[, 2]))
  attr(history, "interpolated_weeks") <- n_missing
  list(history = history, forecast = forecast)
}
