#!/usr/bin/env bash
# Re-render the Quarto site into the directory nginx serves. Renders to a temp dir first so a
# failed render never leaves a half-built site live.
set -euo pipefail
# The weekly refresh, the daily weather job and a deploy all render here, so take turns.
exec 9>/srv/railmetry/render.lock
flock -w 3600 9
# Install the R package from this checkout so R code changes ship with each deploy.
mkdir -p /srv/railmetry/Rlib
export R_LIBS=/srv/railmetry/Rlib
R CMD INSTALL --library=/srv/railmetry/Rlib /srv/railmetry/repo/r/railmetry
cd /srv/railmetry/repo/site
export RAILMETRY_DB=${RAILMETRY_DB:-railmetry}
quarto render --output-dir /srv/railmetry/site.new
rsync -a --delete /srv/railmetry/site.new/ /srv/railmetry/site/
