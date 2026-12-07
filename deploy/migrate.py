#!/usr/bin/env python3
"""Idempotent schema migration runner for local Postgres and a private remote DB via SSH hop.

Topology:
    local  ──►  ssh <RAILMETRY_SSH_HOST>  ──►  <RAILMETRY_DB_HOST>:<RAILMETRY_DB_PORT>

Remote settings are read from environment variables or gitignored deploy/publish.env (see
deploy/publish.env.example). Remote authentication relies on ~/.pgpass on the SSH hop so no
database passwords are stored locally, passed on command lines, or transmitted over SSH.

Examples:
    python3 deploy/migrate.py --status
    python3 deploy/migrate.py --target local
    python3 deploy/migrate.py --target remote --dry-run
    python3 deploy/migrate.py --target all    # local first; promotes to remote only if local succeeds
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ADVISORY_LOCK_KEY = 74110022
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MIGRATIONS_DIR = REPO_ROOT / "db" / "migrations"


class MigrationError(RuntimeError):
    pass


class ChecksumMismatch(MigrationError):
    pass


@dataclass(frozen=True)
class Target:
    label: str
    kind: str  # "local" or "remote"
    local_dsn: str = ""
    ssh_host: str = ""
    db_host: str = ""
    db_port: int = 5432
    db_name: str = "railmetry"
    db_user: str = "railmetry"

    def _psql_bin(self) -> str:
        for candidate in (
            shutil.which("psql"),
            "/opt/homebrew/opt/postgresql@18/bin/psql",
            "/usr/local/opt/postgresql@18/bin/psql",
        ):
            if candidate and Path(candidate).exists():
                return candidate
        raise MigrationError("psql not found on PATH (or /opt/homebrew/opt/postgresql@18/bin/psql)")

    def run_sql(self, sql: str, *, tuples_only: bool = False) -> str:
        psql_flags = ["-v", "ON_ERROR_STOP=1", "-X", "-q"]
        if tuples_only:
            psql_flags.extend(["-A", "-t", "-F", "\t"])
        if self.kind == "local":
            cmd = [self._psql_bin(), *psql_flags, self.local_dsn]
        else:
            remote_cmd = " ".join(
                shlex.quote(x)
                for x in [
                    "psql",
                    *psql_flags,
                    "-h", self.db_host,
                    "-p", str(self.db_port),
                    "-U", self.db_user,
                    "-d", self.db_name,
                ]
            )
            cmd = ["ssh", "-o", "BatchMode=yes", self.ssh_host, remote_cmd]
        proc = subprocess.run(cmd, input=sql, text=True, capture_output=True)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise MigrationError(f"[{self.label}] psql failed (exit {proc.returncode}): {err}")
        return proc.stdout


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def discover_migrations(migrations_dir: Path) -> list[Path]:
    if not migrations_dir.is_dir():
        raise MigrationError(f"migrations directory not found: {migrations_dir}")
    return sorted(p for p in migrations_dir.glob("*.sql") if p.is_file())


def ensure_tracking_table(target: Target) -> None:
    target.run_sql(
        """
        CREATE TABLE IF NOT EXISTS public.schema_migrations (
            name       text PRIMARY KEY,
            applied_at timestamptz NOT NULL DEFAULT now()
        );
        ALTER TABLE public.schema_migrations
            ADD COLUMN IF NOT EXISTS sha256 text;
        """
    )


def fetch_applied(target: Target) -> dict[str, tuple[str, str | None]]:
    """Return {migration_name: (applied_at, sha256_or_none)}. Read-only and legacy-safe."""
    exists = target.run_sql(
        "SELECT to_regclass('public.schema_migrations') IS NOT NULL;",
        tuples_only=True,
    ).strip()
    if exists != "t":
        return {}
    has_sha = target.run_sql(
        "SELECT EXISTS ("
        "  SELECT 1 FROM information_schema.columns "
        "  WHERE table_schema='public' AND table_name='schema_migrations' AND column_name='sha256'"
        ");",
        tuples_only=True,
    ).strip() == "t"
    sha_expr = "COALESCE(sha256, '')" if has_sha else "''"
    out = target.run_sql(
        f"SELECT name, to_char(applied_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS\"Z\"'), "
        f"{sha_expr} FROM public.schema_migrations ORDER BY name;",
        tuples_only=True,
    )
    applied: dict[str, tuple[str, str | None]] = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        name = parts[0]
        ts = parts[1] if len(parts) > 1 else ""
        sha = parts[2] if len(parts) > 2 and parts[2] else None
        applied[name] = (ts, sha)
    return applied


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def check_checksums(migrations: list[Path], applied: dict[str, tuple[str, str | None]],
                    label: str) -> None:
    for path in migrations:
        entry = applied.get(path.name)
        if not entry:
            continue
        _, recorded_sha = entry
        if recorded_sha is None:
            continue  # legacy row applied before sha256 tracking
        actual_sha = file_sha256(path)
        if actual_sha != recorded_sha:
            raise ChecksumMismatch(
                f"[{label}] applied migration {path.name} was modified! "
                f"recorded={recorded_sha[:12]} actual={actual_sha[:12]} "
                "(add a new numbered migration instead of editing an applied one)"
            )


def apply_migrations(target: Target, migrations: list[Path], *, dry_run: bool = False) -> list[str]:
    if not dry_run:
        ensure_tracking_table(target)
    applied = fetch_applied(target)

    check_checksums(migrations, applied, target.label)
    pending = [p for p in migrations if p.name not in applied]

    if not pending:
        print(f"[{target.label}] up to date ({len(applied)} applied, 0 pending)")
        return []

    if dry_run:
        print(f"[{target.label}] dry-run: {len(pending)} pending migration(s):")
        for p in pending:
            print(f"  + {p.name} ({file_sha256(p)[:12]})")
        return [p.name for p in pending]

    newly_applied: list[str] = []
    for path in pending:
        sha = file_sha256(path)
        body = path.read_text(encoding="utf-8")
        # Transaction-scoped advisory lock + inside-tx existence check ensures idempotency even
        # if two operators run migrate.py at the exact same moment.
        tx_sql = (
            "BEGIN;\n"
            f"SELECT pg_advisory_xact_lock({ADVISORY_LOCK_KEY});\n"
            "DO $$\n"
            "BEGIN\n"
            f"  IF EXISTS (SELECT 1 FROM public.schema_migrations WHERE name = {_sql_literal(path.name)}) THEN\n"
            "    RAISE EXCEPTION 'RAILMETRY_MIGRATION_ALREADY_APPLIED';\n"
            "  END IF;\n"
            "END $$;\n"
            f"{body}\n"
            "INSERT INTO public.schema_migrations (name, sha256) "
            f"VALUES ({_sql_literal(path.name)}, {_sql_literal(sha)});\n"
            "COMMIT;\n"
        )
        try:
            target.run_sql(tx_sql)
            print(f"[{target.label}] applied {path.name} ({sha[:12]})")
            newly_applied.append(path.name)
        except MigrationError as exc:
            if "RAILMETRY_MIGRATION_ALREADY_APPLIED" in str(exc):
                print(f"[{target.label}] skipped {path.name} (applied concurrently)")
                continue
            raise
    return newly_applied


def print_status(migrations: list[Path], targets: list[Target]) -> None:
    states: dict[str, dict[str, tuple[str, str | None]]] = {}
    for t in targets:
        try:
            states[t.label] = fetch_applied(t)
        except MigrationError as exc:
            print(f"[{t.label}] ERROR reading status: {exc}", file=sys.stderr)
            states[t.label] = {}

    headers = ["Migration", *[t.label for t in targets]]
    widths = [max([len(headers[0]), *(len(p.name) for p in migrations)])]
    for t in targets:
        widths.append(max(len(t.label), 20))

    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    print(fmt.format(*("-" * w for w in widths)))
    for p in migrations:
        sha = file_sha256(p)
        cols = [p.name]
        for t in targets:
            entry = states[t.label].get(p.name)
            if not entry:
                cols.append("PENDING")
            else:
                ts, rec_sha = entry
                if rec_sha and rec_sha != sha:
                    cols.append("DRIFT!")
                else:
                    cols.append(ts)
        print(fmt.format(*cols))


def _load_publish_env() -> dict[str, str]:
    """Read key=value defaults from gitignored deploy/publish.env without overriding os.environ."""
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


def build_parser() -> argparse.ArgumentParser:
    cfg = _load_publish_env()
    env = lambda k, d="": os.environ.get(k) or cfg.get(k) or d
    p = argparse.ArgumentParser(
        description="Idempotent SQL migration runner (local -> SSH hop -> remote Postgres)."
    )
    p.add_argument(
        "--target",
        choices=("local", "remote", "all"),
        default=None,
        help="Where to apply migrations: local (default for apply), remote, or all (default for --status).",
    )
    p.add_argument("--dry-run", action="store_true", help="Show pending migrations without applying them.")
    p.add_argument("--status", action="store_true", help="Show migration status across local and remote DB.")
    p.add_argument("--migrations-dir", type=Path, default=DEFAULT_MIGRATIONS_DIR)
    p.add_argument("--local-dsn", default=env("RAILMETRY_DSN", "postgresql:///railmetry_dev"))
    p.add_argument("--ssh-host", default=env("RAILMETRY_SSH_HOST") or env("DEPLOY_HOST"))
    p.add_argument("--remote-host", default=env("RAILMETRY_DB_HOST"))
    p.add_argument("--remote-port", type=int, default=int(env("RAILMETRY_DB_PORT", "5432")))
    p.add_argument("--remote-db", default=env("RAILMETRY_DB_NAME", "railmetry"))
    p.add_argument("--remote-user", default=env("RAILMETRY_DB_USER", "railmetry"))
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    migrations = discover_migrations(args.migrations_dir)

    local = Target(label="local", kind="local", local_dsn=args.local_dsn)
    has_remote = bool(args.ssh_host and args.remote_host)
    remote = Target(
        label=f"{args.ssh_host}->{args.remote_host}/{args.remote_db}",
        kind="remote",
        ssh_host=args.ssh_host,
        db_host=args.remote_host,
        db_port=args.remote_port,
        db_name=args.remote_db,
        db_user=args.remote_user,
    )

    if args.status:
        mode = args.target or ("all" if has_remote else "local")
        if mode in ("remote", "all") and not has_remote:
            raise MigrationError("set RAILMETRY_SSH_HOST and RAILMETRY_DB_HOST (or deploy/publish.env) for remote target")
        targets = [local] if mode == "local" else ([remote] if mode == "remote" else [local, remote])
        print_status(migrations, targets)
        return 0

    mode = args.target or "local"
    if mode in ("remote", "all") and not has_remote:
        raise MigrationError("set RAILMETRY_SSH_HOST and RAILMETRY_DB_HOST (or deploy/publish.env) for remote target")
    targets = [local] if mode == "local" else ([remote] if mode == "remote" else [local, remote])
    for t in targets:
        apply_migrations(t, migrations, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except MigrationError as e:
        print(f"migrate: {e}", file=sys.stderr)
        raise SystemExit(1)
