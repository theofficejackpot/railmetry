# Terminal congestion episodes and what moved before them. Baselines use only earlier weeks.

# Median of the `weeks` before each row; NA unless at least `min_n` of them were reported.
trailing_median <- function(df, weeks = 52, min_n = 40) {
  d <- as.numeric(df$period_start)
  vapply(seq_along(d), function(i) {
    w <- df$value[d < d[i] - 3 & d >= d[i] - 7 * weeks - 3]
    if (length(w) >= min_n) stats::median(w) else NA_real_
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
    high <- !is.na(base[i]) && all(df$value[i:(i + 1)] >= base[i] * (1 + start))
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
#' A week is "elevated" when the indicator is `threshold` worse than its own previous-52-week median.
#' For each onset this looks at the `window` weeks strictly before it. The same question asked of
#' every week gives the base rate; an indicator only warns if it beats that.
#'
#' @param indicator data frame with `period_start`, `value`
#' @param onsets Date vector
#' @return list(onsets = data.frame(onset, elevated, lead_weeks), base_rate = number)
#' @export
rk_precursor <- function(indicator, onsets, threshold = 0.10, direction = c("up", "down"), window = 4) {
  direction <- match.arg(direction)
  df <- tidy_series(indicator)
  change <- df$value / trailing_median(df) - 1
  if (direction == "down") change <- -change
  elevated <- !is.na(change) & change >= threshold
  d <- as.numeric(df$period_start)
  before <- function(day) {
    in_window <- d < day - 3 & d >= day - 7 * window - 3
    if (!any(in_window & !is.na(change))) return(c(NA, NA))
    hit <- in_window & elevated
    c(any(hit), if (any(hit)) round((day - min(d[hit])) / 7) else NA)
  }
  per_onset <- vapply(as.numeric(onsets), before, numeric(2))
  every_week <- vapply(d[!is.na(change)], function(day) before(day)[1], numeric(1))
  list(onsets = data.frame(onset = onsets, elevated = as.logical(per_onset[1, ]),
                           lead_weeks = per_onset[2, ]),
       base_rate = mean(every_week, na.rm = TRUE))
}
