"""Shared loader machinery: change detection, atomic full-replace load, provenance logging."""
from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Iterable, Iterator

import httpx
import psycopg

log = logging.getLogger("railmetry")
UA = {"User-Agent": "railmetry/0.0.1 (open-source rail data project)"}
# Fields are checked against the union of keys across the first SCHEMA_SAMPLE rows, because
# Socrata omits null fields: a field absent from row 1 is not necessarily missing upstream.
SCHEMA_SAMPLE = 1000
# Refuse to replace existing data with a result this much smaller (guards against truncated pulls).
MIN_RATIO = 0.5


class SchemaDrift(RuntimeError):
    pass


class NotReady(ValueError):
    """An input has not been loaded yet. Callers may skip the step; any other error is a failure."""


@dataclass
class LoadResult:
    source: str
    status: str            # loaded | skipped
    rows: int = 0
    version: str | None = None


def http_client() -> httpx.Client:
    return httpx.Client(headers=UA, timeout=httpx.Timeout(120, connect=30), follow_redirects=True)


class Loader(ABC):
    name: str
    raw_table: str
    clean_view: str
    required_fields: set[str]

    @abstractmethod
    def upstream_version(self, client: httpx.Client) -> str | None:
        """Cheap 'last updated' marker for change detection; None = unknown (always load)."""

    @abstractmethod
    def fetch(self, client: httpx.Client) -> Iterator[dict]:
        """Yield upstream records as dicts."""

    # ---- template method -------------------------------------------------
    def refresh(self, conn: psycopg.Connection, force: bool = False,
                client: httpx.Client | None = None) -> LoadResult:
        own = client is None
        client = client or http_client()
        try:
            version = self.upstream_version(client)
            last = self._last_loaded(conn)
            if not conn.autocommit:
                conn.commit()
            if not force and version and last and last[0] == version:
                self._log(conn, "skipped", version, last[1], "upstream unchanged")
                return LoadResult(self.name, "skipped", last[1] or 0, version)
            prev_rows = last[1] if last else None
            rows = self._load(conn, client, prev_rows)
            # The data is live and committed once _load returns. A failing quality check must not
            # turn a successful load into a logged failure (which would also defeat change detection).
            try:
                detail = self.post_check(conn)
            except Exception as e:
                conn.rollback()
                detail = f"post-load check could not run: {type(e).__name__}: {e}"[:500]
                log.warning("%s: %s", self.name, detail)
            self._log(conn, "loaded", version, rows, detail)
            return LoadResult(self.name, "loaded", rows, version)
        except Exception as e:
            conn.rollback()
            self._log(conn, "failed", None, None, f"{type(e).__name__}: {e}"[:500])
            raise
        finally:
            if own:
                client.close()

    def fetch_raw_json_lines(self, client: httpx.Client) -> Iterator[str] | None:
        """Optional fast path yielding pre-serialized JSON object strings (avoids loads->dumps)."""
        return None

    def _load(self, conn, client, prev_rows: int | None) -> int:
        # Stage downloaded rows into a session-private TEMP table BEFORE locking raw_table, so
        # multi-minute downloads never hold an ACCESS EXCLUSIVE lock on raw.* or block pg_dump.
        n = 0
        seen: set[str] = set()
        with conn.transaction():
            conn.execute("DROP TABLE IF EXISTS pg_temp._railmetry_stage")
            conn.execute(
                "CREATE TEMP TABLE _railmetry_stage (_seq bigserial PRIMARY KEY, payload jsonb NOT NULL) ON COMMIT DROP"
            )
            raw_iter = self.fetch_raw_json_lines(client)
            with conn.cursor() as cur, cur.copy("COPY pg_temp._railmetry_stage (payload) FROM STDIN") as cp:
                if raw_iter is not None:
                    for raw_line in raw_iter:
                        if n < SCHEMA_SAMPLE:
                            seen |= json.loads(raw_line).keys()
                        if n == SCHEMA_SAMPLE - 1:
                            self._check_schema(seen)
                        cp.write_row((raw_line,))
                        n += 1
                else:
                    for rec in self.fetch(client):
                        if n < SCHEMA_SAMPLE:
                            seen |= rec.keys()
                        if n == SCHEMA_SAMPLE - 1:
                            self._check_schema(seen)
                        cp.write_row((json.dumps(rec, separators=(",", ":")),))
                        n += 1
            if n == 0:
                raise SchemaDrift(f"{self.name}: upstream returned zero rows")
            if n < SCHEMA_SAMPLE:
                self._check_schema(seen)
            if prev_rows and n < prev_rows * MIN_RATIO:
                raise SchemaDrift(f"{self.name}: got {n} rows vs {prev_rows} previously; refusing to replace")
            conn.execute(f"TRUNCATE {self.raw_table} RESTART IDENTITY")
            conn.execute(f"INSERT INTO {self.raw_table} (payload) SELECT payload FROM pg_temp._railmetry_stage ORDER BY _seq")
            conn.execute(f"REFRESH MATERIALIZED VIEW {self.clean_view}")
        conn.commit()   # make the load durable before any follow-up check or log write
        return n

    def _check_schema(self, seen: set[str]) -> None:
        missing = self.required_fields - seen
        if missing:
            raise SchemaDrift(f"{self.name}: missing expected fields {sorted(missing)}")

    def post_check(self, conn: psycopg.Connection) -> str | None:
        """Optional data-quality check run after the clean view refresh; return a warning or None."""
        return None

    # ---- provenance ------------------------------------------------------
    def _last_loaded(self, conn) -> tuple[str | None, int | None] | None:
        return conn.execute(
            "SELECT source_version, row_count FROM public.refresh_log "
            "WHERE source=%s AND status IN ('loaded') ORDER BY id DESC LIMIT 1", (self.name,)
        ).fetchone()

    def _log(self, conn, status, version, rows, detail) -> None:
        conn.execute(
            "INSERT INTO public.refresh_log (source,status,source_version,row_count,detail) "
            "VALUES (%s,%s,%s,%s,%s)", (self.name, status, version, rows, detail))
        conn.commit()
