"""Shared local/remote Postgres helpers for deploy/migrate.py and deploy/sync_db.py."""
from __future__ import annotations

import shutil
from pathlib import Path


def pg_bin(name: str) -> str:
    """Locate a PostgreSQL client binary (psql, pg_dump, etc.) on PATH or Homebrew."""
    for candidate in (
        shutil.which(name),
        f"/opt/homebrew/opt/postgresql@18/bin/{name}",
        f"/usr/local/opt/postgresql@18/bin/{name}",
    ):
        if candidate and Path(candidate).exists():
            return candidate
    raise RuntimeError(f"{name} not found on PATH (or /opt/homebrew/opt/postgresql@18/bin/{name})")


def load_publish_env(base_dir: Path | None = None) -> dict[str, str]:
    """Read key=value defaults from gitignored deploy/publish.env without overriding os.environ."""
    env_file = (base_dir or Path(__file__).resolve().parent) / "publish.env"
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
