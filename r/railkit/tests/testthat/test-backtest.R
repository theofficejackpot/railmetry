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

test_that("scores compare methods on identical cases and skill is relative to last value", {
  s <- rk_score_forecasts(rk_backtest_forecasts(series, step = 8)$forecasts)
  expect_setequal(s$method, c("last_value", "avg_8wk", "last_year", "stl_ets"))
  expect_equal(unname(tapply(s$n, s$horizon, function(n) length(unique(n)))), rep(1L, 4), ignore_attr = TRUE)
  expect_equal(s$skill[s$method == "last_value"], rep(0, 4))
  expect_true(all(is.na(s$coverage80[s$method != "stl_ets"])))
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
