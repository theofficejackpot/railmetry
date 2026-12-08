#!/usr/bin/env bash
# Prove the latest backup restores: load into a scratch DB and verify persisted mart.* table counts, then drop it.
# Note: requires a Postgres role with CREATEDB / superuser (e.g. `sudo -u postgres`) when PostGIS extension creation is present.
set -euo pipefail
DIR=${RAILMETRY_BACKUP_DIR:-/var/backups/railmetry}; DB=${RAILMETRY_DB:-railmetry}; SCRATCH=${DB}_restore_test
LATEST=$(find "$DIR" -maxdepth 1 -type f -name "$DB-*.dump" -print0 | xargs -0 -r stat -c '%Y %n' 2>/dev/null | sort -rn | awk 'NR==1{sub(/^[^ ]+ /,""); print}' || true)
if [ -z "$LATEST" ]; then
  # macOS/BSD fallback when GNU stat -c is unavailable
  LATEST=$(find "$DIR" -maxdepth 1 -type f -name "$DB-*.dump" -print0 | xargs -0 -r stat -f '%m %N' 2>/dev/null | sort -rn | awk 'NR==1{sub(/^[^ ]+ /,""); print}' || true)
fi
[ -n "$LATEST" ] && [ -s "$LATEST" ] || { echo "restore-test: no non-empty backup found for $DB in $DIR" >&2; exit 1; }
trap 'dropdb --if-exists "$SCRATCH"' EXIT
dropdb --if-exists "$SCRATCH"
createdb "$SCRATCH"
pg_restore --exit-on-error --no-owner -d "$SCRATCH" "$LATEST"
has_live=0
if psql -d "$DB" -c 'SELECT 1' >/dev/null 2>&1; then
  has_live=1
fi
total_restored=0
for tbl in mart.model_run mart.crossing_snapshots mart.subdivision mart.accident_track; do
  n_scratch=$(psql -d "$SCRATCH" -tAc "SELECT count(*) FROM $tbl")
  total_restored=$((total_restored + ${n_scratch:-0}))
  if [ "$has_live" = 1 ]; then
    n_live=$(psql -d "$DB" -tAc "SELECT count(*) FROM $tbl")
    echo "restore-test: $tbl restored=$n_scratch live=$n_live"
    if [ "${n_live:-0}" -gt 0 ] && [ "${n_scratch:-0}" -ne "${n_live:-0}" ]; then
      echo "restore-test: $tbl count mismatch (restored=$n_scratch live=$n_live)!" >&2
      exit 1
    fi
  else
    echo "restore-test: $tbl restored=$n_scratch (no local $DB to compare)"
  fi
done
if [ "$total_restored" -eq 0 ]; then
  echo "restore-test: all checked mart.* tables restored 0 rows!" >&2
  exit 1
fi
echo "restore-test ok: $LATEST"
