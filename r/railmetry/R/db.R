#' Connect to the railmetry Postgres database
#'
#' Uses `RAILMETRY_DB` (default `railmetry_dev`) plus standard libpq env vars
#' (PGHOST, PGUSER, ...). Read-only use is intended.
#' @export
rk_connect <- function(dbname = Sys.getenv("RAILMETRY_DB", "railmetry_dev")) {
  DBI::dbConnect(RPostgres::Postgres(), dbname = dbname)
}

lazy_tbl <- function(con, schema, table) {
  dplyr::tbl(con, dbplyr::in_schema(schema, table))
}

#' FRA Form 54 rail equipment accidents (typed). Lazy; `collect()` to materialise.
#' Note: only about a third of rows have latitude/longitude.
#' @export
read_accidents <- function(con) lazy_tbl(con, "clean", "fra_accidents")

#' STB EP 724 weekly service metrics (long format: measure, sub_measure, value)
#' @export
read_stb <- function(con) lazy_tbl(con, "clean", "stb_ep724")

#' FRA Form 71 crossing inventory (current values only; filter `is_open`)
#' @export
read_crossings <- function(con) lazy_tbl(con, "clean", "fra_crossing_inventory")

#' Fetch the latest persisted model run metadata and parsed metrics JSONB
#'
#' @param con DBI connection
#' @param family `mart.model_run.model_family` value
#' @param variant `mart.model_run.variant` value
#' @return list with row columns plus parsed `metrics`, or `NULL` if no run exists
#' @export
rk_latest_run <- function(con, family, variant) {
  df <- DBI::dbGetQuery(
    con,
    paste(
      "SELECT run_id, created_at, model_family, variant, data_as_of,",
      "train_start, train_end, test_start, test_end,",
      "params::text AS params_json, metrics::text AS metrics_json",
      "FROM mart.model_run",
      "WHERE model_family = $1 AND variant = $2",
      "ORDER BY created_at DESC, run_id DESC LIMIT 1"
    ),
    params = list(family, variant)
  )
  if (!nrow(df)) return(NULL)
  parse_json <- function(x) {
    if (is.na(x) || !nzchar(x)) NULL else jsonlite::fromJSON(x, simplifyVector = TRUE)
  }
  out <- as.list(df[1, setdiff(names(df), c("params_json", "metrics_json")), drop = FALSE])
  out["params"] <- list(parse_json(df$params_json[1]))
  out["metrics"] <- list(parse_json(df$metrics_json[1]))
  out
}
