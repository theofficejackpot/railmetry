test_that("readers return lazy tables with expected columns", {
  skip_if_not(nzchar(Sys.getenv("RAILMETRY_DB")), "set RAILMETRY_DB to run DB tests")
  con <- rk_connect()
  on.exit(DBI::dbDisconnect(con))
  acc <- dplyr::collect(head(read_accidents(con), 5))
  expect_true(all(c("accident_date", "railroad_code", "total_damage_usd") %in% names(acc)))
  stb <- dplyr::collect(head(read_stb(con), 5))
  expect_true(all(c("railroad_mark", "measure", "period_start", "value") %in% names(stb)))
  cx <- dplyr::collect(head(read_crossings(con), 5))
  expect_true(all(c("crossing_id", "is_open", "state") %in% names(cx)))
  expect_null(rk_latest_run(con, "__nonexistent_family__", "__nonexistent_variant__"))
})

test_that("rk_connect default dbname honours RAILMETRY_DB", {
  old <- Sys.getenv("RAILMETRY_DB", unset = NA)
  on.exit(if (is.na(old)) Sys.unsetenv("RAILMETRY_DB") else Sys.setenv(RAILMETRY_DB = old))
  Sys.setenv(RAILMETRY_DB = "custom_railmetry_test")
  expect_equal(eval(formals(rk_connect)$dbname), "custom_railmetry_test")
  Sys.unsetenv("RAILMETRY_DB")
  expect_equal(eval(formals(rk_connect)$dbname), "railmetry_dev")
})

test_that("rk_latest_run handles NA and JSON null in params_json/metrics_json while preserving keys", {
  fake_row <- data.frame(
    run_id = 1L,
    created_at = as.POSIXct("2026-01-01 00:00:00", tz = "UTC"),
    model_family = "test_fam",
    variant = "test_var",
    data_as_of = as.Date("2026-01-01"),
    train_start = 2015L,
    train_end = 2021L,
    test_start = 2022L,
    test_end = 2025L,
    params_json = NA_character_,
    metrics_json = "null",
    stringsAsFactors = FALSE
  )
  testthat::local_mocked_bindings(
    dbGetQuery = function(conn, statement, ...) fake_row,
    .package = "DBI"
  )
  res <- rk_latest_run(NULL, "test_fam", "test_var")
  expect_true("params" %in% names(res))
  expect_true("metrics" %in% names(res))
  expect_null(res$params)
  expect_null(res$metrics)
})
