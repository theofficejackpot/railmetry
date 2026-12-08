import json

import httpx
import pytest

from railmetry import sections
from railmetry.cli import derived_steps
from railmetry.sources import DEFAULT
from railmetry.sources.base import SchemaDrift
from railmetry.sources.nws import NwsForecastLoader


def seed(conn):
    conn.execute("""INSERT INTO raw.narn_lines (payload) VALUES
      ('{"id":1,"owner":"UP","subdiv":"ENID","miles":10,"coords":[[-97.5,36.4],[-97.4,36.4]]}'),
      ('{"id":2,"owner":"UP","subdiv":null,"miles":5,"coords":[[-90,30],[-90,30.1]]}')""")
    conn.execute("""INSERT INTO raw.fra_crossing_inventory (payload) VALUES
      ('{"crossingid":"A","crossingclosed":"No","railroadcode":"UP","latitude":"36.4","longitude":"-97.45",
         "totaldaylightthrutrains":"8","totalnighttimethrutrains":"4"}')""")
    conn.execute("REFRESH MATERIALIZED VIEW clean.fra_crossing_inventory")
    conn.commit()


def test_sections_get_shape_traffic_and_weather_cells(conn):
    seed(conn)
    assert sections.build(conn) == 1
    row = conn.execute("SELECT subdivision, miles, trains_per_day, crossings, cells FROM mart.subdivision").fetchone()
    assert row[:4] == ("ENID", 10.0, 12.0, 1)
    assert row[4] == [[36, -98, 36.4, -97.5]]


def test_forecast_loads_and_reuses_the_forecast_url(conn):
    seed(conn)
    sections.build(conn)
    asked = []

    def handler(request):
        asked.append(request.url.path)
        if request.url.path.startswith("/points/"):
            return httpx.Response(200, json={"properties": {"forecast": "https://api.weather.gov/f"}})
        return httpx.Response(200, json={"properties": {"generatedAt": "2026-12-07T00:00:00+00:00", "periods": [
            {"startTime": "2026-12-07T18:00:00-06:00", "isDaytime": False, "temperature": 5, "temperatureUnit": "F"}]}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    loader = NwsForecastLoader(delay=0)
    loader.refresh(conn, client=client)
    loader.refresh(conn, client=client)
    assert sum(p.startswith("/points/") for p in asked) == 1
    assert conn.execute("SELECT temp_f FROM clean.nws_forecast").fetchone()[0] == 5


def test_forecast_outage_keeps_the_previous_forecast(conn):
    seed(conn)
    sections.build(conn)
    def ok_handler(request):
        if request.url.path.startswith("/points/"):
            return httpx.Response(200, json={"properties": {"forecast": "https://api.weather.gov/f"}})
        return httpx.Response(200, json={"properties": {"generatedAt": "2026-12-07T00:00:00+00:00", "periods": [
            {"startTime": "2026-12-07T18:00:00-06:00", "isDaytime": False, "temperature": 5, "temperatureUnit": "F"}]}})
    NwsForecastLoader(delay=0).refresh(conn, client=httpx.Client(transport=httpx.MockTransport(ok_handler)))
    assert conn.execute("SELECT temp_f FROM clean.nws_forecast").fetchone() == (5,)

    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    with pytest.raises(SchemaDrift):
        NwsForecastLoader(delay=0).refresh(conn, client=client)
    # Previous forecast must survive the 503 outage intact.
    assert conn.execute("SELECT temp_f FROM clean.nws_forecast").fetchone() == (5,)


def many_cells(conn, n):
    cells = [[30, -90 - i, 30.5, -89.5 - i] for i in range(n)]
    conn.execute("INSERT INTO mart.subdivision VALUES ('UP','X',1,1,1,'[]',%s)", (json.dumps(cells),))
    conn.commit()


def test_outage_gives_up_quickly(conn):
    many_cells(conn, 200)
    asked = []
    client = httpx.Client(transport=httpx.MockTransport(lambda r: asked.append(1) or httpx.Response(503)))
    with pytest.raises(SchemaDrift, match="giving up"):
        NwsForecastLoader(delay=0).refresh(conn, client=client)
    assert len(asked) <= 40          # 10 cells, 3 tries each, not 600


def test_parallel_mid_run_outage_cancels_queued_work_and_closes_clients(conn, monkeypatch):
    import threading
    import railmetry.sources.nws as nws_mod

    many_cells(conn, 200)

    def ok_response(request):
        if request.url.path.startswith("/points/"):
            return httpx.Response(200, json={"properties": {"forecast": "https://api.weather.gov/f"}})
        return httpx.Response(200, json={"properties": {"generatedAt": "2026-12-07T00:00:00+00:00", "periods": [
            {"startTime": "2026-12-07T18:00:00-06:00", "isDaytime": False, "temperature": 15, "temperatureUnit": "F"}]}})

    # Probe client does not expose httpx.MockTransport on _transport, so after cell 0 succeeds (ok == 1)
    # fetch() enters the 8-worker parallel pool branch.
    class _ProbeClient:
        def __init__(self):
            self._inner = httpx.Client(transport=httpx.MockTransport(ok_response))

        def get(self, *args, **kwargs):
            return self._inner.get(*args, **kwargs)

        def close(self):
            self._inner.close()

    lock = threading.Lock()
    worker_requests = 0
    created_clients: list[httpx.Client] = []

    def outage_handler(request):
        nonlocal worker_requests
        with lock:
            worker_requests += 1
        return httpx.Response(503)

    def make_worker_client():
        c = httpx.Client(transport=httpx.MockTransport(outage_handler))
        with lock:
            created_clients.append(c)
        return c

    monkeypatch.setattr(nws_mod, "http_client", make_worker_client)

    probe = _ProbeClient()
    try:
        with pytest.raises(SchemaDrift, match="giving up"):
            NwsForecastLoader(delay=0.01).refresh(conn, client=probe)
    finally:
        probe.close()

    # Must stop well short of all 199 remaining cells * 3 attempts (597 requests).
    assert worker_requests < 100
    # One pooled client per worker thread (<= 8), and every client closed in finally.
    assert 1 <= len(created_clients) <= 8
    assert all(c.is_closed for c in created_clients)


def test_garbled_reply_is_a_failure_not_a_skip(conn):
    seed(conn)
    sections.build(conn)
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>gateway</html>")))
    with pytest.raises(SchemaDrift):
        NwsForecastLoader(delay=0).refresh(conn, client=client)


def test_only_the_requested_sources_trigger_rebuilds():
    assert derived_steps(["nws_forecast"]) == []
    assert derived_steps(["fra_accidents"]) == ["marts", "track"]
    assert derived_steps(["fra_crossing_history"]) == ["crossing_snapshots"]
    assert derived_steps(DEFAULT) == ["marts", "linkage", "track", "crossing_snapshots"]
