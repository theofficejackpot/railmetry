set.seed(1)
weeks <- seq(as.Date("2018-01-06"), by = "7 days", length.out = 160)
series <- data.frame(period_start = weeks,
                     value = 25 + sin(2 * pi * seq_along(weeks) / 52) + rnorm(160, 0, 0.3))

test_that("changing the future never changes what was forecast or flagged earlier", {
  a <- rk_backtest_forecasts(series, step = 13)
  later <- series
  later$value[131:160] <- later$value[131:160] + 50
  b <- rk_backtest_forecasts(later, step = 13)
  cut <- weeks[130]
  cols <- c("origin", "horizon", "method", "forecast", "lo80", "hi80")
  expect_equal(a$forecasts[a$forecasts$origin <= cut, cols], b$forecasts[b$forecasts$origin <= cut, cols])
  expect_equal(a$flags[a$flags$period_start <= cut, ], b$flags[b$flags$period_start <= cut, ])
})

test_that("scores compare methods on identical cases without dropping other railroads", {
  bt <- rk_backtest_forecasts(series, step = 13)$forecasts
  s <- rk_score_forecasts(bt)
  expect_setequal(s$method, c("last_value", "avg_8wk", "last_year", "stl_ets"))
  expect_equal(unname(tapply(s$n, s$horizon, function(n) length(unique(n)))), rep(1L, 4), ignore_attr = TRUE)
  expect_equal(s$skill[s$method == "last_value"], rep(0, 4))
  expect_true(all(is.na(s$coverage80[s$method != "stl_ets"])))

  # Regression: by = "measure" must NOT drop railroad A's valid rows when railroad B has an NA
  two_rr <- rbind(
    cbind(railroad_mark = "A", measure = "speed", bt),
    cbind(railroad_mark = "B", measure = "speed", bt)
  )
  orig1 <- unique(bt$origin)[1]
  two_rr$actual[two_rr$railroad_mark == "B" & two_rr$origin == orig1 & two_rr$horizon == 1] <- NA_real_
  s2 <- rk_score_forecasts(two_rr, by = "measure")
  n_full <- s$n[s$horizon == 1 & s$method == "last_value"]
  n_h1 <- s2$n[s2$horizon == 1 & s2$method == "last_value"]
  expect_equal(n_h1, 2L * n_full - 1L)
})

test_that("the change rule fires on a step and scoring separates lasting from brief problems", {
  step_up <- data.frame(period_start = weeks[1:40], value = c(rep(20, 20), rep(26, 20)))
  flag <- rk_rule_change(step_up, 0.10, "up")
  expect_equal(which(flag)[1], 21L)
  s <- rk_score_alerts(step_up, flag, "up")
  expect_equal(c(s$alerts, s$hits), c(1L, 1L))
  blip <- data.frame(period_start = weeks[1:40], value = replace(rep(20, 40), 21, 26))
  s2 <- rk_score_alerts(blip, rk_rule_change(blip, 0.10, "up"), "up")
  expect_equal(c(s2$alerts, s2$hits), c(1L, 0L))
  expect_false(any(rk_rule_change(step_up, 0.10, "down")))
})

test_that("weeks before `from` count neither as alerts nor in the base rate", {
  step_up <- data.frame(period_start = weeks[1:40], value = c(rep(20, 20), rep(26, 20)))
  flag <- rk_rule_change(step_up, 0.10, "up")
  all_weeks <- rk_score_alerts(step_up, flag, "up")
  late <- rk_score_alerts(step_up, flag, "up", from = weeks[30])
  expect_lt(late$weeks_tested, all_weeks$weeks_tested)
  expect_equal(late$base_hits, 0L)
})

test_that("at_week ignores NA period_start values without error", {
  df <- data.frame(
    period_start = as.Date(c("2020-01-04", NA, "2020-01-18", "2020-01-11")),
    value = c(10, 99, 30, 20)
  )
  got <- at_week(df, as.Date(c("2020-01-11", "2020-01-19", "2020-02-01")))
  expect_equal(got, c(20, 30, NA_real_))
  all_na <- data.frame(period_start = as.Date(c(NA, NA)), value = c(1, 2))
  expect_equal(at_week(all_na, as.Date("2020-01-11")), NA_real_)
})

test_that("rk_score_forecasts(by = 'railroad_mark') keeps other measures when one has an NA", {
  bt <- rk_backtest_forecasts(series, step = 13)$forecasts
  s <- rk_score_forecasts(bt)
  two_meas <- rbind(
    cbind(railroad_mark = "A", measure = "speed", bt),
    cbind(railroad_mark = "A", measure = "dwell", bt)
  )
  orig1 <- unique(bt$origin)[1]
  two_meas$actual[two_meas$measure == "dwell" & two_meas$origin == orig1 & two_meas$horizon == 1] <- NA_real_
  sr <- rk_score_forecasts(two_meas, by = "railroad_mark")
  n_full <- s$n[s$horizon == 1 & s$method == "last_value"]
  n_h1 <- sr$n[sr$railroad_mark == "A" & sr$horizon == 1 & sr$method == "last_value"]
  expect_equal(n_h1, 2L * n_full - 1L)
})
