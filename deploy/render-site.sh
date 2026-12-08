#!/usr/bin/env bash
# Re-render the Quarto site into the directory nginx serves. Renders to a temp dir first so a
# failed render never leaves a half-built site live.
# Usage: deploy/render-site.sh [--weather-only]
set -euo pipefail
weather_only=0
for a in "$@"; do
  case $a in
    --weather-only) weather_only=1 ;;
    *) echo "render-site: unknown option $a" >&2; exit 1 ;;
  esac
done

# The weekly refresh, the daily weather job and a deploy all render here, so take turns.
if [ "${RAILMETRY_RENDER_LOCKED:-0}" != 1 ]; then
  exec 9>/srv/railmetry/render.lock
  flock -w 3600 9
fi
mkdir -p /srv/railmetry/Rlib
export R_LIBS=/srv/railmetry/Rlib
export RAILMETRY_DB=${RAILMETRY_DB:-railmetry}
cd /srv/railmetry/repo/site

if [ "$weather_only" = 1 ]; then
  # Only index.qmd reads clean.nws_forecast; skip R CMD INSTALL (if installed) and full 12-page render.
  if [ ! -d /srv/railmetry/Rlib/railmetry ]; then
    R CMD INSTALL --library=/srv/railmetry/Rlib /srv/railmetry/repo/r/railmetry
  fi
  rm -f /srv/railmetry/site.new/map-data.js map-data.js
  quarto render index.qmd --output-dir /srv/railmetry/site.new
  rsync -a --delay-updates /srv/railmetry/site.new/index.html /srv/railmetry/site/
  if [ -f /srv/railmetry/site.new/map-data.js ]; then
    rsync -a --delay-updates /srv/railmetry/site.new/map-data.js /srv/railmetry/site/
  else
    rm -f /srv/railmetry/site/map-data.js
  fi
else
  # Install the R package from this checkout so R code changes ship with each deploy.
  R CMD INSTALL --library=/srv/railmetry/Rlib /srv/railmetry/repo/r/railmetry
  rm -rf /srv/railmetry/site.new
  quarto render --output-dir /srv/railmetry/site.new
  rsync -a --delete --delay-updates /srv/railmetry/site.new/ /srv/railmetry/site/
fi
