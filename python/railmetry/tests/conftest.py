import os
import uuid

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

from railmetry import db


def _db_dsn(admin_dsn: str, dbname: str) -> str:
    """Derive a database DSN preserving host/port/user/password from `admin_dsn`."""
    params = conninfo_to_dict(admin_dsn)
    params["dbname"] = dbname
    return make_conninfo(**params)


@pytest.fixture(scope="session")
def _session_db():
    """Create and migrate a single throwaway Postgres DB once per pytest session (~5-6x faster)."""
    admin = os.environ.get("RAILMETRY_TEST_ADMIN_DSN", "postgresql:///postgres")
    name = f"railmetry_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin, autocommit=True) as a:
        a.execute(f'CREATE DATABASE "{name}"')
    dsn = _db_dsn(admin, name)
    try:
        with psycopg.connect(dsn) as c:
            db.migrate(c)
        yield dsn
    finally:
        with psycopg.connect(admin, autocommit=True) as a:
            a.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def _reset_db(c: psycopg.Connection) -> None:
    """Fast per-test state reset: truncate all mutable tables and clear materialized views."""
    c.rollback()
    tables = [
        f"{s}.{t}"
        for s, t in c.execute(
            """
            SELECT schemaname, tablename FROM pg_tables
            WHERE schemaname IN ('raw', 'mart')
               OR (schemaname = 'public' AND tablename = 'refresh_log')
            ORDER BY schemaname, tablename
            """
        ).fetchall()
    ]
    if tables:
        c.execute("TRUNCATE " + ", ".join(tables) + " RESTART IDENTITY CASCADE")
    # Refresh only materialized views that currently hold rows (fast check via pg_stat_user_tables/matviews).
    mvs = [
        f"{s}.{m}"
        for s, m in c.execute(
            """
            SELECT schemaname, matviewname FROM pg_matviews
            WHERE schemaname IN ('clean', 'mart')
              AND ispopulated
            ORDER BY CASE schemaname WHEN 'clean' THEN 0 ELSE 1 END, matviewname
            """
        ).fetchall()
    ]
    for mv in mvs:
        if c.execute(f"SELECT EXISTS (SELECT 1 FROM {mv})").fetchone()[0]:
            c.execute(f"REFRESH MATERIALIZED VIEW {mv}")
    c.commit()


@pytest.fixture
def conn(_session_db):
    """A clean migrated database connection (reuses session DB via fast truncate reset)."""
    c = psycopg.connect(_session_db)
    try:
        _reset_db(c)
        yield c
    finally:
        if not c.closed:
            try:
                _reset_db(c)
            except Exception:
                pass
            c.close()
