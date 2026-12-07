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
