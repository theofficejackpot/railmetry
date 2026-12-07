#!/usr/bin/env bash
# Re-render the Quarto site into the directory nginx serves. Renders to a temp dir first so a
# failed render never leaves a half-built site live.
set -euo pipefail
# The weekly refresh, the daily weather job and a deploy all render here, so take turns.
exec 9>/srv/railkit/render.lock
flock -w 3600 9
# Install the R package from this checkout so R code changes ship with each deploy.
mkdir -p /srv/railkit/Rlib
export R_LIBS=/srv/railkit/Rlib
R CMD INSTALL --library=/srv/railkit/Rlib /srv/railkit/repo/r/railkit
cd /srv/railkit/repo/site
export RAILKIT_DB=${RAILKIT_DB:-railkit}
quarto render --output-dir /srv/railkit/site.new
rsync -a --delete /srv/railkit/site.new/ /srv/railkit/site/
