"""Opt-in availability probes for the Services tab: display-only history, never an alert or update input.

Each visible card's main link is checked on a timer with a short HTTP GET (no redirects followed). 2xx, 3xx
and 401/403 count as up (a login page means the service answers); everything else, a timeout or a connection
error counts as down. Certificates are not verified: the question is whether the service answers, nothing is sent
to it, and homelab UIs are mostly self-signed or behind a private CA.

A link that has never answered at all (name not found, refused, timed out from the dashboard's container) is
"unreachable", not 0%: the dashboard can't tell it apart from a service it has no route to. The first successful
probe drops those earlier failures. Raw samples are kept for 48 h and rolled up per hour for ``keep_days``; history
is keyed
by ``(service_id, url)``, so changing a card's link starts a fresh history.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

from . import __version__
from .config import AvailabilityConfig
from .models import (
    AvailabilityBucket,
    ProbeSample,
    ServiceAvailability,
    ServiceAvailabilityDetail,
    ServiceEntry,
    ServicesView,
)
from .store import Store
from .urls import safe_url

log = logging.getLogger("fleetdeck.availability")
# Let the catalogue settle after start-up before the first round.
FIRST_PROBE_DELAY = 20.0
DISABLED_POLL = 30.0
RAW_RETENTION = timedelta(hours=48)
HISTORY_WINDOW = timedelta(days=7)
EVER = datetime(1970, 1, 1, tzinfo=UTC)
BUCKETS = 24
MAX_CONCURRENT_PROBES = 8
USER_AGENT = f"Fleetdeck/{__version__} availability probe"


def is_up_status(status_code: int) -> bool:
    """2xx, 3xx and 401/403 count as up; other responses (404, 5xx, 429, ...) count as down."""
    return 200 <= status_code < 400 or status_code in (401, 403)


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _hour_floor(value: datetime) -> datetime:
    value = _utc(value)
    return value.replace(minute=0, second=0, microsecond=0)


def _percent(up: int, total: int) -> float | None:
    return round(up * 100.0 / total, 1) if total else None


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    status_code: int | None = None
    error: str | None = None
    latency_ms: int | None = None


@dataclass(frozen=True)
class ProbeTarget:
    service_id: str
    url: str


def probe_targets(view: ServicesView) -> list[ProbeTarget]:
    """Visible cards that look like a UI and have an http(s) main link: the set that is probed."""
    out: list[ProbeTarget] = []
    seen: set[tuple[str, str]] = set()
    for entry in view.services:
        if not entry.ui or entry.hidden or not entry.links:
            continue
        url = safe_url(entry.links[0].url)
        if url is None or (entry.id, url) in seen:
            continue
        seen.add((entry.id, url))
        out.append(ProbeTarget(entry.id, url))
    return out


async def probe_url(url: str, timeout: float = 5.0, *, client: httpx.AsyncClient | None = None) -> ProbeResult:
    """One HTTP GET of ``url`` (headers only; redirects are not followed). Never raises for network errors."""
    clean = safe_url(url)
    if clean is None:
        return ProbeResult(ok=False, error="not a usable http(s) address")
    own = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=timeout, follow_redirects=False, verify=False)
    started = time.monotonic()
    try:
        async with client.stream(
            "GET", clean, timeout=timeout, follow_redirects=False, headers={"User-Agent": USER_AGENT}
        ) as response:
            latency_ms = int((time.monotonic() - started) * 1000)
            ok = is_up_status(response.status_code)
            return ProbeResult(
                ok=ok,
                status_code=response.status_code,
                error=None if ok else f"HTTP {response.status_code}",
                latency_ms=latency_ms,
            )
    except httpx.TimeoutException:
        return ProbeResult(ok=False, error="timed out")
    except httpx.HTTPError as exc:
        message = str(exc) or type(exc).__name__
        return ProbeResult(ok=False, error=message[:200])
    except Exception as exc:  # noqa: BLE001 - a bad URL must be recorded as down, not crash the round
        message = str(exc) or type(exc).__name__
        return ProbeResult(ok=False, error=message[:200])
    finally:
        if own:
            await client.aclose()


class MemoryProbeHistory:
    """In-memory stand-in for the store's probe tables when no state file is configured."""

    def __init__(self) -> None:
        self.samples: list[tuple[str, str, ProbeSample]] = []
        self.rollups: dict[tuple[str, str, datetime], list[int]] = {}

    def record_service_probe(
        self,
        service_id: str,
        url: str,
        checked_at: datetime,
        ok: bool,
        status_code: int | None = None,
        error: str | None = None,
        latency_ms: int | None = None,
    ) -> None:
        at = _utc(checked_at)
        sample = ProbeSample(
            checked_at=at,
            ok=ok,
            status_code=status_code,
            error=error[:200] if error else None,
            latency_ms=latency_ms,
        )
        self.samples.append((service_id, url, sample))
        bucket = self.rollups.setdefault((service_id, url, _hour_floor(at)), [0, 0])
        bucket[0] += int(ok)
        bucket[1] += 1

    def prune_service_probes(self, raw_before: datetime, rollups_before: datetime) -> None:
        raw_cut, roll_cut = _utc(raw_before), _utc(rollups_before)
        self.samples = [row for row in self.samples if row[2].checked_at >= raw_cut]
        self.rollups = {key: value for key, value in self.rollups.items() if key[2] >= roll_cut}

    def clear_service_probes(self, service_id: str, url: str) -> None:
        key = (service_id, url)
        self.samples = [row for row in self.samples if row[:2] != key]
        self.rollups = {k: value for k, value in self.rollups.items() if k[:2] != key}

    def latest_service_probe(self, service_id: str, url: str) -> ProbeSample | None:
        found = [sample for sid, link, sample in self.samples if sid == service_id and link == url]
        return max(found, key=lambda sample: sample.checked_at) if found else None

    def first_service_probe(self, service_id: str, url: str) -> datetime | None:
        times = [sample.checked_at for sid, link, sample in self.samples if sid == service_id and link == url]
        times += [hour for sid, link, hour in self.rollups if sid == service_id and link == url]
        return min(times, default=None)

    def service_probe_totals(
        self, service_id: str, url: str, since: datetime, *, rollups: bool = False
    ) -> tuple[int, int]:
        since = _utc(since)
        if rollups:
            rows = [
                (up, total)
                for (sid, link, hour), (up, total) in self.rollups.items()
                if sid == service_id and link == url and hour >= since
            ]
        else:
            rows = [
                (int(sample.ok), 1)
                for sid, link, sample in self.samples
                if sid == service_id and link == url and sample.checked_at >= since
            ]
        return sum(row[0] for row in rows), sum(row[1] for row in rows)

    def service_probe_rollups(self, service_id: str, url: str, since: datetime) -> list[tuple[datetime, int, int]]:
        since = _utc(since)
        rows = [
            (hour, up, total)
            for (sid, link, hour), (up, total) in self.rollups.items()
            if sid == service_id and link == url and hour >= since
        ]
        return sorted(rows)


class AvailabilityMonitor:
    """Background probe loop for the Services tab. Display-only: no alerts, restarts or update decisions."""

    def __init__(
        self,
        config: Callable[[], AvailabilityConfig],
        catalogue: Callable[[], ServicesView],
        store: Store | None = None,
        *,
        probe: Callable[[str, float], Awaitable[ProbeResult]] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._config = config
        self._catalogue = catalogue
        self._history: Store | MemoryProbeHistory = store if store is not None else MemoryProbeHistory()
        self._probe = probe
        self._now = now or (lambda: datetime.now(UTC))
        self._task: asyncio.Task | None = None
        self.next_run: datetime | None = None
        self.last_run: datetime | None = None

    def start(self) -> None:
        if self._task is None and self._config().enabled:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self.next_run = None
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def restart(self) -> None:
        """Apply a changed config now: stop the loop and start it again if probes are on."""
        await self.stop()
        self.start()

    async def _loop(self) -> None:
        await asyncio.sleep(FIRST_PROBE_DELAY)
        while True:
            cfg = self._config()
            if not cfg.enabled:
                self.next_run = None
                await asyncio.sleep(DISABLED_POLL)
                continue
            started = time.monotonic()
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep probing whatever happens in one round
                log.exception("availability probe round failed")
            elapsed = time.monotonic() - started
            delay = max(float(cfg.interval) - elapsed, 1.0)
            self.next_run = self._now() + timedelta(seconds=delay)
            await asyncio.sleep(delay)

    async def run_once(self) -> int:
        """Probe every current target once, record the results and prune old history. Returns the count."""
        cfg = self._config()
        if not cfg.enabled:
            return 0
        targets = probe_targets(self._catalogue())
        if targets:
            client = (
                None
                if self._probe is not None
                else httpx.AsyncClient(follow_redirects=False, timeout=cfg.timeout, verify=False)
            )
            limit = asyncio.Semaphore(MAX_CONCURRENT_PROBES)

            async def one(target: ProbeTarget) -> None:
                async with limit:
                    try:
                        if self._probe is not None:
                            result = await self._probe(target.url, cfg.timeout)
                        else:
                            result = await probe_url(target.url, cfg.timeout, client=client)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - a broken probe counts as down, others continue
                        message = str(exc) or type(exc).__name__
                        result = ProbeResult(ok=False, error=message[:200])
                    if result.ok:
                        up, total = self._history.service_probe_totals(
                            target.service_id, target.url, EVER, rollups=True
                        )
                        if total and not up:
                            self._history.clear_service_probes(target.service_id, target.url)
                    self._history.record_service_probe(
                        target.service_id,
                        target.url,
                        self._now(),
                        result.ok,
                        result.status_code,
                        result.error,
                        result.latency_ms,
                    )

            try:
                await asyncio.gather(*(one(target) for target in targets))
            finally:
                if client is not None:
                    await client.aclose()
        now = self._now()
        self.last_run = now
        self._history.prune_service_probes(now - RAW_RETENTION, _hour_floor(now - timedelta(days=cfg.keep_days)))
        return len(targets)

    def summary_for(self, entry: ServiceEntry) -> ServiceAvailability | None:
        """The compact summary for one card, or None when probes are off or the card has no http(s) link."""
        cfg = self._config()
        if not cfg.enabled or not entry.ui or entry.hidden or not entry.links:
            return None
        url = safe_url(entry.links[0].url)
        if url is None:
            return None
        return self._summary(entry.id, url, _utc(self._now()))

    def detail_for(self, entry: ServiceEntry) -> ServiceAvailabilityDetail:
        """Full history for one card: 24 h and 7 d totals plus 24 hourly buckets, oldest first."""
        cfg = self._config()
        now = _utc(self._now())
        url = safe_url(entry.links[0].url) if entry.links else None
        common = {"service_id": entry.id, "name": entry.name, "enabled": cfg.enabled}
        limits = {"interval": cfg.interval, "timeout": cfg.timeout, "keep_days": cfg.keep_days}
        if url is None:
            return ServiceAvailabilityDetail(**common, **limits)
        summary = self._summary(entry.id, url, now)
        unreachable = summary.state == "unreachable"
        latest = self._history.latest_service_probe(entry.id, url)
        start = _hour_floor(now) - timedelta(hours=BUCKETS - 1)
        rollups = [] if unreachable else self._history.service_probe_rollups(entry.id, url, start)
        rows = {hour: (up, total) for hour, up, total in rollups}
        buckets = []
        for offset in range(BUCKETS):
            hour = start + timedelta(hours=offset)
            up, total = rows.get(hour, (0, 0))
            buckets.append(AvailabilityBucket(start=hour, up=up, total=total))
        return ServiceAvailabilityDetail(
            **common,
            **limits,
            url=url,
            state=summary.state,
            uptime_24h=summary.uptime_24h,
            uptime_7d=summary.uptime_7d,
            samples_24h=summary.samples_24h,
            samples_7d=summary.samples_7d,
            last_checked_at=summary.last_checked_at,
            last_status_code=latest.status_code if latest else None,
            last_error=latest.error if latest else None,
            last_latency_ms=latest.latency_ms if latest else None,
            since=self._history.first_service_probe(entry.id, url),
            buckets=buckets,
        )

    def _summary(self, service_id: str, url: str, now: datetime) -> ServiceAvailability:
        latest = self._history.latest_service_probe(service_id, url)
        up_24, total_24 = self._history.service_probe_totals(service_id, url, now - timedelta(hours=24))
        up_7, total_7 = self._history.service_probe_totals(
            service_id, url, _hour_floor(now - HISTORY_WINDOW), rollups=True
        )
        state = "unknown" if latest is None else ("up" if latest.ok else "down")
        # No HTTP answer now and never a successful probe: nothing to put a percentage on.
        if state == "down" and latest.status_code is None:
            if not self._history.service_probe_totals(service_id, url, EVER, rollups=True)[0]:
                state = "unreachable"
        unreachable = state == "unreachable"
        return ServiceAvailability(
            url=url,
            state=state,
            uptime_24h=None if unreachable else _percent(up_24, total_24),
            uptime_7d=None if unreachable else _percent(up_7, total_7),
            samples_24h=total_24,
            samples_7d=total_7,
            last_checked_at=latest.checked_at if latest else None,
        )
