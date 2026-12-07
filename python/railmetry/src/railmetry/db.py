"""Postgres connection + plain-SQL migration runner."""
from __future__ import annotations

import os
from pathlib import Path

import psycopg

DEFAULT_DSN = "postgresql:///railmetry_dev"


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
    """Apply unapplied *.sql files in name order. Returns the names applied."""
    directory = directory or migrations_dir()
    applied: list[str] = []
    with conn.transaction():
        conn.execute(
            "CREATE TABLE IF NOT EXISTS public.schema_migrations "
            "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
    done = {r[0] for r in conn.execute("SELECT name FROM public.schema_migrations")}
    conn.commit()
    for f in sorted(directory.glob("*.sql")):
        if f.name in done:
            continue
        with conn.transaction():
            conn.execute(f.read_text())
            conn.execute("INSERT INTO public.schema_migrations (name) VALUES (%s)", (f.name,))
        conn.commit()   # each migration is durable on its own; a later failure cannot undo it
        applied.append(f.name)
    return applied


def refresh_marts(conn: psycopg.Connection) -> list[str]:
    """Rebuild every materialized view in schema mart (they derive from clean.*).

    Views are refreshed in name order; if one mart view ever depends on another, name them so
    the dependency sorts first (or refresh explicitly here).
    """
    names = [r[0] for r in conn.execute(
        "SELECT matviewname FROM pg_matviews WHERE schemaname='mart' ORDER BY matviewname")]
    for n in names:
        conn.execute(f"REFRESH MATERIALIZED VIEW mart.{n}")
    conn.commit()
    return names
