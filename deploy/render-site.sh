#!/usr/bin/env bash
# Re-render the Quarto site into the directory nginx serves. Renders to a temp dir first so a
# failed render never leaves a half-built site live.
set -euo pipefail
cd /srv/railkit/repo/site
export RAILKIT_DB=${RAILKIT_DB:-railkit}
quarto render --output-dir /srv/railkit/site.new
rsync -a --delete /srv/railkit/site.new/ /srv/railkit/site/
