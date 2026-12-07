"""Tests for deploy/migrate.py idempotent migration runner."""
import importlib.util
from pathlib import Path

import psycopg
import pytest

MIGRATE_PATH = Path(__file__).resolve().parents[3] / "deploy" / "migrate.py"
spec = importlib.util.spec_from_file_location("deploy_migrate", MIGRATE_PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def _fresh_db():
    import os
    import uuid
    name = f"railmetry_mig_{uuid.uuid4().hex[:8]}"
    admin = os.environ.get("RAILMETRY_TEST_ADMIN_DSN", "postgresql:///postgres")
    dsn = admin.rsplit("/", 1)[0] + f"/{name}"
    with psycopg.connect(admin, autocommit=True) as a:
        a.execute(f'CREATE DATABASE "{name}"')
    return name, dsn, admin


def test_migrate_idempotent_dry_run_and_checksum_drift(tmp_path):
    name, dsn, admin = _fresh_db()
    try:
        (tmp_path / "0001_init.sql").write_text("CREATE TABLE public.t1 (id int PRIMARY KEY);\n")
        (tmp_path / "0002_next.sql").write_text("ALTER TABLE public.t1 ADD COLUMN note text;\n")
        target = mod.Target(label="test-local", kind="local", local_dsn=dsn)
        migs = mod.discover_migrations(tmp_path)

        # Dry-run on fresh DB sees both pending without creating schema_migrations
        assert mod.apply_migrations(target, migs, dry_run=True) == ["0001_init.sql", "0002_next.sql"]
        assert mod.fetch_applied(target) == {}

        # First apply runs both
        assert mod.apply_migrations(target, migs) == ["0001_init.sql", "0002_next.sql"]

        # Second apply is a pure no-op
        assert mod.apply_migrations(target, migs) == []

        # Editing an applied migration triggers ChecksumMismatch
        (tmp_path / "0001_init.sql").write_text("CREATE TABLE public.t1 (id bigint PRIMARY KEY);\n")
        with pytest.raises(mod.ChecksumMismatch):
            mod.apply_migrations(target, migs)
    finally:
        with psycopg.connect(admin, autocommit=True) as a:
            a.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def test_migrate_legacy_schema_migrations_without_sha256(tmp_path):
    name, dsn, admin = _fresh_db()
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("CREATE TABLE public.schema_migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
            c.execute("INSERT INTO public.schema_migrations (name) VALUES ('0001_old.sql')")
        (tmp_path / "0001_old.sql").write_text("SELECT 1;\n")
        (tmp_path / "0002_new.sql").write_text("CREATE TABLE public.t2 (id int PRIMARY KEY);\n")
        target = mod.Target(label="test-legacy", kind="local", local_dsn=dsn)
        migs = mod.discover_migrations(tmp_path)

        # Read-only dry-run succeeds against legacy table lacking sha256 column
        assert mod.apply_migrations(target, migs, dry_run=True) == ["0002_new.sql"]
        # Apply adds sha256 column and only runs 0002_new.sql
        assert mod.apply_migrations(target, migs) == ["0002_new.sql"]
        assert mod.apply_migrations(target, migs) == []
    finally:
        with psycopg.connect(admin, autocommit=True) as a:
            a.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
