# Synthetic crossings with a known data-generating process (overdispersed, exposure-driven).
make_panel <- function(n = 4000, seed = 7) {
  set.seed(seed)
  trains <- rpois(n, 8); aadt <- round(exp(rnorm(n, 6, 1.2)))
  gate <- sample(c("Gates", "None"), n, TRUE, c(.4, .6))
  site <- rgamma(n, shape = 1.5, rate = 1.5)             # unmeasured heterogeneity -> overdispersion
  mu <- 0.0005 * (trains + 1) * (aadt / 100) * ifelse(gate == "Gates", 0.4, 1) * site
  rows <- do.call(rbind, lapply(2015:2024, function(y)
    data.frame(crossing_id = sprintf("X%05d", seq_len(n)), yr = y, incidents = rpois(n, mu))))
  base <- data.frame(crossing_id = sprintf("X%05d", seq_len(n)), state = "XX",
                     latitude = runif(n, 30, 45), longitude = runif(n, -100, -80),
                     trains_per_day = trains, aadt = aadt,
                     signs_or_signals = "Signals", gate_configuration = gate)
  merge(rows, base, by = "crossing_id")
}

test_that("frame respects the temporal split and rejects leaky windows", {
  p <- make_panel(500)
  d <- rk_crossing_frame(p, 2015:2021, 2022:2024)
  expect_equal(nrow(d), 500)
  expect_equal(d$years_train[1], 7); expect_equal(d$years_test[1], 3)
  expect_error(rk_crossing_frame(p, 2015:2021, 2021:2024))
  expect_error(rk_crossing_frame(p, 2022:2024, 2015:2021))  # reversed order also rejected
})

test_that("overdispersion is detected, deviance is finite, and models beat random ranking", {
  p <- make_panel()
  d <- rk_crossing_frame(p, 2015:2021, 2022:2024)
  m <- rk_fit_crossing_models(d, nrounds = 60)
  expect_gt(m$dispersion, 1.2)
  ev <- rk_evaluate(rk_predict_crossings(m, d), d)
  expect_equal(nrow(ev$deviance), 3)
  expect_true(all(is.finite(ev$deviance$poisson_deviance) & ev$deviance$poisson_deviance > 0))
  expect_true(all(ev$capture$capture >= 0 & ev$capture$capture <= 1))
  # models should beat random ranking at top 10% (capture > 0.10) comfortably
  top10 <- ev$capture[ev$capture$top == 0.10, ]
  expect_true(all(top10$capture[top10$model %in% c("nb", "xgb")] > 0.2))
})

test_that("rk_predict_crossings uses newdata for all models including XGBoost", {
  p <- make_panel(800)
  d <- rk_crossing_frame(p, 2015:2021, 2022:2024)
  m <- rk_fit_crossing_models(d, nrounds = 50)
  sub <- d[1:15, ]
  pr_base <- rk_predict_crossings(m, sub)
  expect_equal(nrow(pr_base), 15L)
  expect_equal(pr_base$crossing_id, sub$crossing_id)

  sub_hi <- sub
  sub_hi$log_trains <- sub_hi$log_trains + 4
  pr_hi <- rk_predict_crossings(m, sub_hi)
  expect_gt(mean(pr_hi$pois), mean(pr_base$pois))
  expect_gt(mean(pr_hi$nb), mean(pr_base$nb))
  expect_gt(mean(pr_hi$xgb), mean(pr_base$xgb))
})

test_that("all models predict on the same per-year scale (regression: xgb was 7x too high)", {
  p <- make_panel(3000)
  d <- rk_crossing_frame(p, 2015:2021, 2022:2024)
  m <- rk_fit_crossing_models(d, nrounds = 80)
  pr <- rk_predict_crossings(m, d)
  means <- colMeans(pr[c("pois", "nb", "xgb")])
  expect_lt(max(means) / min(means), 1.5)
  expect_equal(unname(means["pois"]), sum(d$y_train) / (nrow(d) * d$years_train[1]), tolerance = 0.05)
})

test_that("paired bootstrap capture CIs bracket point estimates and detect clear separation", {
  set.seed(11)
  n <- 1000
  s_good <- rnorm(n)
  y <- rpois(n, exp(0.8 * s_good - 1.5))
  s_rand <- rnorm(n)
  res <- rk_bootstrap_capture(
    list(good = s_good, rand = s_rand), y,
    tops = c(0.05, 0.10), pairs = list(c("good", "rand")), B = 150, seed = 42
  )
  expect_equal(nrow(res$capture), 4)
  expect_true(all(res$capture$ci_lo <= res$capture$capture & res$capture$capture <= res$capture$ci_hi))
  expect_true(all(res$diffs$excludes_zero))
  expect_true(all(res$diffs$diff > 0))
})

test_that("cluster-robust SEs inflate SEs when outcomes are correlated within clusters", {
  set.seed(19)
  G <- 40; m_per <- 25; n <- G * m_per
  cl <- rep(paste0("C", seq_len(G)), each = m_per)
  x <- rep(rnorm(G), each = m_per)
  u <- rep(rnorm(G, 0, 0.7), each = m_per)
  y <- rpois(n, exp(-0.5 + 0.4 * x + u))
  fit <- MASS::glm.nb(y ~ x)
  tab <- rk_cluster_se(fit, cl)
  row_x <- tab[tab$term == "x", ]
  expect_gt(row_x$se_cluster, row_x$se_naive)
  expect_true(row_x$ci_lo < row_x$rr && row_x$rr < row_x$ci_hi)
})

test_that("rk_fit_crossing_models tolerates NA in a GLM predictor without etastart mismatch", {
  p <- make_panel(800)
  d <- rk_crossing_frame(p, 2015:2021, 2022:2024)
  d$log_trains[1:3] <- NA_real_
  m <- rk_fit_crossing_models(d, nrounds = 30)
  expect_s3_class(m$nb, "negbin")
  expect_equal(m$train_years, 7)
  expect_equal(length(m$pois$linear.predictors), nrow(d) - 3L)
  expect_equal(length(m$nb$linear.predictors), nrow(d) - 3L)
})

test_that("rk_predict_crossings xgb per-year rate is invariant to newdata$years_train", {
  p <- make_panel(800)
  d <- rk_crossing_frame(p, 2015:2021, 2022:2024)
  m <- rk_fit_crossing_models(d, nrounds = 40)
  sub7 <- d[1:20, ]
  sub1 <- sub7
  sub1$years_train <- 1
  pr7 <- rk_predict_crossings(m, sub7)
  pr1 <- rk_predict_crossings(m, sub1)
  expect_equal(pr1$pois, pr7$pois, tolerance = 1e-12)
  expect_equal(pr1$nb, pr7$nb, tolerance = 1e-12)
  expect_equal(pr1$xgb, pr7$xgb, tolerance = 1e-12)
})
