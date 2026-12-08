#!/usr/bin/env Rscript
# Incrementally compute and persist walk-forward service backtest forecasts & anomaly flags
# into mart.service_backtest_forecasts and mart.service_backtest_flags (migration 0025).
#
# Run after `railmetry refresh --source stb_filings` / `stb_ep724` (or anytime for a cold rebuild):
#   Rscript r/railmetry/scripts/run_service_backtest.R [--full]
#
# Because past STB filings are append-only, incremental runs compute only origins strictly newer
# than the latest persisted origin per (railroad_mark, measure) (~<1s weekly) while updating
# `actual` values against current clean.stb_ep724. Cold rebuilds run all 10 series in parallel.

suppressPackageStartupMessages({
  library(railmetry)
  library(DBI)
  library(dplyr)
  library(parallel)
})

args <- commandArgs(trailingOnly = TRUE)
full_rebuild <- "--full" %in% args

con <- rk_connect()
rrs <- c("BNSF", "UP", "CSXT", "NS", "CN")
measures <- c("average_train_speed", "average_terminal_dwell_time")

now <- read_stb(con) |>
  filter(sub_measure == "System", railroad_mark %in% rrs, measure %in% measures) |>
  select(railroad_mark, measure, period_start, value) |>
  collect()

filed <- dbGetQuery(con, "
  SELECT DISTINCT ON (railroad_mark, week_began)
         railroad_mark, week_began AS period_start, system_speed_mph, system_dwell_hours
    FROM clean.stb_filings
   ORDER BY railroad_mark, week_began, filing_date, fetched_at, url
")

weeks <- table(filed$railroad_mark[!is.na(filed$system_speed_mph) & !is.na(filed$system_dwell_hours)])
rrs <- setdiff(rrs, setdiff(rrs, names(weeks)[weeks > 105]))
if (!length(rrs)) {
  message("No railroads with >105 filed weeks; nothing to compute.")
  dbDisconnect(con)
  quit(status = 0)
}

filed_long <- bind_rows(
  transmute(filed, railroad_mark, period_start, measure = "average_train_speed", value = system_speed_mph),
  transmute(filed, railroad_mark, period_start, measure = "average_terminal_dwell_time", value = system_dwell_hours)
)

existing_max <- if (full_rebuild) {
  data.frame(railroad_mark = character(), measure = character(), max_origin = as.Date(character()))
} else {
  dbGetQuery(con, "
    SELECT railroad_mark, measure, max(origin) AS max_origin
      FROM mart.service_backtest_forecasts
     GROUP BY 1, 2
  ")
}
# Disconnect before fork() so libpq sockets are never shared across mclapply workers.
dbDisconnect(con)

series <- expand.grid(railroad_mark = rrs, measure = measures, stringsAsFactors = FALSE)
dc <- parallel::detectCores(logical = TRUE)
if (is.na(dc)) dc <- 1L
n_cores <- max(1L, min(nrow(series), dc - 1L, 10L))

compute_one <- function(i) {
  key <- series[i, ]
  known <- filed_long |>
    filter(railroad_mark == key$railroad_mark, measure == key$measure) |>
    arrange(period_start)
  actual <- now |> filter(railroad_mark == key$railroad_mark, measure == key$measure)

  prev <- existing_max$max_origin[
    existing_max$railroad_mark == key$railroad_mark & existing_max$measure == key$measure
  ]
  if (length(prev) == 1L && !is.na(prev)) {
    k_tidy <- railmetry:::tidy_series(known)
    new_idx <- which(k_tidy$period_start > prev)
    if (!length(new_idx)) return(list(status = "up_to_date"))
    min_train <- max(105L, min(new_idx))
    if (min_train >= nrow(k_tidy)) {
      # Single newest origin: evaluate at nrow(k_tidy)
      min_train <- nrow(k_tidy)
    }
    # rk_backtest_forecasts requires nrow(df) > min_train; handle final single week cleanly
    if (min_train < nrow(k_tidy)) {
      bt <- rk_backtest_forecasts(known, actual, min_train = min_train)
    } else {
      bt <- rk_backtest_forecasts(known, actual, min_train = nrow(k_tidy) - 1L)
      bt$forecasts <- bt$forecasts[bt$forecasts$origin > prev, , drop = FALSE]
      bt$flags <- bt$flags[bt$flags$period_start > prev, , drop = FALSE]
    }
  } else {
    bt <- rk_backtest_forecasts(known, actual)
  }
  list(
    status = "ok",
    forecasts = cbind(key, bt$forecasts, row.names = NULL),
    flags = cbind(key, bt$flags, row.names = NULL)
  )
}

runs <- if (.Platform$OS.type == "unix" && n_cores > 1L) {
  parallel::mclapply(seq_len(nrow(series)), compute_one, mc.cores = n_cores)
} else {
  lapply(seq_len(nrow(series)), compute_one)
}
failed <- vapply(runs, function(x) is.null(x) || inherits(x, "try-error"), logical(1))
if (any(failed)) {
  msgs <- vapply(which(failed), function(idx) {
    x <- runs[[idx]]
    lbl <- paste0(series$railroad_mark[idx], "/", series$measure[idx])
    if (is.null(x)) {
      sprintf("%s: worker returned NULL (likely killed or crashed)", lbl)
    } else {
      cond <- attr(x, "condition")
      msg <- if (!is.null(cond)) conditionMessage(cond) else as.character(x)[1]
      sprintf("%s: %s", lbl, trimws(msg))
    }
  }, character(1))
  stop("Service backtest worker(s) failed:\n", paste(msgs, collapse = "\n"))
}
updated <- Filter(function(x) identical(x$status, "ok"), runs)

fc_new <- bind_rows(lapply(updated, `[[`, "forecasts"))
fl_new <- bind_rows(lapply(updated, `[[`, "flags"))

con <- rk_connect()
on.exit(if (DBI::dbIsValid(con)) dbDisconnect(con), add = TRUE)
dbWithTransaction(con, {
  if (full_rebuild) {
    dbExecute(con, "TRUNCATE mart.service_backtest_forecasts, mart.service_backtest_flags")
  }
  if (nrow(fc_new)) {
    dbWriteTable(con, Id(schema = "pg_temp", table = "fc_stage"), fc_new, overwrite = TRUE, row.names = FALSE)
    dbExecute(con, "
      INSERT INTO mart.service_backtest_forecasts
        (railroad_mark, measure, origin, horizon, method, forecast, lo80, hi80, actual)
      SELECT railroad_mark, measure, origin::date, horizon::int, method, forecast, lo80, hi80, actual
        FROM pg_temp.fc_stage
      ON CONFLICT (railroad_mark, measure, origin, horizon, method) DO UPDATE SET
        forecast = EXCLUDED.forecast,
        lo80     = EXCLUDED.lo80,
        hi80     = EXCLUDED.hi80,
        actual   = EXCLUDED.actual
    ")
  }
  if (nrow(fl_new)) {
    dbWriteTable(con, Id(schema = "pg_temp", table = "fl_stage"), fl_new, overwrite = TRUE, row.names = FALSE)
    dbExecute(con, "
      INSERT INTO mart.service_backtest_flags (railroad_mark, measure, period_start, z)
      SELECT railroad_mark, measure, period_start::date, z
        FROM pg_temp.fl_stage
      ON CONFLICT (railroad_mark, measure, period_start) DO UPDATE SET z = EXCLUDED.z
    ")
  }
  # Refresh actual outcomes across persisted rows using deterministic nearest non-null EP 724 match within +/-3 days
  dbExecute(con, "
    WITH targets AS (
      SELECT DISTINCT railroad_mark, measure, origin, horizon
        FROM mart.service_backtest_forecasts
    ),
    matched AS (
      SELECT t.railroad_mark, t.measure, t.origin, t.horizon, s.value
        FROM targets t
        CROSS JOIN LATERAL (
          SELECT s.value
            FROM clean.stb_ep724 s
           WHERE s.sub_measure = 'System'
             AND s.railroad_mark = t.railroad_mark
             AND s.measure = t.measure
             AND s.value IS NOT NULL
             AND abs(s.period_start - (t.origin + (7 * t.horizon))) <= 3
           ORDER BY abs(s.period_start - (t.origin + (7 * t.horizon))), s.period_start ASC
           LIMIT 1
        ) s
    )
    UPDATE mart.service_backtest_forecasts f
       SET actual = m.value
      FROM matched m
     WHERE f.railroad_mark = m.railroad_mark
       AND f.measure = m.measure
       AND f.origin = m.origin
       AND f.horizon = m.horizon
       AND f.actual IS DISTINCT FROM m.value
  ")
})

cat(sprintf("service backtest persisted: +%d forecast rows, +%d flag rows (mode=%s, cores=%d)\n",
            nrow(fc_new), nrow(fl_new), if (full_rebuild) "full" else "incremental", n_cores))
dbDisconnect(con)
