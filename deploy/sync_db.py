#!/usr/bin/env python3
"""Atomic, compressed data sync from local Postgres to a private remote DB via SSH hop.

Topology:
    local pg_dump ──► gzip ──► ssh <RAILMETRY_SSH_HOST> ──► gunzip | psql -> <RAILMETRY_DB_HOST>:<port>

Remote settings come from environment variables or gitignored deploy/publish.env (see
deploy/publish.env.example). Relies on ~/.pgpass on the SSH hop so no database passwords are
stored locally or passed on command lines. Run `python3 deploy/migrate.py --target all` before
syncing after schema changes.

Examples:
    python3 deploy/sync_db.py --dry-run
    python3 deploy/sync_db.py --scope curated
    python3 deploy/sync_db.py --scope full
"""
from __future__ import annotations

import argparse
import gzip
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import load_publish_env as _load_publish_env, pg_bin as _pg_bin

CURATED_TABLES = [
    "raw.fra_crossing_inventory",
    "mart.crossing_snapshots",
    "mart.crossing_churn_audit",
    "mart.model_run",
    "mart.crossing_model_eval",
    "mart.crossing_model_scores",
    "mart.service_backtest_forecasts",
    "mart.service_backtest_flags",
]

# PG 17.6+/18+/19 pg_dump directives unsupported by PG 16 psql/servers.
_SKIP_DUMP_RE = re.compile(
    rb"^(?:SET\s+transaction_timeout\s*=|\\(?:un)?restrict(?:\s|$))"
)

FULL_EXTRA_TABLES = [
    "raw.fra_crossing_history",
]

CURATED_MATVIEWS = [
    "clean.fra_crossing_inventory",
    "mart.crossing_counts",
    "mart.fra_fatal_crossing_incidents",
]

FULL_EXTRA_MATVIEWS = [
    "clean.fra_crossing_history",
]


def _local_stats(dsn: str, tables: list[str]) -> list[tuple[str, int, str]]:
    """Fetch approximate row counts and relation sizes in a single metadata query (<5 ms)."""
    psql = _pg_bin("psql")
    values_sql = ", ".join(f"('{t}', {idx})" for idx, t in enumerate(tables))
    sql = (
        f"WITH req(tbl, ord) AS (VALUES {values_sql}) "
        "SELECT r.tbl, COALESCE(c.oid::text, ''), "
        "COALESCE(NULLIF(s.n_live_tup, 0), NULLIF(c.reltuples::bigint, -1), 0), "
        "COALESCE(pg_size_pretty(pg_total_relation_size(c.oid)), '') "
        "FROM req r "
        "LEFT JOIN pg_class c ON c.oid = to_regclass(r.tbl) "
        "LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid "
        "ORDER BY r.ord;"
    )
    out = subprocess.check_output([psql, "-X", "-A", "-t", "-F", "\t", dsn, "-c", sql], text=True).strip()
    rows = []
    missing = []
    for line in out.splitlines():
        if not line.strip():
            continue
        t, oid_str, n_str, sz = line.split("\t")
        if not oid_str:
            missing.append(t)
            continue
        rows.append((t, max(int(float(n_str)), 0), sz))
    if missing:
        raise RuntimeError(f"missing local table(s): {', '.join(missing)}")
    if len(rows) != len(tables):
        raise RuntimeError(f"expected stats for {len(tables)} tables, got {len(rows)}")
    return rows


def sync(
    *,
    local_dsn: str,
    ssh_host: str,
    remote_host: str,
    remote_port: int,
    remote_db: str,
    remote_user: str,
    scope: str,
    dry_run: bool,
) -> None:
    tables = list(CURATED_TABLES) + (list(FULL_EXTRA_TABLES) if scope == "full" else [])
    matviews = list(CURATED_MATVIEWS) + (list(FULL_EXTRA_MATVIEWS) if scope == "full" else [])

    stats = _local_stats(local_dsn, tables)
    print(f"Sync scope={scope} -> {ssh_host}->{remote_host}/{remote_db}:")
    for t, n, sz in stats:
        print(f"  {t:34s}  {n:>10,d} rows  ({sz})")
    print("  Refresh matviews:", ", ".join(matviews))
    if dry_run:
        print("dry-run: no data transferred.")
        return

    pg_dump = _pg_bin("pg_dump")
    dump_cmd = [
        pg_dump,
        "--data-only",
        "--no-owner",
        "--no-privileges",
        local_dsn,
    ]
    for t in tables:
        dump_cmd.extend(["-t", t])

    remote_psql = " ".join(
        shlex.quote(x)
        for x in [
            "psql", "-v", "ON_ERROR_STOP=1", "-X", "-q",
            "-h", remote_host, "-p", str(remote_port),
            "-U", remote_user, "-d", remote_db,
        ]
    )
    remote_pipeline = f"bash -o pipefail -c {shlex.quote(f'gunzip -c | {remote_psql}')}"
    ssh_cmd = ["ssh", "-o", "BatchMode=yes", ssh_host, remote_pipeline]

    # Note: omit --disable-triggers (requires superuser); pg_dump orders FK parents before children.
    # Avoid stdout/stderr PIPE deadlocks by streaming remote output directly to our stderr/stdout.
    trunc_sql = (
        "BEGIN;\n"
        "SET LOCAL synchronous_commit = off;\n"
        f"TRUNCATE {', '.join(tables)} RESTART IDENTITY;\n"
    )
    post_lines = [f"REFRESH MATERIALIZED VIEW {mv};" for mv in matviews]
    post_lines.append("COMMIT;")
    for t in [*tables, *matviews]:
        post_lines.append(f"ANALYZE {t};")
    post_sql = "\n" + "\n".join(post_lines) + "\n"

    dump_proc = subprocess.Popen(dump_cmd, stdout=subprocess.PIPE)
    ssh_proc = subprocess.Popen(ssh_cmd, stdin=subprocess.PIPE)
    assert dump_proc.stdout is not None and ssh_proc.stdin is not None

    sent_raw = 0
    rc_dump: int | None = None
    broken_pipe = False
    terminated_dump = False
    try:
        with gzip.GzipFile(fileobj=ssh_proc.stdin, mode="wb", compresslevel=6) as gz:
            gz.write(trunc_sql.encode("utf-8"))
            buf = bytearray()
            in_copy = False
            for line in dump_proc.stdout:
                if in_copy:
                    if line in (b"\\.\n", b"\\.\r\n", b"\\."):
                        in_copy = False
                else:
                    stripped = line.strip()
                    if _SKIP_DUMP_RE.match(stripped):
                        continue
                    if stripped.startswith(b"COPY ") and stripped.endswith(b" FROM stdin;"):
                        in_copy = True
                buf.extend(line)
                sent_raw += len(line)
                if len(buf) >= 262144:
                    gz.write(buf)
                    buf.clear()
            if buf:
                gz.write(buf)
                buf.clear()
            # CRITICAL: verify pg_dump exited cleanly BEFORE sending COMMIT!
            # Otherwise a failed/empty pg_dump would commit TRUNCATE and wipe the remote DB.
            # On failure or empty dump, omit COMMIT (do not inject ROLLBACK into a potentially
            # open COPY block; Postgres rolls back an uncommitted transaction on EOF).
            dump_proc.stdout.close()
            rc_dump = dump_proc.wait()
            if rc_dump == 0 and sent_raw > 0:
                gz.write(post_sql.encode("utf-8"))
    except BrokenPipeError:
        broken_pipe = True
    finally:
        if not dump_proc.stdout.closed:
            dump_proc.stdout.close()
        if broken_pipe and dump_proc.poll() is None:
            dump_proc.terminate()
            terminated_dump = True
        try:
            ssh_proc.stdin.close()
        except BrokenPipeError:
            pass

    if rc_dump is None:
        rc_dump = dump_proc.wait()
    rc_ssh = ssh_proc.wait()

    if rc_dump != 0 and rc_dump != -13 and not (terminated_dump and rc_dump == -15):
        suffix = f"; remote psql exited {rc_ssh}" if rc_ssh != 0 else "; remote transaction rolled back"
        raise RuntimeError(f"pg_dump failed (exit {rc_dump}){suffix}")
    if rc_ssh != 0:
        raise RuntimeError(f"remote psql failed (exit {rc_ssh})")
    if rc_dump != 0:
        raise RuntimeError(f"pg_dump failed (exit {rc_dump}); remote transaction rolled back")
    if sent_raw == 0:
        raise RuntimeError("pg_dump produced 0 bytes; remote transaction rolled back")

    print(f"Synced {sent_raw / (1024 * 1024):.1f} MiB uncompressed SQL atomically to {remote_host}/{remote_db}.")


def main(argv: list[str] | None = None) -> int:
    cfg = _load_publish_env()
    env = lambda k, d="": os.environ.get(k) or cfg.get(k) or d
    p = argparse.ArgumentParser(description="Atomic compressed sync from local Postgres to remote Postgres via SSH hop.")
    p.add_argument("--scope", choices=("curated", "full"), default="curated")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--local-dsn", default=env("RAILMETRY_DSN", "postgresql:///railmetry_dev"))
    p.add_argument("--ssh-host", default=env("RAILMETRY_SSH_HOST") or env("DEPLOY_HOST"))
    p.add_argument("--remote-host", default=env("RAILMETRY_DB_HOST"))
    p.add_argument("--remote-port", type=int, default=int(env("RAILMETRY_DB_PORT", "5432")))
    p.add_argument("--remote-db", default=env("RAILMETRY_DB_NAME", "railmetry"))
    p.add_argument("--remote-user", default=env("RAILMETRY_DB_USER", "railmetry"))
    a = p.parse_args(argv)
    if not a.ssh_host or not a.remote_host:
        raise RuntimeError("set RAILMETRY_SSH_HOST and RAILMETRY_DB_HOST (or deploy/publish.env) before syncing")
    sync(
        local_dsn=a.local_dsn,
        ssh_host=a.ssh_host,
        remote_host=a.remote_host,
        remote_port=a.remote_port,
        remote_db=a.remote_db,
        remote_user=a.remote_user,
        scope=a.scope,
        dry_run=a.dry_run,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"sync_db: {exc}", file=sys.stderr)
        raise SystemExit(1)
