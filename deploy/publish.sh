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
# Usage: deploy/publish.sh [--dry-run] [--refresh] [--weather-only] [--no-render]
#   --dry-run      show what would change on the server, change nothing
#   --refresh      fetch a new weather forecast first (a few seconds)
#   --weather-only render only index.qmd (skip full 12-page rebuild)
#   --no-render    publish the existing site/_site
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
dry=0; refresh=0; render=1; weather_only=0
for a in "$@"; do
  case $a in
    --dry-run) dry=1 ;;
    --refresh) refresh=1 ;;
    --weather-only) weather_only=1 ;;
    --no-render) render=0 ;;
    *) die "unknown option $a" ;;
  esac
done

[ -n "${DEPLOY_HOST:-}" ] || die "set DEPLOY_HOST (copy deploy/publish.env.example to deploy/publish.env)"
# rsync --delete removes whatever is not in the build, so be strict about where it points.
case $DEPLOY_PATH in
  *../*|*/..|*/..*) die "DEPLOY_PATH must not contain '..': '$DEPLOY_PATH'" ;;
  /*/railmetry) ;;
  *) die "DEPLOY_PATH must be an absolute path ending in /railmetry, got '$DEPLOY_PATH'" ;;
esac
command -v rsync >/dev/null || die "rsync not found"
PATH="$HOME/.local/opt/quarto/bin:$PATH"

if [ "$refresh" = 1 ]; then
  echo "== weather forecast"
  (cd "$repo/python/railmetry" && uv run railmetry refresh --source nws_forecast)
fi
built="$repo/site/_site"
if [ "$render" = 1 ]; then
  command -v quarto >/dev/null || die "quarto not found"
  if [ "$weather_only" = 1 ]; then
    echo "== render index.qmd (--weather-only)"
    rm -f "$built/map-data.js" "$repo/site/map-data.js"
    (cd "$repo/site" && quarto render index.qmd) || die "render failed; nothing was published"
  else
    echo "== render"
    R CMD INSTALL "$repo/r/railmetry" >/dev/null 2>&1 || die "could not install the R package"
    (cd "$repo/site" && quarto render) || die "render failed; nothing was published"
  fi
fi

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
if [ "$weather_only" = 1 ]; then
  [ -s "$built/index.html" ] || die "build is incomplete (index.html is missing); nothing was published"
  cp -p "$built/index.html" "$stage/"
  if [ -s "$built/map-data.js" ]; then
    cp -p "$built/map-data.js" "$stage/"
  fi
  kept=$(find "$stage" -type f | wc -l | tr -d ' ')
  echo "== $kept file(s) to publish (--weather-only, $(du -sh "$stage" | cut -f1))"
else
  for f in index.html map.js map-data.js search.json methods.html pages/service-pulse.html pages/crossing-risk.html; do
    [ -s "$built/$f" ] || die "build is incomplete ($f is missing); nothing was published"
  done
  # Only web file types go to the server. Anything else in the build (a stray script, data file or
  # editor leftover) is left behind and reported.
  rsync -a \
    --exclude='.*' \
    --include='*/' \
    --include='*.html' --include='*.css' --include='*.js' --include='*.json' \
    --include='*.png' --include='*.svg' --include='*.woff' --include='*.woff2' \
    --exclude='*' \
    --prune-empty-dirs \
    "$built/" "$stage/"
  total=$(find "$built" -type f | wc -l | tr -d ' ')
  kept=$(find "$stage" -type f | wc -l | tr -d ' ')
  echo "== $kept of $total built files to publish ($(du -sh "$stage" | cut -f1))"
  [ "$kept" = "$total" ] || echo "   left behind: $((total - kept)) file(s) that are not web assets"
fi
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
if [ "$weather_only" = 1 ]; then
  flags=(-rlpz --checksum --delay-updates)
else
  flags=(-rlpz --checksum --delete --delay-updates --exclude=.well-known/)
fi
if [ "$dry" = 1 ]; then
  echo "== dry run: changes that would be made to $DEPLOY_PATH"
  rsync "${flags[@]}" --dry-run --itemize-changes "$stage/" "$target"
  echo "== nothing was changed"
  exit 0
fi
echo "== copy to $DEPLOY_PATH"
rsync "${flags[@]}" "$stage/" "$target"
if [ "$weather_only" = 1 ] && [ ! -s "$built/map-data.js" ]; then
  if [ "$DEPLOY_HOST" = local ]; then
    rm -f "$DEPLOY_PATH/map-data.js"
  else
    ssh -o BatchMode=yes "$DEPLOY_HOST" "rm -f '$DEPLOY_PATH/map-data.js'"
  fi
fi

echo "== check $SITE_URL"
bad=0
check_paths=(/ /pages/service-pulse.html /pages/crossing-risk.html /methods.html /search.json /map.js)
if [ "$weather_only" = 0 ] || [ -s "$built/map-data.js" ]; then
  check_paths+=(/map-data.js)
fi
for p in "${check_paths[@]}"; do
  code=$(curl -s -o /dev/null --max-time 30 -w '%{http_code}' "$SITE_URL$p") || code=000
  echo "$code $p"
  [ "$code" = 200 ] || bad=1
done
home=$(curl -s --max-time 30 "$SITE_URL/") || home=""
grep -q 'id="watch-map"' <<<"$home" || { echo "home page is not the new build"; bad=1; }
[ "$bad" = 0 ] || die "published, but some checks failed (see above)"
echo "published: $SITE_URL"
