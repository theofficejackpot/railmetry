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
  during <- data.frame(period_start = weeks, value = c(rep(10, 60), rep(15, 40)))
  expect_false(rk_precursor(during, weeks[61])$onsets$elevated)
})
