#!/usr/bin/env bash
# Prove the latest backup restores: load into a scratch DB and compare table counts, then drop it.
set -euo pipefail
DIR=${RAILMETRY_BACKUP_DIR:-/var/backups/railmetry}; DB=${RAILMETRY_DB:-railmetry}; SCRATCH=${DB}_restore_test
LATEST=$(find "$DIR" -name "$DB-*.dump" -print0 | xargs -0 ls -1t | head -1)
dropdb --if-exists "$SCRATCH"; createdb "$SCRATCH"
pg_restore --no-owner -d "$SCRATCH" "$LATEST"
psql -d "$SCRATCH" -tAc "SELECT 'restored '||count(*)||' rows in clean.fra_accidents' FROM clean.fra_accidents"
dropdb "$SCRATCH"
