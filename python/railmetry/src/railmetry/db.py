"""Postgres connection + plain-SQL migration runner."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

import psycopg

DEFAULT_DSN = "postgresql:///railmetry_dev"
MIGRATE_LOCK_KEY = 74110022

# Materialized views in schema mart -> upstream sources that feed them.
MART_VIEW_DEPS: dict[str, set[str]] = {
    "crossing_counts": {"fra_crossing_inventory", "fra_crossing_incidents"},
    "fra_fatal_crossing_incidents": {"fra_crossing_inventory", "fra_crossing_incidents"},
}


def dsn() -> str:
    return os.environ.get("RAILMETRY_DSN", DEFAULT_DSN)


def connect(**kw) -> psycopg.Connection:
    return psycopg.connect(dsn(), **kw)


def migrations_dir() -> Path:
    env = os.environ.get("RAILMETRY_MIGRATIONS")
    if env:
        return Path(env)
    # repo layout: <repo>/python/railmetry/src/railmetry/db.py -> <repo>/db/migrations
    return Path(__file__).resolve().parents[4] / "db" / "migrations"


def migrate(conn: psycopg.Connection, directory: Path | None = None) -> list[str]:
    """Apply unapplied *.sql files in name order with advisory locking and sha256 verification."""
    directory = directory or migrations_dir()
    applied: list[str] = []
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATE_LOCK_KEY,))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS public.schema_migrations "
            "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now(), sha256 text)"
        )
        conn.execute("ALTER TABLE public.schema_migrations ADD COLUMN IF NOT EXISTS sha256 text")
        done = dict(conn.execute("SELECT name, sha256 FROM public.schema_migrations").fetchall())
    files = sorted(directory.glob("*.sql"))
    for f in files:
        raw_bytes = f.read_bytes()
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if f.name in done:
            recorded = done[f.name]
            if recorded and recorded != digest:
                raise RuntimeError(
                    f"migration drift detected for {f.name}: DB sha256={recorded[:12]} != disk {digest[:12]}"
                )
            continue
        sql = raw_bytes.decode("utf-8")
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATE_LOCK_KEY,))
            exists = conn.execute(
                "SELECT 1 FROM public.schema_migrations WHERE name = %s", (f.name,)
            ).fetchone()
            if exists:
                continue
            conn.execute(sql)
            conn.execute(
                "INSERT INTO public.schema_migrations (name, sha256) VALUES (%s, %s)",
                (f.name, digest),
            )
        applied.append(f.name)
    return applied


def refresh_marts(conn: psycopg.Connection, sources: set[str] | None = None) -> list[str]:
    """Rebuild materialized views in schema mart (optionally only those fed by `sources`).

    Views are refreshed in name order; if one mart view ever depends on another, name them so
    the dependency sorts first (or refresh explicitly here).
    """
    names = [r[0] for r in conn.execute(
        "SELECT matviewname FROM pg_matviews WHERE schemaname='mart' ORDER BY matviewname")]
    if sources is not None:
        names = [
            n for n in names
            if n not in MART_VIEW_DEPS or (MART_VIEW_DEPS[n] & sources)
        ]
    for n in names:
        conn.execute(f"REFRESH MATERIALIZED VIEW mart.{n}")
    conn.commit()
    return names
