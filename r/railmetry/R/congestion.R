# Terminal congestion episodes and what moved before them. Baselines use only earlier weeks.

# Median of the `weeks` before each row; NA unless at least `min_n` of them were reported.
trailing_median <- function(df, weeks = 52, min_n = 40) {
  d <- as.numeric(df$period_start)
  n <- length(d)
  if (!n) return(numeric(0))
  v <- as.numeric(df$value)
  lo <- findInterval(d - 7 * weeks - 3 - 1e-9, d) + 1L
  hi <- findInterval(d - 3 - 1e-9, d)
  vapply(seq_len(n), function(i) {
    if (hi[i] - lo[i] + 1L >= min_n) stats::median(v[lo[i]:hi[i]]) else NA_real_
  }, numeric(1))
}

# Trailing quantile of the `weeks` before each row; NA unless at least `min_n` were reported.
trailing_quantile <- function(df, prob, weeks = 52, min_n = 40) {
  d <- as.numeric(df$period_start)
  n <- length(d)
  if (!n) return(numeric(0))
  v <- as.numeric(df$value)
  lo <- findInterval(d - 7 * weeks - 3 - 1e-9, d) + 1L
  hi <- findInterval(d - 3 - 1e-9, d)
  vapply(seq_len(n), function(i) {
    if (hi[i] - lo[i] + 1L >= min_n) {
      as.numeric(stats::quantile(v[lo[i]:hi[i]], probs = prob, names = FALSE))
    } else {
      NA_real_
    }
  }, numeric(1))
}

#' Congestion episodes in a weekly dwell series
#'
#' An episode starts when the value is at least `start` above the median of the previous 52 weeks
#' for two reported weeks in a row. That pre-episode median is then frozen, and the episode ends at
#' the first two weeks in a row back within `end` of it. If that has not happened after `max_weeks`,
#' it is no longer treated as congestion but as a new normal level. A new episode can only start after
#' the previous one has closed.
#'
#' @param df data frame with `period_start`, `value` (higher is worse)
#' @return data frame: onset, recovered (NA unless it did), weeks, baseline, peak, outcome
#'   ("recovered", "new normal" or "ongoing")
#' @export
rk_episodes <- function(df, start = 0.20, end = 0.05, max_weeks = 52) {
  df <- tidy_series(df)
  base <- trailing_median(df)
  n <- nrow(df)
  out <- list()
  i <- 1
  while (i < n) {
    high <- !is.na(base[i]) && base[i] > 0 && all(df$value[i:(i + 1)] >= base[i] * (1 + start))
    if (!high) { i <- i + 1; next }
    level <- base[i]
    deadline <- df$period_start[i] + 7 * max_weeks
    back <- NA_integer_
    j <- i + 2
    while (j < n && df$period_start[j] <= deadline) {
      if (all(df$value[j:(j + 1)] <= level * (1 + end))) { back <- j; break }
      j <- j + 1
    }
    outcome <- if (!is.na(back)) "recovered" else if (df$period_start[n] >= deadline) "new normal" else "ongoing"
    close_at <- switch(outcome, recovered = df$period_start[back], "new normal" = deadline,
                       ongoing = df$period_start[n] + 7)
    inside <- df$period_start >= df$period_start[i] & df$period_start < close_at
    out[[length(out) + 1]] <- data.frame(
      onset = df$period_start[i],
      recovered = if (outcome == "recovered") close_at else as.Date(NA),
      weeks = as.integer(round(as.numeric(close_at - df$period_start[i]) / 7)),
      baseline = level, peak = max(df$value[inside]), outcome = outcome)
    if (outcome == "ongoing") break
    i <- sum(df$period_start < close_at) + if (outcome == "recovered") 3 else 1
  }
  if (!length(out)) {
    return(data.frame(onset = as.Date(character()), recovered = as.Date(character()),
                      weeks = integer(), baseline = numeric(), peak = numeric(), outcome = character()))
  }
  do.call(rbind, out)
}

#' Was an indicator already elevated before each onset?
#'
#' By default (`quantile = NULL`), a week is "elevated" when the indicator is at least `threshold`
#' worse than its own previous-52-week median. When `quantile` is set (e.g., `0.90`), a week is
#' elevated when it is strictly worse than that trailing 52-week percentile (`> quantile` when
#' `direction = "up"`, `< 1 - quantile` when `direction = "down"`), ignoring `threshold`.
#'
#' For each onset this looks at the `window` weeks strictly before it. The same question asked of
#' every week gives `base_rate`; an indicator only warns if it beats that. Forward-looking
#' `precision` is the fraction of right-censored elevated weeks (`n_fired`, restricted to weeks at
#' least `window` weeks before `end_date` so the full follow-up horizon is observable) followed by
#' at least one onset within the next `window` weeks (`n_hits`).
#'
#' @param indicator data frame with `period_start`, `value`
#' @param onsets Date vector
#' @param threshold proportional move worse than trailing median (used when `quantile` is `NULL`)
#' @param direction `"up"` when higher values are worse, `"down"` when lower values are worse
#' @param window lookback / follow-up window in weeks
#' @param quantile optional trailing 52-week tail probability in `(0, 1)` (e.g. `0.90`)
#' @param end_date optional Date for right-censoring forward-looking precision (defaults to last
#'   indicator date; fired weeks after `end_date - 7 * window - 3` are excluded so the full
#'   `+ 7 * window + 3` follow-up window is observable)
#' @return list(onsets = data.frame(onset, elevated, lead_weeks), base_rate = number,
#'   precision = number, n_fired = integer, n_hits = integer)
#' @export
rk_precursor <- function(indicator, onsets, threshold = 0.10, direction = c("up", "down"),
                         window = 4, quantile = NULL, end_date = NULL) {
  direction <- match.arg(direction)
  df <- tidy_series(indicator)
  if (is.null(quantile)) {
    base <- trailing_median(df)
    base <- ifelse(!is.na(base) & base > 0, base, NA_real_)
    change <- df$value / base - 1
    if (direction == "down") change <- -change
    valid <- !is.na(change)
    elevated <- valid & change >= threshold
  } else {
    stopifnot(is.numeric(quantile), length(quantile) == 1L, !is.na(quantile),
              quantile > 0, quantile < 1)
    prob <- if (direction == "up") quantile else 1 - quantile
    cutoff <- trailing_quantile(df, prob = prob)
    valid <- !is.na(cutoff)
    elevated <- valid & if (direction == "up") df$value > cutoff else df$value < cutoff
  }
  d <- as.numeric(df$period_start)
  onset_d <- as.numeric(onsets)
  before <- function(day) {
    in_window <- d < day - 3 & d >= day - 7 * window - 3
    if (!any(in_window & valid)) return(c(NA, NA))
    hit <- in_window & elevated
    c(any(hit), if (any(hit)) round((day - min(d[hit])) / 7) else NA)
  }
  per_onset <- vapply(onset_d, before, numeric(2))
  every_week <- vapply(d[valid], function(day) before(day)[1], numeric(1))

  end_d <- if (is.null(end_date)) max(d) else as.numeric(as.Date(end_date))
  # Follow-up window runs to day + 7*window + 3, so require day + 7*window + 3 <= end_d.
  fired_days <- d[elevated & d <= end_d - 7 * window - 3]
  n_fired <- length(fired_days)
  hits <- if (n_fired > 0L) {
    vapply(fired_days, function(day) any(onset_d > day + 3 & onset_d <= day + 7 * window + 3),
           logical(1))
  } else {
    logical(0)
  }
  n_hits <- sum(hits)
  precision <- if (n_fired > 0L) n_hits / n_fired else NA_real_

  list(
    onsets = data.frame(onset = onsets, elevated = as.logical(per_onset[1, ]),
                        lead_weeks = per_onset[2, ]),
    base_rate = mean(every_week, na.rm = TRUE),
    precision = precision,
    n_fired = n_fired,
    n_hits = n_hits
  )
}
