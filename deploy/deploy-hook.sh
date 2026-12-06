#!/usr/bin/env bash
# Forced command for the GitHub Actions deploy key (see authorized_keys in setup.sh).
# Accepts exactly one action, "deploy": pull main, migrate, re-render. No shell access.
set -euo pipefail
case "${SSH_ORIGINAL_COMMAND:-}" in
  deploy)
    cd /srv/railkit/repo
    git fetch --quiet origin main && git reset --hard origin/main
    RAILKIT_DSN=postgresql:///railkit uv run --project python/railkit railkit migrate
    /srv/railkit/repo/deploy/render-site.sh
    echo "deployed $(git rev-parse --short HEAD)";;
  *) echo "denied" >&2; exit 1;;
esac
