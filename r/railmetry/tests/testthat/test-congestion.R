weeks <- seq(as.Date("2018-01-06"), by = "7 days", length.out = 100)
dwell <- data.frame(period_start = weeks, value = c(rep(20, 60), rep(30, 8), rep(20, 32)))

test_that("an episode starts on two high weeks and ends on two normal ones", {
  e <- rk_episodes(dwell)
  expect_equal(nrow(e), 1)
  expect_equal(e$onset, weeks[61])
  expect_equal(e$recovered, weeks[69])
  expect_equal(c(e$weeks, e$baseline, e$peak), c(8, 20, 30))
})

test_that("a single spike is not an episode, and an unrecovered one is left open", {
  spike <- data.frame(period_start = weeks, value = replace(rep(20, 100), 60, 40))
  expect_equal(nrow(rk_episodes(spike)), 0)
  stuck <- data.frame(period_start = weeks, value = c(rep(20, 60), rep(30, 40)))
  expect_true(is.na(rk_episodes(stuck)$recovered))
  expect_equal(rk_episodes(stuck)$outcome, "ongoing")
  shifted <- rk_episodes(stuck, max_weeks = 20)
  expect_equal(shifted$outcome[1], "new normal")
  expect_equal(shifted$weeks[1], 20)
})

test_that("precursors look only before the onset and report a base rate", {
  held <- data.frame(period_start = weeks, value = c(rep(10, 58), rep(15, 2), rep(10, 40)))
  p <- rk_precursor(held, weeks[61])
  expect_true(p$onsets$elevated)
  expect_equal(p$onsets$lead_weeks, 2)
  expect_lt(p$base_rate, 0.2)
  expect_equal(p$n_fired, 2L)
  expect_equal(p$n_hits, 2L)
  expect_equal(p$precision, 1)
  during <- data.frame(period_start = weeks, value = c(rep(10, 60), rep(15, 40)))
  expect_false(rk_precursor(during, weeks[61])$onsets$elevated)
})

test_that("quantile mode fires only above the trailing percentile in both directions", {
  # Baseline cycles 1..20 so 90th percentile is ~18 and 10th percentile is ~3.
  # Keep weeks 57-58 at the median (10) so only weeks 59-60 are tested inside the 4-week window.
  base_vals <- replace(rep(1:20, length.out = 100), 57:60, 10)

  # Up direction: value 15 (75th pct) should NOT fire at quantile = 0.90, while 25 DOES fire.
  up_mid <- data.frame(period_start = weeks, value = replace(base_vals, c(59, 60), 15))
  up_hi  <- data.frame(period_start = weeks, value = replace(base_vals, c(59, 60), 25))
  p_mid <- rk_precursor(up_mid, weeks[61], direction = "up", quantile = 0.90)
  p_hi  <- rk_precursor(up_hi, weeks[61], direction = "up", quantile = 0.90)
  expect_false(p_mid$onsets$elevated)
  expect_true(p_hi$onsets$elevated)
  expect_equal(p_hi$onsets$lead_weeks, 2)

  # Down direction: quantile = 0.90 uses the trailing 10th percentile (< 1 - 0.90).
  down_mid <- data.frame(period_start = weeks, value = replace(base_vals, c(59, 60), 6))
  down_lo  <- data.frame(period_start = weeks, value = replace(base_vals, c(59, 60), 0))
  p_dmid <- rk_precursor(down_mid, weeks[61], direction = "down", quantile = 0.90)
  p_dlo  <- rk_precursor(down_lo, weeks[61], direction = "down", quantile = 0.90)
  expect_false(p_dmid$onsets$elevated)
  expect_true(p_dlo$onsets$elevated)
  expect_equal(p_dlo$onsets$lead_weeks, 2)

  # Zero-inflated series: strict inequality avoids firing on ties at the quantile (0).
  zeros <- data.frame(period_start = weeks, value = replace(rep(0, 100), 60, 5))
  pz <- rk_precursor(zeros, weeks[61], direction = "up", quantile = 0.90)
  expect_equal(pz$n_fired, 1L)
  expect_equal(pz$n_hits, 1L)
  expect_equal(pz$precision, 1)
})

test_that("forward-looking precision counts fired weeks followed by an onset within window", {
  # Fires at weeks 59, 60 (both within 4 weeks before onset at 61) and weeks 80, 81 (false alarms).
  sig <- data.frame(period_start = weeks,
                    value = replace(rep(10, 100), c(59, 60, 80, 81), 20))
  p <- rk_precursor(sig, weeks[61], direction = "up", quantile = 0.90, window = 4)
  expect_equal(p$n_fired, 4L)
  expect_equal(p$n_hits, 2L)
  expect_equal(p$precision, 0.5)

  # No fired weeks -> precision is NA_real_
  flat <- data.frame(period_start = weeks, value = rep(10, 100))
  pf <- rk_precursor(flat, weeks[61], direction = "up", quantile = 0.90)
  expect_equal(pf$n_fired, 0L)
  expect_equal(pf$n_hits, 0L)
  expect_true(is.na(pf$precision))

  # Tail weeks within `window` weeks of end_date are right-censored from precision
  tail_sig <- data.frame(period_start = weeks,
                         value = replace(rep(10, 100), c(59, 60, 98, 99), 20))
  pt <- rk_precursor(tail_sig, weeks[61], direction = "up", quantile = 0.90, window = 4)
  expect_equal(pt$n_fired, 2L)
  expect_equal(pt$n_hits, 2L)
  expect_equal(pt$precision, 1)
  pt_cut <- rk_precursor(sig, weeks[61], direction = "up", quantile = 0.90, window = 4,
                         end_date = weeks[82])
  expect_equal(pt_cut$n_fired, 2L)
  expect_equal(pt_cut$precision, 1)

  # Regression: right-censoring boundary (window = 4 -> follow-up extends to day + 28 + 3 days).
  # A fired week 25 days before end_date (< 31 days) has an incomplete follow-up and MUST be excluded.
  pt_edge <- rk_precursor(sig, weeks[61], direction = "up", quantile = 0.90, window = 4,
                          end_date = weeks[80] + 25)
  expect_equal(pt_edge$n_fired, 2L)
  expect_equal(pt_edge$precision, 1)
})
