#!/usr/bin/env bash
# Forced command for the GitHub Actions deploy key (see authorized_keys in setup.sh).
# Accepts exactly one action, "deploy": pull main, migrate, re-render. No shell access.
set -euo pipefail
case "${SSH_ORIGINAL_COMMAND:-}" in
  deploy)
    # Serialize against active refresh/weather renders before mutating the repo checkout.
    exec 9>/srv/railmetry/render.lock
    flock -w 3600 9
    export RAILMETRY_RENDER_LOCKED=1
    cd /srv/railmetry/repo
    git fetch --quiet origin main && git reset --hard origin/main
    RAILMETRY_DSN=postgresql:///railmetry uv run --project python/railmetry railmetry migrate
    /srv/railmetry/repo/deploy/render-site.sh
    echo "deployed $(git rev-parse --short HEAD)";;
  *) echo "denied" >&2; exit 1;;
esac
