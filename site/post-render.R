# map-data.js is written while index.qmd renders, after Quarto has collected resources, so copy it now.
out <- Sys.getenv("QUARTO_PROJECT_OUTPUT_DIR", "_site")
if (file.exists("map-data.js")) {
  stopifnot(file.copy("map-data.js", out, overwrite = TRUE))
} else {
  unlink(file.path(out, "map-data.js"))
}
