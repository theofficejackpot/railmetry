"""STB EP 724 weekly filings: the spreadsheet each Class I railroad submitted for each week.

The consolidated portal dataset (see stb.py) holds current values. These files hold what was filed
for a week, which is what a backtest should be allowed to see. STB has no API for them, so the file
list is read from the links on its Rail Service Data page and each file is downloaded once.

Only system average train speed and terminal dwell are parsed. The whole first sheet is kept in
raw, so more fields can be parsed later without downloading again.

Limits: loading starts with the current form (late March 2017); earlier files are mostly PDFs. Whether STB ever replaces a
published file with a corrected one is unknown, so "as filed" means the file as first fetched.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import io
import json
import re
import time
from typing import Iterable
from urllib.parse import quote, unquote, urljoin

import httpx
import openpyxl
import xlrd

from railmetry.sources.base import Loader, LoadResult, SchemaDrift, http_client, log

PAGE = "https://www.stb.gov/reports-data/rail-service-data/"
RAILROADS = ("BNSF", "CN", "CSX", "NS", "UP")     # continuous reporters shown on the site
FIRST_DATE = dt.date(2017, 3, 29)      # earlier files use a form with no system speed
MAX_FAILURE_RATIO = 0.10                          # above this, assume the layout or links changed
DELAY_SECONDS = 0.25                              # be gentle with stb.gov
COMMIT_EVERY = 100
ATTEMPTS = 3
STALE_DAYS = 21                                   # filings are weekly; older means loading has stalled


def list_filings(page_html: str) -> list[tuple[str, str, dt.date]]:
    """(url, railroad, filing_date) for every spreadsheet filing linked on the page."""
    out: dict[str, tuple[str, dt.date]] = {}
    for href in re.findall(r'href="([^"]+)"', page_html):
        url = urljoin(PAGE, html.unescape(href))
        path = unquote(url)
        if "/rsir/" not in path:
            continue
        parts = path.split("/rsir/", 1)[1].strip("/").split("/")
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})[^/]*\.(xlsx|xls)$", parts[-1], re.I)
        if parts[0] not in RAILROADS or not m:
            continue
        date = dt.date(int(m[1]), int(m[2]), int(m[3]))
        if date >= FIRST_DATE:
            norm_url = quote(unquote(url), safe=":/")
            out[norm_url] = (parts[0], date)
    return sorted(((url, rr, d) for url, (rr, d) in out.items()), key=lambda t: (t[2], t[1], t[0]))


def _cell(v):
    if isinstance(v, dt.datetime):
        return v.date().isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    return v.strip() if isinstance(v, str) else v


def read_first_sheet(data: bytes) -> list[list]:
    """Non-empty cells of the first sheet, row by row. Handles .xlsx and legacy .xls."""
    rows: Iterable | None = None
    try:
        from python_calamine import CalamineWorkbook  # optional fast Rust spreadsheet parser
        wb = CalamineWorkbook.from_filelike(io.BytesIO(data))
        rows = wb.get_sheet_by_index(0).to_python()
    except Exception:
        rows = None
    if rows is None:
        if data[:2] == b"PK":
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            rows = wb[wb.sheetnames[0]].iter_rows(values_only=True)
        else:
            book = xlrd.open_workbook(file_contents=data)
            sh = book.sheet_by_index(0)
            rows = ([xlrd.xldate_as_datetime(c.value, book.datemode) if c.ctype == xlrd.XL_CELL_DATE else c.value
                     for c in sh.row(i)] for i in range(sh.nrows))
    cleaned = ([_cell(c) for c in row if c not in (None, "")] for row in rows)
    return [r for r in cleaned if r]


def _to_date(v) -> dt.date | None:
    if isinstance(v, (int, float)) and 40000 < v < 60000:          # Excel serial day
        return dt.date(1899, 12, 30) + dt.timedelta(days=int(v))
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def _labelled_date(rows: list[list], label: str) -> dt.date | None:
    for row in rows[:15]:
        for i, c in enumerate(row[:-1]):
            if isinstance(c, str) and re.search(label, c, re.I):
                return _to_date(row[i + 1])
    return None


def _system_value(rows: list[list], section: int) -> float | None:
    """Value on the 'System ...' row inside numbered section N (and not a neighbouring section)."""
    inside = False
    for row in rows:
        head = str(row[0])
        m = re.match(r"\s*(\d{1,2})\s*[.)]\s+\D", head)
        if m:
            inside = int(m[1]) == section
            continue
        if inside and re.match(r"\s*(system|entire)", head, re.I) and len(row) > 1:
            try:
                return float(str(row[1]).replace(",", ""))
            except ValueError:
                return None
    return None


def parse_filing(rows: list[list], filing_date: dt.date) -> dict:
    """Week dates, system speed (section 1) and system dwell (section 2). Raises if implausible."""
    ended = _labelled_date(rows, r"week\s+ended")
    began = _labelled_date(rows, r"week\s+began")
    if ended is None and began is None:
        raise ValueError("no reporting-week dates")
    # A filing covers a week that ended shortly before it was filed. Forms are filled in by hand, so
    # a typo in either date is repaired from the other, and anything else is rejected.
    def plausible(d):
        return d is not None and 0 <= (filing_date - d).days <= 21
    if not plausible(ended):
        ended = began + dt.timedelta(days=6) if began else None
    if not plausible(ended):
        raise ValueError(f"week ending {ended} does not fit filing date {filing_date}")
    if began is None or not 5 <= (ended - began).days <= 7:
        began = ended - dt.timedelta(days=6)
    speed, dwell = _system_value(rows, 1), _system_value(rows, 2)
    if speed is None or not 5 <= speed <= 60:
        raise ValueError(f"system speed missing or implausible: {speed}")
    if dwell is None or not 5 <= dwell <= 100:
        raise ValueError(f"system dwell missing or implausible: {dwell}")
    return {"week_began": began.isoformat(), "week_ended": ended.isoformat(), "speed": speed, "dwell": dwell}


def build_payload(data: bytes, filing_date: dt.date) -> dict:
    rows: list = []
    try:
        rows = read_first_sheet(data)
        return {"rows": rows, "parsed": parse_filing(rows, filing_date), "error": None}
    except Exception as e:       # one bad file must not stop the load; the ratio check catches drift
        return {"rows": rows, "parsed": None, "error": f"{type(e).__name__}: {e}"[:300]}


class StbFilingsLoader(Loader):
    """Incremental, unlike the other loaders: only filings not yet in raw are downloaded."""

    name = "stb_filings"
    raw_table = "raw.stb_filings"
    clean_view = "clean.stb_filings"
    required_fields: set[str] = set()

    def __init__(self, delay: float = DELAY_SECONDS, today: dt.date | None = None):
        self.delay = delay
        self.today = today

    def upstream_version(self, client):      # pragma: no cover - refresh() is overridden
        return None

    def fetch(self, client):                 # pragma: no cover - refresh() is overridden
        return iter(())

    def refresh(self, conn, force: bool = False, client=None) -> LoadResult:
        """`force` re-parses stored sheets with the current parser; it does not download again."""
        own = client is None
        client = client or http_client()
        try:
            # --force intentionally re-parses stored sheets & refreshes clean.stb_filings
            # even if stb.gov is temporarily unreachable.
            if force:
                self._reparse(conn)
                self._refresh_view(conn)
            page = client.get(PAGE)
            page.raise_for_status()
            listed = list_filings(page.text)
            if not listed:
                raise SchemaDrift("stb_filings: no filing links found on the STB page")
            have = {u for (u,) in conn.execute("SELECT url FROM raw.stb_filings")}
            new = [f for f in listed if f[0] not in have]
            fetched, failed = self._download(conn, client, new)
            self._refresh_view(conn)
            # A normal week is only about five files, so the floor is small.
            if failed >= 3 and failed > MAX_FAILURE_RATIO * len(new):
                raise SchemaDrift(f"stb_filings: {failed} of {len(new)} new filings could not be read")
            (newest,) = conn.execute("SELECT max(filing_date) FROM clean.stb_filings").fetchone()
            today = self.today or dt.date.today()
            if newest is None or (today - newest).days > STALE_DAYS:
                raise SchemaDrift(f"stb_filings: newest readable filing is {newest}; "
                                  "check the STB page for a changed layout or links")
            (total,) = conn.execute("SELECT count(*) FROM raw.stb_filings").fetchone()
            (bad,) = conn.execute("SELECT count(*) FROM raw.stb_filings WHERE payload->'parsed' = 'null'").fetchone()
            detail = f"WARNING: {bad} stored filings could not be parsed" if bad else None
            status = "loaded" if fetched or force else "skipped"
            version = max(d for _, _, d in listed).isoformat()
            self._log(conn, status, version, total, detail)
            if detail:
                log.warning("stb_filings: %s", detail)
            return LoadResult(self.name, status, total, version)
        except Exception as e:
            conn.rollback()
            self._log(conn, "failed", None, None, f"{type(e).__name__}: {e}"[:500])
            raise
        finally:
            if own:
                client.close()

    def _get(self, client, url):
        for attempt in range(1, ATTEMPTS + 1):
            try:
                return client.get(url)
            except httpx.HTTPError as e:
                log.warning("stb_filings: %s for %s (attempt %d)", type(e).__name__, url, attempt)
                time.sleep(self.delay * 4 * attempt)
        return None

    def _download(self, conn, client, new) -> tuple[int, int]:
        """Store each readable file. Anything not stored is tried again on the next run."""
        fetched = failed = 0
        for i, (url, rr, date) in enumerate(new, 1):
            r = self._get(client, url)
            if r is None or r.status_code != 200:
                # STB's page carries a few permanently dead links, so a 404 is not a failure here;
                # the staleness check covers the case where current files all go missing.
                if r is None or r.status_code != 404:
                    failed += 1
                log.warning("stb_filings: HTTP %s for %s", getattr(r, "status_code", "error"), url)
            else:
                payload = build_payload(r.content, date)
                if payload["parsed"] is None:
                    failed += 1
                    log.warning("stb_filings: %s %s: %s", rr, date, payload["error"])
                if payload["rows"]:       # an unreadable body (error page, partial file) is not kept
                    cur = conn.execute(
                        "INSERT INTO raw.stb_filings (url,railroad,filing_date,sha256,payload) "
                        "VALUES (%s,%s,%s,%s,%s) ON CONFLICT (url) DO NOTHING",
                        (url, rr, date, hashlib.sha256(r.content).hexdigest(), json.dumps(payload, default=str)))
                    fetched += cur.rowcount
            if i % COMMIT_EVERY == 0:
                conn.commit()
                log.info("stb_filings: %d/%d", i, len(new))
            time.sleep(self.delay)
        conn.commit()
        return fetched, failed

    def _refresh_view(self, conn) -> None:
        conn.execute("REFRESH MATERIALIZED VIEW clean.stb_filings")
        conn.commit()

    def _reparse(self, conn) -> None:
        rows = conn.execute("SELECT url, filing_date, payload->'rows' FROM raw.stb_filings").fetchall()
        if not rows:
            return
        urls: list[str] = []
        parsed_vals: list[str] = []
        error_vals: list[str] = []
        for url, date, cells in rows:
            try:
                parsed = parse_filing(cells, date)
                err = None
            except Exception as e:
                parsed = None
                err = f"{type(e).__name__}: {e}"[:300]
            urls.append(url)
            parsed_vals.append(json.dumps(parsed))
            error_vals.append(json.dumps(err))
        # Single batched UPDATE touching only parsed/error (avoids rewriting stored sheet rows).
        conn.execute(
            """
            UPDATE raw.stb_filings AS f
            SET payload = jsonb_set(
                jsonb_set(f.payload, '{parsed}', u.parsed_j, true),
                '{error}', u.error_j, true
            )
            FROM unnest(%s::text[], %s::jsonb[], %s::jsonb[]) AS u(url, parsed_j, error_j)
            WHERE f.url = u.url
            """,
            (urls, parsed_vals, error_vals),
        )
        conn.commit()
