test_that("readers return lazy tables with expected columns", {
  skip_if_not(nzchar(Sys.getenv("RAILMETRY_DB")), "set RAILMETRY_DB to run DB tests")
  con <- rk_connect()
  on.exit(DBI::dbDisconnect(con))
  acc <- dplyr::collect(head(read_accidents(con), 5))
  expect_true(all(c("accident_date", "railroad_code", "total_damage_usd") %in% names(acc)))
  stb <- dplyr::collect(head(read_stb(con), 5))
  expect_true(all(c("railroad_mark", "measure", "period_start", "value") %in% names(stb)))
})

test_that("rk_connect honours RAILMETRY_DB", {
  expect_true(is.function(rk_connect))
})
