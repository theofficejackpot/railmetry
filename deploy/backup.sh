#!/usr/bin/env bash
# Nightly dump of the processed schemas. Raw data is re-downloadable but mart/model outputs are not cheap.
# Optional off-box copy: set RAILMETRY_BACKUP_REMOTE (e.g. an rclone remote:bucket for DO Spaces) in /etc/railmetry/env.
set -euo pipefail
DIR=${RAILMETRY_BACKUP_DIR:-/var/backups/railmetry}; DB=${RAILMETRY_DB:-railmetry}
OUT="$DIR/$DB-$(date +%F).dump"
pg_dump -Fc --no-owner "$DB" > "$OUT.tmp" && mv "$OUT.tmp" "$OUT"
find "$DIR" -name "$DB-*.dump" -mtime +14 -delete
if [ -n "${RAILMETRY_BACKUP_REMOTE:-}" ]; then rclone copy "$OUT" "$RAILMETRY_BACKUP_REMOTE"; fi
echo "backup ok: $OUT ($(du -h "$OUT" | cut -f1))"
