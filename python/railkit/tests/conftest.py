import os
import subprocess
import uuid

import psycopg
import pytest

from railkit import db


@pytest.fixture
def conn():
    """A throwaway database with all migrations applied."""
    admin = os.environ.get("RAILKIT_TEST_ADMIN_DSN", "postgresql:///postgres")
    name = f"railkit_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin, autocommit=True) as a:
        a.execute(f'CREATE DATABASE "{name}"')
    c = psycopg.connect(f"postgresql:///{name}")
    try:
        db.migrate(c)
        yield c
    finally:
        c.close()
        with psycopg.connect(admin, autocommit=True) as a:
            a.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
