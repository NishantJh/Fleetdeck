import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_app import _wait_for_jobs

import fleetdeck.availability as availability_mod
from fleetdeck.app import create_app
from fleetdeck.availability import (
    AvailabilityMonitor,
    MemoryProbeHistory,
    ProbeResult,
    is_up_status,
    probe_targets,
    probe_url,
)
from fleetdeck.config import AppConfig, AvailabilityConfig, ServicesConfig
from fleetdeck.models import ServiceEntry, ServiceLink, ServicesView
from fleetdeck.store import Store


def make_entry(sid="ssh:pi|stack|plex", url="http://plex.lan/", **changes):
    base = dict(
        id=sid,
        target_id="ssh:pi",
        machine="pi",
        name="plex",
        links=[ServiceLink(url=url, kind="explicit")] if url else [],
    )
    return ServiceEntry(**{**base, **changes})


def make_view(*entries):
    return ServicesView(generated_at=datetime.now(UTC), services=list(entries))


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now


def test_availability_config_defaults_and_durations():
    cfg = AvailabilityConfig()
    assert cfg.enabled is False and cfg.interval == 300 and cfg.timeout == 5.0 and cfg.keep_days == 30
    assert ServicesConfig().availability.enabled is False
    assert AvailabilityConfig(enabled=True, interval="10m").interval == 600
    assert AvailabilityConfig(interval="1h").interval == 3600
    assert AvailabilityConfig(interval=60).interval == 60
    for bad in (0, 59, -5, "30s", "soon", "1.5h", True):
        with pytest.raises(ValidationError):
            AvailabilityConfig(interval=bad)
    for bad in (86401, "2d"):
        with pytest.raises(ValidationError):
            AvailabilityConfig(interval=bad)
    with pytest.raises(ValidationError):
        AvailabilityConfig(timeout=0.5)
    with pytest.raises(ValidationError):
        AvailabilityConfig(timeout=31)
    with pytest.raises(ValidationError):
        AvailabilityConfig(keep_days=6)
    with pytest.raises(ValidationError):
        AvailabilityConfig(keep_days=366)


def test_app_config_parses_services_availability():
    cfg = AppConfig(demo=True, services={"availability": {"enabled": True, "interval": "10m", "timeout": 3}})
    assert cfg.services.availability.enabled is True
    assert cfg.services.availability.interval == 600 and cfg.services.availability.timeout == 3.0


@pytest.mark.parametrize("status", [200, 204, 301, 302, 304, 307, 308, 401, 403])
def test_is_up_status_accepts_success_redirects_and_login_walls(status):
    assert is_up_status(status) is True


@pytest.mark.parametrize("status", [400, 404, 405, 418, 429, 500, 502, 503])
def test_is_up_status_rejects_other_responses(status):
    assert is_up_status(status) is False


async def test_probe_url_classifies_responses_without_following_redirects():
    seen = []

    def handler(request):
        seen.append((request.method, str(request.url), request.headers.get("user-agent", "")))
        if request.url.host == "app.lan":
            return httpx.Response(302, headers={"Location": "http://elsewhere.lan/"})
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await probe_url("http://app.lan/", 2.0, client=client)
    assert result.ok is True and result.status_code == 302 and result.error is None
    assert result.latency_ms is not None and result.latency_ms >= 0
    assert len(seen) == 1  # the redirect target was not contacted
    assert seen[0][0] == "GET" and seen[0][1] == "http://app.lan/" and "Fleetdeck" in seen[0][2]


@pytest.mark.parametrize(
    ("status", "ok", "error"),
    [(200, True, None), (401, True, None), (403, True, None), (404, False, "HTTP 404"), (500, False, "HTTP 500")],
)
async def test_probe_url_status_classification(status, ok, error):
    transport = httpx.MockTransport(lambda request: httpx.Response(status))
    async with httpx.AsyncClient(transport=transport) as client:
        result = await probe_url("http://app.lan/", 2.0, client=client)
    assert result.ok is ok and result.status_code == status and result.error == error


async def test_probe_url_timeout_connection_error_and_bad_url():
    def timeout(request):
        raise httpx.ReadTimeout("timed out", request=request)

    def refused(request):
        raise httpx.ConnectError("connection refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
        result = await probe_url("http://app.lan/", 0.1, client=client)
    assert result.ok is False and result.status_code is None and result.error == "timed out"

    async with httpx.AsyncClient(transport=httpx.MockTransport(refused)) as client:
        result = await probe_url("http://app.lan/", 1.0, client=client)
    assert result.ok is False and result.error == "connection refused"

    assert (await probe_url("ftp://app.lan/")).ok is False


async def test_probe_accepts_self_signed_certificates(monkeypatch):
    seen = []
    real = httpx.AsyncClient

    def client(*args, **kwargs):
        seen.append(kwargs.get("verify"))
        return real(*args, transport=httpx.MockTransport(lambda request: httpx.Response(200)), **kwargs)

    monkeypatch.setattr(availability_mod.httpx, "AsyncClient", client)
    assert (await probe_url("https://app.lan/")).ok
    cfg = AvailabilityConfig(enabled=True)
    await AvailabilityMonitor(lambda: cfg, lambda: make_view(make_entry())).run_once()
    assert seen == [False, False]


@pytest.mark.parametrize("persistent", [False, True])
async def test_never_reached_link_is_unreachable_not_zero(tmp_path, persistent):
    cfg = AvailabilityConfig(enabled=True)
    entry = make_entry()
    results = [ProbeResult(ok=False, error="Name or service not known")]

    async def probe(url, timeout):
        return results[-1]

    store = Store(tmp_path / "state.db") if persistent else None
    monitor = AvailabilityMonitor(lambda: cfg, lambda: make_view(entry), store, probe=probe)
    await monitor.run_once()
    summary = monitor.summary_for(entry)
    assert summary.state == "unreachable" and summary.uptime_24h is None and summary.uptime_7d is None
    detail = monitor.detail_for(entry)
    assert detail.last_error == "Name or service not known" and not any(b.total for b in detail.buckets)

    # The first answer drops the failures from before it; a later failure is real downtime.
    results.append(ProbeResult(ok=True, status_code=200))
    await monitor.run_once()
    assert monitor.summary_for(entry).uptime_7d == 100.0
    results.append(ProbeResult(ok=False, error="timed out"))
    await monitor.run_once()
    summary = monitor.summary_for(entry)
    assert summary.state == "down" and summary.uptime_24h == 50.0


def test_probe_targets_only_visible_ui_cards_with_http_links():
    view = make_view(
        make_entry("a", "http://a.lan/"),
        make_entry("b", "http://b.lan/", hidden=True),
        make_entry("c", "http://c.lan/", ui=False),
        make_entry("d", ""),
        make_entry("e", "ftp://e.lan/"),
        make_entry("static|router", "http://192.168.1.1/", link_only=True, manual=True),
    )
    assert [(target.service_id, target.url) for target in probe_targets(view)] == [
        ("a", "http://a.lan/"),
        ("static|router", "http://192.168.1.1/"),
    ]


@pytest.fixture(params=["store", "memory"])
def history(request, tmp_path):
    if request.param == "store":
        store = Store(tmp_path / "state.db")
        yield store
        store.close()
    else:
        yield MemoryProbeHistory()


def test_history_records_totals_rollups_and_prunes(history):
    base = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    url_a, url_b = "http://a.lan/", "http://b.lan/"
    history.record_service_probe("svc", url_a, base - timedelta(hours=3, minutes=50), True, 200, None, 12)
    history.record_service_probe("svc", url_a, base - timedelta(hours=3, minutes=20), False, 503, "HTTP 503")
    history.record_service_probe("svc", url_a, base - timedelta(minutes=10), True, 403)
    history.record_service_probe("svc", url_b, base, True, 200)

    latest = history.latest_service_probe("svc", url_a)
    assert latest is not None and latest.ok and latest.status_code == 403 and latest.latency_ms is None
    assert history.latest_service_probe("svc", url_b).ok is True
    assert history.service_probe_totals("svc", url_a, base - timedelta(hours=24)) == (2, 3)
    assert history.service_probe_totals("svc", url_a, base - timedelta(hours=24), rollups=True) == (2, 3)
    rollups = history.service_probe_rollups("svc", url_a, base - timedelta(hours=24))
    assert [(hour, up, total) for hour, up, total in rollups] == [
        (base - timedelta(hours=4), 1, 2),
        (base - timedelta(hours=1), 1, 1),
    ]
    assert history.first_service_probe("svc", url_a) == base - timedelta(hours=4)

    # Raw samples older than the cutoff go first; their hourly rollup stays until its own cutoff.
    history.prune_service_probes(base - timedelta(hours=1), base - timedelta(hours=4))
    assert history.latest_service_probe("svc", url_a).checked_at == base - timedelta(minutes=10)
    assert history.service_probe_totals("svc", url_a, base - timedelta(hours=24)) == (1, 1)
    assert history.service_probe_totals("svc", url_a, base - timedelta(hours=24), rollups=True) == (2, 3)
    assert history.first_service_probe("svc", url_a) == base - timedelta(hours=4)

    history.prune_service_probes(base - timedelta(hours=1), base - timedelta(hours=2))
    assert history.service_probe_totals("svc", url_a, base - timedelta(hours=24), rollups=True) == (1, 1)
    assert history.service_probe_rollups("svc", url_a, base - timedelta(hours=24))[0][0] == base - timedelta(hours=1)
    # The other URL keeps its own history.
    assert history.service_probe_totals("svc", url_b, base - timedelta(hours=24), rollups=True) == (1, 1)


def test_store_probe_history_survives_reopen(tmp_path):
    path = tmp_path / "state.db"
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    store = Store(path)
    store.record_service_probe("svc", "http://a.lan/", now, True, 200, None, 9)
    store.close()
    reopened = Store(path)
    try:
        sample = reopened.latest_service_probe("svc", "http://a.lan/")
        assert sample is not None and sample.ok and sample.latency_ms == 9 and sample.checked_at == now
        assert reopened.service_probe_totals("svc", "http://a.lan/", now - timedelta(hours=1)) == (1, 1)
    finally:
        reopened.close()


async def test_monitor_run_once_records_only_probeable_cards():
    now = datetime(2026, 12, 20, 12, 34, 56, tzinfo=UTC)
    good = make_entry("ssh:pi|stack|plex", "http://plex.lan/")
    bad = make_entry("ssh:pi|stack|sonarr", "http://sonarr.lan/")
    hidden = make_entry("ssh:pi|stack|secret", "http://secret.lan/", hidden=True)
    support = make_entry("ssh:pi|stack|db", "http://db.lan/", ui=False)
    calls = []

    async def fake_probe(url, timeout):
        calls.append((url, timeout))
        if url == bad.links[0].url:
            return ProbeResult(ok=False, status_code=502, error="HTTP 502")
        return ProbeResult(ok=True, status_code=200, latency_ms=5)

    monitor = AvailabilityMonitor(
        lambda: AvailabilityConfig(enabled=True, timeout=3.0),
        lambda: make_view(good, bad, hidden, support),
        probe=fake_probe,
        now=Clock(now),
    )
    assert await monitor.run_once() == 2
    assert sorted(calls) == [("http://plex.lan/", 3.0), ("http://sonarr.lan/", 3.0)]
    assert monitor.last_run == now

    summary = monitor.summary_for(good)
    assert summary is not None
    assert summary.url == "http://plex.lan/" and summary.state == "up"
    assert summary.uptime_24h == 100.0 and summary.uptime_7d == 100.0
    assert summary.samples_24h == 1 and summary.samples_7d == 1 and summary.last_checked_at == now
    down = monitor.summary_for(bad)
    assert down is not None and down.state == "down" and down.uptime_24h == 0.0 and down.uptime_7d == 0.0
    assert monitor.summary_for(hidden) is None and monitor.summary_for(support) is None

    detail = monitor.detail_for(bad)
    hour = now.replace(minute=0, second=0, microsecond=0)
    assert detail.enabled is True and detail.state == "down"
    assert detail.last_status_code == 502 and detail.last_error == "HTTP 502"
    assert detail.since == hour
    assert len(detail.buckets) == 24 and detail.buckets[-1].start == hour
    assert detail.buckets[-1].up == 0 and detail.buckets[-1].total == 1 and detail.buckets[-1].state == "down"
    assert all(bucket.state == "empty" for bucket in detail.buckets[:-1])


async def test_monitor_disabled_probes_nothing_and_returns_no_summary():
    entry = make_entry()
    probed = False

    async def fake_probe(url, timeout):
        nonlocal probed
        probed = True
        return ProbeResult(ok=True, status_code=200)

    monitor = AvailabilityMonitor(lambda: AvailabilityConfig(enabled=False), lambda: make_view(entry), probe=fake_probe)
    assert await monitor.run_once() == 0
    assert probed is False
    assert monitor.summary_for(entry) is None
    detail = monitor.detail_for(entry)
    assert detail.enabled is False and detail.url == "http://plex.lan/" and detail.state == "unknown"
    assert len(detail.buckets) == 24 and all(bucket.state == "empty" for bucket in detail.buckets)


async def test_changing_a_cards_link_starts_fresh_history():
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    old = make_entry(url="http://old.lan/")
    new = make_entry(url="http://new.lan/")
    current = {"view": make_view(old)}

    async def fake_probe(url, timeout):
        return ProbeResult(ok=True, status_code=200)

    monitor = AvailabilityMonitor(
        lambda: AvailabilityConfig(enabled=True),
        lambda: current["view"],
        probe=fake_probe,
        now=Clock(now),
    )
    await monitor.run_once()
    assert monitor.summary_for(old).samples_24h == 1
    current["view"] = make_view(new)
    fresh = monitor.summary_for(new)
    assert fresh is not None and fresh.state == "unknown" and fresh.samples_24h == 0 and fresh.uptime_24h is None
    detail = monitor.detail_for(new)
    assert detail.since is None and all(bucket.state == "empty" for bucket in detail.buckets)
    await monitor.run_once()
    assert monitor.summary_for(new).state == "up" and monitor.summary_for(new).samples_24h == 1


async def test_summary_uses_raw_24h_and_rolled_up_7d_after_pruning(tmp_path):
    now = datetime(2026, 12, 20, 12, 34, 56, tzinfo=UTC)
    entry = make_entry(url="http://plex.lan/")
    url = entry.links[0].url
    store = Store(tmp_path / "state.db")
    try:
        for at, ok in [
            (now - timedelta(days=10), True),
            (now - timedelta(days=2), False),
            (now - timedelta(hours=36), True),
            (now - timedelta(hours=2), True),
        ]:
            store.record_service_probe(entry.id, url, at, ok, 200 if ok else 500, None if ok else "HTTP 500", 4)
        store.prune_service_probes(
            now - timedelta(hours=48), (now - timedelta(days=30)).replace(minute=0, second=0, microsecond=0)
        )
        monitor = AvailabilityMonitor(
            lambda: AvailabilityConfig(enabled=True, keep_days=30), lambda: make_view(entry), store, now=Clock(now)
        )
        summary = monitor.summary_for(entry)
        assert summary is not None and summary.state == "up"
        assert summary.uptime_24h == 100.0 and summary.samples_24h == 1
        assert summary.uptime_7d == 66.7 and summary.samples_7d == 3
        detail = monitor.detail_for(entry)
        assert detail.since == (now - timedelta(days=10)).replace(minute=0, second=0, microsecond=0)
        sample_hour = (now - timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)
        bucket = next(item for item in detail.buckets if item.start == sample_hour)
        assert bucket.state == "up" and bucket.total == 1
        assert detail.buckets[-1].start == now.replace(minute=0, second=0, microsecond=0)
        assert sum(item.total for item in detail.buckets) == 1  # 36 h ago is outside the 24-bucket window
    finally:
        store.close()


async def test_monitor_start_probes_and_stop_cancels(monkeypatch):
    monkeypatch.setattr(availability_mod, "FIRST_PROBE_DELAY", 0.0)
    entry = make_entry()
    probed = asyncio.Event()

    async def fake_probe(url, timeout):
        probed.set()
        return ProbeResult(ok=True, status_code=200)

    monitor = AvailabilityMonitor(lambda: AvailabilityConfig(enabled=True), lambda: make_view(entry), probe=fake_probe)
    monitor.start()
    await asyncio.wait_for(probed.wait(), 2.0)
    for _ in range(100):
        if monitor.last_run is not None:
            break
        await asyncio.sleep(0.01)
    assert monitor.last_run is not None and monitor.next_run is not None
    await monitor.stop()
    assert monitor._task is None and monitor.next_run is None


async def test_monitor_start_does_nothing_when_disabled():
    monitor = AvailabilityMonitor(lambda: AvailabilityConfig(enabled=False), lambda: make_view(make_entry()))
    monitor.start()
    assert monitor._task is None
    await monitor.stop()


def test_services_api_exposes_availability_and_detail(tmp_path, monkeypatch):
    monkeypatch.setattr(availability_mod, "FIRST_PROBE_DELAY", 3600.0)
    cfg = AppConfig(
        demo=True,
        state_file=str(tmp_path / "state.db"),
        services={"availability": {"enabled": True, "interval": "10m", "timeout": 2}},
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        targets = client.get("/api/targets").json()["targets"]
        pi = next(t for t in targets if t["target"]["name"] == "pi4")["target"]["id"]
        client.post("/api/actions", json={"action": "stacks", "target_ids": [pi]})
        _wait_for_jobs(client)

        services = client.get("/api/services").json()["services"]
        pihole = next(
            s for s in services if s["name"] == "pihole" and s["links"][0]["url"].endswith("pihole.demo.local/")
        )
        assert pihole["availability"]["url"] == "https://pihole.demo.local/"
        assert pihole["availability"]["state"] == "unknown" and pihole["availability"]["samples_24h"] == 0
        support = next(s for s in services if not s["ui"] and not s["hidden"])
        assert support["availability"] is None

        async def fake_probe(url, timeout):
            if "pihole" in url:
                return ProbeResult(ok=True, status_code=200, latency_ms=7)
            return ProbeResult(ok=False, error="timed out")

        app.state.availability._probe = fake_probe
        probed = client.portal.call(app.state.availability.run_once)
        assert probed >= 1

        services = client.get("/api/services").json()["services"]
        pihole = next(s for s in services if s["id"] == pihole["id"])
        assert pihole["availability"]["state"] == "up"
        assert pihole["availability"]["uptime_24h"] == 100.0 and pihole["availability"]["samples_24h"] == 1
        assert pihole["availability"]["last_checked_at"]

        detail = client.get("/api/services/availability", params={"service_id": pihole["id"]})
        assert detail.status_code == 200 and detail.headers["cache-control"] == "no-store"
        body = detail.json()
        assert body["service_id"] == pihole["id"] and body["name"] == "pihole"
        assert body["url"] == "https://pihole.demo.local/" and body["enabled"] is True
        assert body["state"] == "up" and body["uptime_24h"] == 100.0 and body["uptime_7d"] == 100.0
        assert body["last_status_code"] == 200 and body["last_latency_ms"] == 7
        assert body["interval"] == 600 and body["timeout"] == 2.0
        assert len(body["buckets"]) == 24
        assert body["buckets"][-1]["state"] == "up" and body["buckets"][-1]["total"] == 1
        assert all(bucket["state"] == "empty" for bucket in body["buckets"][:-1])

        hidden = client.post("/api/services/hidden", json={"service_ids": [pihole["id"]], "hidden": True})
        assert hidden.status_code == 200
        after = client.get("/api/services").json()["services"]
        assert next(s for s in after if s["id"] == pihole["id"])["availability"] is None

        assert client.get("/api/services/availability", params={"service_id": "nope"}).status_code == 404
        assert client.get("/api/services/availability", params={"service_id": "bad id!"}).status_code == 400
        assert client.get("/api/services/availability").status_code == 422


def test_services_api_availability_off_by_default(tmp_path):
    app = create_app(AppConfig(demo=True, state_file=str(tmp_path / "state.db")))
    with TestClient(app) as client:
        services = client.get("/api/services").json()["services"]
        assert services and all(service["availability"] is None for service in services)
        detail = client.get("/api/services/availability", params={"service_id": services[0]["id"]}).json()
        assert detail["enabled"] is False and detail["state"] == "unknown" and detail["samples_24h"] == 0
