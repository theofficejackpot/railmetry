#!/usr/bin/env bash
# Publish the built site as static files to an existing web server.
#
# Renders on THIS machine (which has the database) and copies site/_site to the web root over SSH.
# It changes nothing else on the server: no packages, nginx, certificates or services.
#
# Settings come from deploy/publish.env (ignored by git) or the environment:
#   DEPLOY_HOST  SSH target, e.g. user@server or a ~/.ssh/config alias; "local" copies on this machine
#   DEPLOY_PATH  web root (default /var/www/railmetry; must end in /railmetry)
#   SITE_URL     address to check afterwards (default https://railmetry.com)
#
# Usage: deploy/publish.sh [--dry-run] [--refresh] [--no-render]
#   --dry-run    show what would change on the server, change nothing
#   --refresh    fetch a new weather forecast first (a few minutes)
#   --no-render  publish the existing site/_site
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(dirname "$here")
if [ -f "$here/publish.env" ]; then
  # Values already in the environment win over the file.
  env_host=${DEPLOY_HOST:-} env_path=${DEPLOY_PATH:-} env_url=${SITE_URL:-}
  # shellcheck source=/dev/null
  . "$here/publish.env"
  DEPLOY_HOST=${env_host:-${DEPLOY_HOST:-}}
  DEPLOY_PATH=${env_path:-${DEPLOY_PATH:-}}
  SITE_URL=${env_url:-${SITE_URL:-}}
fi
DEPLOY_PATH=${DEPLOY_PATH:-/var/www/railmetry}
SITE_URL=${SITE_URL:-https://railmetry.com}

die() { echo "publish: $*" >&2; exit 1; }
dry=0; refresh=0; render=1
for a in "$@"; do
  case $a in
    --dry-run) dry=1 ;;
    --refresh) refresh=1 ;;
    --no-render) render=0 ;;
    *) die "unknown option $a" ;;
  esac
done

[ -n "${DEPLOY_HOST:-}" ] || die "set DEPLOY_HOST (copy deploy/publish.env.example to deploy/publish.env)"
# rsync --delete removes whatever is not in the build, so be strict about where it points.
case $DEPLOY_PATH in
  /*/railmetry) ;;
  *) die "DEPLOY_PATH must be an absolute path ending in /railmetry, got '$DEPLOY_PATH'" ;;
esac
command -v rsync >/dev/null || die "rsync not found"
PATH="$HOME/.local/opt/quarto/bin:$PATH"

if [ "$refresh" = 1 ]; then
  echo "== weather forecast"
  (cd "$repo/python/railmetry" && uv run railmetry refresh --source nws_forecast)
fi
if [ "$render" = 1 ]; then
  echo "== render (about 3 minutes)"
  command -v quarto >/dev/null || die "quarto not found"
  R CMD INSTALL "$repo/r/railmetry" >/dev/null 2>&1 || die "could not install the R package"
  (cd "$repo/site" && quarto render) || die "render failed; nothing was published"
fi

built="$repo/site/_site"
for f in index.html map.js map-data.js search.json methods.html pages/service-pulse.html pages/crossing-risk.html; do
  [ -s "$built/$f" ] || die "build is incomplete ($f is missing); nothing was published"
done

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
# Only web file types go to the server. Anything else in the build (a stray script, data file or
# editor leftover) is left behind and reported.
(cd "$built" && find . -type f ! -name '.*' \( -name '*.html' -o -name '*.css' -o -name '*.js' -o -name '*.json' \
  -o -name '*.png' -o -name '*.svg' -o -name '*.woff' -o -name '*.woff2' \) -print0) |
  while IFS= read -r -d '' f; do
    mkdir -p "$stage/$(dirname "$f")"
    cp "$built/$f" "$stage/$f"
  done
total=$(find "$built" -type f | wc -l | tr -d ' ')
kept=$(find "$stage" -type f | wc -l | tr -d ' ')
echo "== $kept of $total built files to publish ($(du -sh "$stage" | cut -f1))"
[ "$kept" = "$total" ] || echo "   left behind: $((total - kept)) file(s) that are not web assets"
chmod -R u=rwX,go=rX "$stage"

if [ "$DEPLOY_HOST" = local ]; then
  target="$DEPLOY_PATH/"
  [ "$dry" = 1 ] || mkdir -p "$DEPLOY_PATH"
else
  target="$DEPLOY_HOST:$DEPLOY_PATH/"
  ssh -o BatchMode=yes "$DEPLOY_HOST" "test -w '$DEPLOY_PATH'" ||
    die "cannot log in with an SSH key, or $DEPLOY_PATH is not writable by that user"
fi

# --checksum: every render rewrites timestamps, so compare contents and send only what changed.
flags=(-rlpz --checksum --delete --delay-updates --exclude=.well-known/)
if [ "$dry" = 1 ]; then
  echo "== dry run: changes that would be made to $DEPLOY_PATH"
  rsync "${flags[@]}" --dry-run --itemize-changes "$stage/" "$target"
  echo "== nothing was changed"
  exit 0
fi
echo "== copy to $DEPLOY_PATH"
rsync "${flags[@]}" "$stage/" "$target"

echo "== check $SITE_URL"
bad=0
for p in / /pages/service-pulse.html /pages/crossing-risk.html /methods.html /search.json /map.js /map-data.js; do
  code=$(curl -s -o /dev/null --max-time 30 -w '%{http_code}' "$SITE_URL$p") || code=000
  echo "$code $p"
  [ "$code" = 200 ] || bad=1
done
home=$(curl -s --max-time 30 "$SITE_URL/") || home=""
grep -q 'id="watch-map"' <<<"$home" || { echo "home page is not the new build"; bad=1; }
[ "$bad" = 0 ] || die "published, but some checks failed (see above)"
echo "published: $SITE_URL"
