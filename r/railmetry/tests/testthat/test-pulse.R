make_series <- function(n = 260, spike_at = 200, seed = 1) {
  set.seed(seed)
  t <- seq_len(n)
  v <- 25 + 2 * sin(2 * pi * t / 52) + rnorm(n, sd = 0.3)
  v[spike_at] <- v[spike_at] - 6                         # injected disruption
  data.frame(period_start = as.Date("2020-01-04") + 7 * (t - 1), value = v)
}

test_that("injected disruption is flagged and ordinary weeks mostly are not", {
  df <- make_series()
  out <- rk_pulse(df)
  expect_true(out$history$anomaly[200])
  expect_lt(mean(out$history$anomaly), 0.05)
})

test_that("forecast has the requested horizon, ordered intervals, and continues the calendar", {
  df <- make_series()
  out <- rk_pulse(df, h = 6)
  expect_equal(nrow(out$forecast), 6)
  expect_true(all(out$forecast$lo95 < out$forecast$lo80 & out$forecast$hi80 < out$forecast$hi95))
  expect_equal(out$forecast$period_start[1], max(df$period_start) + 7)
})

test_that("missing weeks are interpolated, not dropped", {
  df <- make_series()[-c(50, 51), ]
  out <- rk_pulse(df)
  expect_equal(attr(out$history, "interpolated_weeks"), 2)
  expect_equal(nrow(out$history), 260)
})

test_that("too-short or duplicate-date short-span series is rejected", {
  expect_error(rk_pulse(make_series(n = 60)))
  dup_short <- rbind(make_series(n = 52, spike_at = 20), make_series(n = 52, spike_at = 20))
  expect_error(rk_pulse(dup_short))
})

test_that("robust z-score uses single 1.4826 MAD scale (flags ~4.2-SD spike at k = 3.5)", {
  set.seed(42)
  t <- seq_len(156)
  v <- 25 + 2 * sin(2 * pi * t / 52) + rnorm(156, sd = 1.0)
  v[140] <- v[140] + 4.5
  df <- data.frame(period_start = as.Date("2020-01-04") + 7 * (t - 1), value = v)
  out <- rk_pulse(df, k = 3.5)
  rem <- out$history$remainder
  expected_z <- (rem[140] - stats::median(rem)) / stats::mad(rem)
  expect_equal(out$history$z[140], expected_z, tolerance = 1e-10)
  expect_gt(out$history$z[140], 3.5)
  expect_true(out$history$anomaly[140])
})

test_that("latest vs year ago uses only reported rows", {
  wk <- as.Date("2026-01-03") - 7 * c(0, 52, 0, 53, 51)
  df <- data.frame(railroad_mark = c("A", "A", "B", "B", "B"), measure = "speed",
                   period_start = wk + c(0, 1, 0, 0, 0), value = c(20, 18, 30, 29, 28))
  out <- rk_latest(df)
  expect_equal(out$year_ago[out$railroad_mark == "A"], 18)    # one day of drift is fine
  expect_true(is.na(out$year_ago[out$railroad_mark == "B"]))  # that week was not reported
  expect_equal(out$now, c(20, 30))
})
