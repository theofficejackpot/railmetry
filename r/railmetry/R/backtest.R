# Walk-forward backtests on weekly service series. The rule throughout: anything decided at week t
# may use only values for weeks <= t. `actual` is what gets scored against and may be later data.

# Values from `df` at the week nearest each date, NA when none is within `tol` days.
at_week <- function(df, dates, tol = 3) {
  if (!nrow(df)) return(rep(NA_real_, length(dates)))
  vapply(as.numeric(dates), function(d) {
    gap <- abs(as.numeric(df$period_start) - d)
    i <- which.min(gap)
    if (gap[i] <= tol) as.numeric(df$value[i]) else NA_real_
  }, numeric(1))
}

# Regular weekly series from reported rows, filling interior gaps linearly.
weekly_ts <- function(df) {
  grid <- seq(min(df$period_start), max(df$period_start), by = "7 days")
  idx <- vapply(df$period_start, function(d) which.min(abs(as.numeric(grid - d))), integer(1))
  v <- rep(NA_real_, length(grid)); v[idx] <- df$value
  v[length(v)] <- df$value[nrow(df)]      # the origin week is always a reported one
  stats::ts(stats::approx(seq_along(v), v, seq_along(v), rule = 2)$y, frequency = 52)
}

tidy_series <- function(df) {
  df <- df[!is.na(df$value) & !is.na(df$period_start), c("period_start", "value")]
  df <- df[order(df$period_start), ]
  df[!duplicated(df$period_start), ]
}

#' Walk-forward forecast backtest
#'
#' Stands at each reported week in turn, forecasts `horizons` weeks ahead with four methods using
#' only data up to that week, and records what actually happened.
#'
#' Methods: `last_value` (same as this week), `avg_8wk` (mean of the last 8 reported weeks),
#' `last_year` (same week a year earlier) and `stl_ets` (the model on the Service Pulse page).
#'
#' @param df data frame with `period_start`, `value`: what was known (e.g. as filed)
#' @param actual series to score against; defaults to `df`
#' @param min_train reported weeks required before the first forecast (two years)
#' @param step evaluate every `step`-th week
#' @return list(forecasts = one row per origin, horizon and method;
#'   flags = the point-in-time robust z of each origin week)
#' @export
rk_backtest_forecasts <- function(df, actual = df, horizons = c(1, 2, 4, 8),
                                  min_train = 105, step = 1) {
  df <- tidy_series(df)
  actual <- tidy_series(actual)
  stopifnot(nrow(df) > min_train)
  h_max <- max(horizons)
  runs <- lapply(seq(min_train, nrow(df), by = step), function(i) {
    known <- df[seq_len(i), ]
    origin <- known$period_start[i]
    y <- weekly_ts(known)
    parts <- stats::stl(y, s.window = "periodic", robust = TRUE)$time.series
    rem <- as.numeric(parts[, "remainder"])
    z <- (rem[length(rem)] - stats::median(rem)) / (1.4826 * stats::mad(rem))
    fc <- forecast::stlf(y, h = h_max, method = "ets", level = 80)
    target <- origin + 7 * horizons
    seen <- at_week(actual, target)
    one <- function(method, value, lo = NA_real_, hi = NA_real_) {
      data.frame(origin = origin, horizon = horizons, method = method,
                 forecast = value, lo80 = lo, hi80 = hi, actual = seen)
    }
    list(
      forecasts = rbind(
        one("last_value", known$value[i]),
        one("avg_8wk", mean(utils::tail(known$value, 8))),
        one("last_year", at_week(known, target - 364, tol = 4)),
        one("stl_ets", as.numeric(fc$mean)[horizons],
            as.numeric(fc$lower[, 1])[horizons], as.numeric(fc$upper[, 1])[horizons])),
      flag = data.frame(period_start = origin, z = z))
  })
  list(forecasts = do.call(rbind, lapply(runs, `[[`, "forecasts")),
       flags = do.call(rbind, lapply(runs, `[[`, "flag")))
}

#' Score walk-forward forecasts
#'
#' Only (origin, horizon) pairs where every method produced a forecast and an actual exists are
#' scored, so methods are compared on identical cases. Extra grouping columns (e.g. `railroad_mark`)
#' can be named in `by`.
#' @return per group, horizon and method: `n`, `mae`, `skill` (1 - MAE / MAE of last_value, positive
#'   is better than "same as this week") and `coverage80` for methods with intervals
#' @export
rk_score_forecasts <- function(bt, by = character()) {
  keys <- c(by, "origin", "horizon")
  case <- interaction(bt[keys], drop = TRUE)
  complete <- tapply(!is.na(bt$forecast) & !is.na(bt$actual), case, all)
  bt <- bt[complete[as.character(case)], ]
  groups <- split(bt, bt[c(by, "horizon", "method")], drop = TRUE)
  out <- do.call(rbind, lapply(groups, function(g) {
    cbind(g[1, c(by, "horizon", "method"), drop = FALSE],
          n = nrow(g), mae = mean(abs(g$forecast - g$actual)),
          coverage80 = if (all(is.na(g$lo80))) NA_real_ else mean(g$actual >= g$lo80 & g$actual <= g$hi80))
  }))
  base <- out[out$method == "last_value", c(by, "horizon", "mae")]
  names(base)[names(base) == "mae"] <- "base_mae"
  out <- merge(out, base, by = c(by, "horizon"), sort = TRUE)
  out$skill <- 1 - out$mae / out$base_mae
  out$base_mae <- NULL
  rownames(out) <- NULL
  out
}

# Mean of the `weeks` before each reported week; NA unless at least 3/4 of them were reported.
trailing_mean <- function(df, weeks) {
  d <- as.numeric(df$period_start)
  vapply(seq_along(d), function(i) {
    w <- df$value[d < d[i] - 3 & d >= d[i] - 7 * weeks - 3]
    if (length(w) >= 0.75 * weeks) mean(w) else NA_real_
  }, numeric(1))
}

#' A simple alert rule: this week is `threshold` worse than the recent average
#'
#' @param df data frame with `period_start`, `value`
#' @param direction "up" if higher is worse (dwell), "down" if lower is worse (speed)
#' @return logical vector aligned with the date-ordered, non-missing rows of `df`
#' @export
rk_rule_change <- function(df, threshold = 0.10, direction = c("up", "down"), baseline_weeks = 8) {
  direction <- match.arg(direction)
  df <- tidy_series(df)
  change <- df$value / trailing_mean(df, baseline_weeks) - 1
  if (direction == "down") change <- -change
  !is.na(change) & change >= threshold
}

#' Score any alert rule: did the problem persist after the alert?
#'
#' An alert at week t "holds" if the average of the following `hold_weeks` is still at least
#' `margin` worse than the average of the `baseline_weeks` before t. The same test applied to every
#' week gives the base rate: how often that happens without any alert. A rule is only informative if
#' its hit rate is well above the base rate. Repeat alerts within `hold_weeks` count once.
#'
#' @param flag logical vector aligned with the date-ordered, non-missing rows of `df`
#' @param actual series the outcome is measured on; defaults to `df`
#' @param from count only weeks on or after this date (earlier rows still feed the baseline)
#' @return one-row data frame: alerts, hits, weeks_tested, base_hits
#' @export
rk_score_alerts <- function(df, flag, direction = c("up", "down"), actual = df,
                            margin = 0.05, hold_weeks = 4, baseline_weeks = 8, from = NULL) {
  direction <- match.arg(direction)
  df <- tidy_series(df)
  actual <- tidy_series(actual)
  stopifnot(length(flag) == nrow(df))
  baseline <- trailing_mean(df, baseline_weeks)
  d <- as.numeric(df$period_start)
  a <- as.numeric(actual$period_start)
  after <- vapply(seq_along(d), function(i) {
    w <- actual$value[a > d[i] + 3 & a <= d[i] + 7 * hold_weeks + 3]
    if (length(w) >= 0.75 * hold_weeks) mean(w) else NA_real_
  }, numeric(1))
  change <- after / baseline - 1
  if (direction == "down") change <- -change
  testable <- !is.na(change)
  if (!is.null(from)) testable <- testable & df$period_start >= from
  held <- testable & change >= margin
  counted <- logical(length(d))
  last <- -Inf
  for (i in which(flag & testable)) {
    if (d[i] - last > 7 * hold_weeks + 3) { counted[i] <- TRUE; last <- d[i] }
  }
  data.frame(alerts = sum(counted), hits = sum(counted & held),
             weeks_tested = sum(testable), base_hits = sum(held))
}
