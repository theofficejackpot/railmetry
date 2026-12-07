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
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

CURATED_TABLES = [
    "raw.fra_crossing_inventory",
    "mart.crossing_snapshots",
    "mart.crossing_churn_audit",
    "mart.model_run",
    "mart.crossing_model_eval",
    "mart.crossing_model_scores",
]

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


def _pg_bin(name: str) -> str:
    for cand in (
        shutil.which(name),
        f"/opt/homebrew/opt/postgresql@18/bin/{name}",
        f"/usr/local/opt/postgresql@18/bin/{name}",
    ):
        if cand and Path(cand).exists():
            return cand
    raise RuntimeError(f"{name} not found on PATH")


def _local_stats(dsn: str, tables: list[str]) -> list[tuple[str, int, str]]:
    psql = _pg_bin("psql")
    rows = []
    for t in tables:
        sql = f"SELECT count(*), pg_size_pretty(pg_total_relation_size('{t}')) FROM {t};"
        out = subprocess.check_output([psql, "-X", "-A", "-t", "-F", "\t", dsn, "-c", sql], text=True).strip()
        n_str, sz = out.split("\t")
        rows.append((t, int(n_str), sz))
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
    ssh_cmd = ["ssh", "-o", "BatchMode=yes", ssh_host, f"gunzip -c | {remote_psql}"]

    # Note: omit --disable-triggers (requires superuser); pg_dump orders FK parents before children.
    # Avoid stdout/stderr PIPE deadlocks by streaming remote output directly to our stderr/stdout.
    trunc_sql = f"BEGIN;\nTRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE;\n"
    post_lines = [f"REFRESH MATERIALIZED VIEW {mv};" for mv in matviews]
    post_lines.append("COMMIT;")
    for t in [*tables, *matviews]:
        post_lines.append(f"ANALYZE {t};")
    post_sql = "\n" + "\n".join(post_lines) + "\n"

    dump_proc = subprocess.Popen(dump_cmd, stdout=subprocess.PIPE)
    ssh_proc = subprocess.Popen(ssh_cmd, stdin=subprocess.PIPE)
    assert dump_proc.stdout is not None and ssh_proc.stdin is not None

    sent_raw = 0
    try:
        with gzip.GzipFile(fileobj=ssh_proc.stdin, mode="wb", compresslevel=6) as gz:
            gz.write(trunc_sql.encode("utf-8"))
            while True:
                chunk = dump_proc.stdout.read(1024 * 1024)
                if not chunk:
                    break
                gz.write(chunk)
                sent_raw += len(chunk)
            gz.write(post_sql.encode("utf-8"))
    except BrokenPipeError:
        pass
    finally:
        # Close both pipe ends before waiting so pg_dump cannot deadlock on a full pipe if ssh exits early.
        dump_proc.stdout.close()
        ssh_proc.stdin.close()

    rc_dump = dump_proc.wait()
    rc_ssh = ssh_proc.wait()

    # Check remote psql before pg_dump so a remote failure isn't masked by local SIGPIPE (-13).
    if rc_ssh != 0:
        raise RuntimeError(f"remote psql failed (exit {rc_ssh})")
    if rc_dump != 0:
        raise RuntimeError(f"pg_dump failed (exit {rc_dump})")

    print(f"Synced {sent_raw / (1024 * 1024):.1f} MiB uncompressed SQL atomically to {remote_host}/{remote_db}.")


def _load_publish_env() -> dict[str, str]:
    env_file = Path(__file__).resolve().parent / "publish.env"
    vals: dict[str, str] = {}
    if not env_file.is_file():
        return vals
    for line in env_file.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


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
