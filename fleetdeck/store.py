"""Keeps check results, job history and hidden machines in SQLite so a restart doesn't lose them.

Writes are small and rare (one per finished check or job), so the stdlib ``sqlite3``
module is used directly from the event loop.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from .models import CheckResult, DockerSettings, Job, ProbeSample, StacksResult

log = logging.getLogger(__name__)
# Upgrade logs can be long; keep the end, which is where errors are.
MAX_STORED_LOG_LINES = 5000
INTERRUPTED = "interrupted: the dashboard restarted while this job was running"
NEVER_STARTED = "not run: the dashboard restarted before this job started"


def _stamp(value: datetime) -> str:
    """UTC ISO text with a fixed width, so range and order comparisons work in SQLite."""
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def mark_interrupted(job: Job) -> None:
    """Fail a job that a shutdown or restart cut off."""
    msg = INTERRUPTED if job.started_at else NEVER_STARTED
    job.status, job.error = "failed", msg
    job.finished_at = job.finished_at or datetime.now(UTC)
    job.log.append(f"!! {msg}")


class Store:
    def __init__(self, path: str | Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Opened while the app is built, used from the event loop (maybe another thread, but never two
        # at once).
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS checks (target_id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS jobs (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,"
            " data TEXT NOT NULL)"
        )
        self.db.execute("CREATE TABLE IF NOT EXISTS stacks (target_id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS hidden (target_id TEXT PRIMARY KEY)")
        self.db.execute("CREATE TABLE IF NOT EXISTS hidden_services (service_id TEXT PRIMARY KEY)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS service_categories (service_id TEXT PRIMARY KEY, category TEXT NOT NULL)"
        )
        self.db.execute("CREATE TABLE IF NOT EXISTS service_links (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS service_urls (service_id TEXT PRIMARY KEY, url TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS monitor_only (target_id TEXT PRIMARY KEY)")
        self.db.execute("CREATE TABLE IF NOT EXISTS backup_places (target_id TEXT PRIMARY KEY, path TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS docker_settings (target_id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS update_commands (target_id TEXT PRIMARY KEY, command TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS console_log (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,"
            " data TEXT NOT NULL)"
        )
        self.db.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS vulns (digest TEXT PRIMARY KEY, data TEXT NOT NULL)")
        # Service availability probes: raw samples for the last 48 h, hourly rollups for keep_days.
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS service_probes ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, service_id TEXT NOT NULL, url TEXT NOT NULL,"
            " checked_at TEXT NOT NULL, ok INTEGER NOT NULL, status_code INTEGER, error TEXT, latency_ms INTEGER)"
        )
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS service_probes_lookup ON service_probes (service_id, url, checked_at)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS service_probe_rollups ("
            "service_id TEXT NOT NULL, url TEXT NOT NULL, hour TEXT NOT NULL, up INTEGER NOT NULL,"
            " total INTEGER NOT NULL, PRIMARY KEY (service_id, url, hour))"
        )

    def close(self) -> None:
        self.db.close()

    def save_check(self, target_id: str, check: CheckResult) -> None:
        self.db.execute(
            "INSERT INTO checks (target_id, data) VALUES (?, ?)"
            " ON CONFLICT(target_id) DO UPDATE SET data = excluded.data",
            (target_id, check.model_dump_json()),
        )

    def load_checks(self) -> dict[str, CheckResult]:
        out: dict[str, CheckResult] = {}
        for target_id, data in self.db.execute("SELECT target_id, data FROM checks"):
            try:
                out[target_id] = CheckResult.model_validate_json(data)
            except ValueError:
                log.warning("dropping unreadable stored check for %s", target_id)
        return out

    def save_stacks(self, target_id: str, result: StacksResult) -> None:
        self.db.execute(
            "INSERT INTO stacks (target_id, data) VALUES (?, ?)"
            " ON CONFLICT(target_id) DO UPDATE SET data = excluded.data",
            (target_id, result.model_dump_json()),
        )

    def load_stacks(self) -> dict[str, StacksResult]:
        out: dict[str, StacksResult] = {}
        for target_id, data in self.db.execute("SELECT target_id, data FROM stacks"):
            try:
                out[target_id] = StacksResult.model_validate_json(data)
            except ValueError:
                log.warning("dropping unreadable stored Docker check for %s", target_id)
        return out

    def load_docker_settings(self) -> dict[str, DockerSettings]:
        out: dict[str, DockerSettings] = {}
        for target_id, data in self.db.execute("SELECT target_id, data FROM docker_settings"):
            try:
                out[target_id] = DockerSettings.model_validate_json(data)
            except ValueError:
                # Fail closed: a corrupt policy must never silently re-enable stack updates.
                log.warning("unreadable Docker settings for %s; disabling Docker management", target_id)
                out[target_id] = DockerSettings(mode="disabled")
        return out

    def save_docker_settings(self, target_id: str, settings: DockerSettings) -> None:
        self.db.execute(
            "INSERT INTO docker_settings (target_id, data) VALUES (?, ?)"
            " ON CONFLICT(target_id) DO UPDATE SET data = excluded.data",
            (target_id, settings.model_dump_json()),
        )

    def save_job(self, job: Job) -> None:
        if len(job.log) > MAX_STORED_LOG_LINES:
            job = job.model_copy(update={"log": ["… (earlier output trimmed)", *job.log[-MAX_STORED_LOG_LINES:]]})
        # Keep the original insertion order (seq) when a job is saved again on completion.
        self.db.execute(
            "INSERT INTO jobs (id, data) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET data = excluded.data",
            (job.id, job.model_dump_json()),
        )

    def delete_jobs(self, ids: list[str]) -> None:
        self.db.executemany("DELETE FROM jobs WHERE id = ?", [(i,) for i in ids])

    def load_hidden(self) -> set[str]:
        return {tid for (tid,) in self.db.execute("SELECT target_id FROM hidden")}

    def set_hidden(self, target_ids: list[str], hidden: bool) -> None:
        if hidden:
            sql = "INSERT OR IGNORE INTO hidden (target_id) VALUES (?)"
        else:
            sql = "DELETE FROM hidden WHERE target_id = ?"
        self.db.executemany(sql, [(t,) for t in target_ids])

    def load_hidden_services(self) -> set[str]:
        return {sid for (sid,) in self.db.execute("SELECT service_id FROM hidden_services")}

    def set_hidden_services(self, service_ids: list[str], hidden: bool) -> None:
        if hidden:
            sql = "INSERT OR IGNORE INTO hidden_services (service_id) VALUES (?)"
        else:
            sql = "DELETE FROM hidden_services WHERE service_id = ?"
        self.db.executemany(sql, [(s,) for s in service_ids])

    def load_service_categories(self) -> dict[str, str]:
        return dict(self.db.execute("SELECT service_id, category FROM service_categories"))

    def set_service_categories(self, service_ids: list[str], category: str) -> None:
        """Move services to ``category``; a blank category drops the override (back to the automatic group)."""
        if category:
            sql = "INSERT OR REPLACE INTO service_categories (service_id, category) VALUES (?, ?)"
            self.db.executemany(sql, [(sid, category) for sid in service_ids])
        else:
            sql = "DELETE FROM service_categories WHERE service_id = ?"
            self.db.executemany(sql, [(sid,) for sid in service_ids])

    def load_service_links(self) -> dict[str, str]:
        return dict(self.db.execute("SELECT id, data FROM service_links"))

    def save_service_link(self, link_id: str, data: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO service_links (id, data) VALUES (?, ?)", (link_id, data))

    def delete_service_link(self, link_id: str) -> None:
        self.db.execute("DELETE FROM service_links WHERE id = ?", (link_id,))

    def load_service_urls(self) -> dict[str, str]:
        """URLs set per service in the Services tab's edit mode (service id -> URL)."""
        return dict(self.db.execute("SELECT service_id, url FROM service_urls"))

    def save_service_url(self, service_id: str, url: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO service_urls (service_id, url) VALUES (?, ?)", (service_id, url))

    def delete_service_url(self, service_id: str) -> None:
        self.db.execute("DELETE FROM service_urls WHERE service_id = ?", (service_id,))

    def load_monitor_only(self) -> set[str]:
        return {tid for (tid,) in self.db.execute("SELECT target_id FROM monitor_only")}

    def set_monitor_only(self, target_ids: list[str], on: bool) -> None:
        if on:
            sql = "INSERT OR IGNORE INTO monitor_only (target_id) VALUES (?)"
        else:
            sql = "DELETE FROM monitor_only WHERE target_id = ?"
        self.db.executemany(sql, [(t,) for t in target_ids])

    def load_vuln(self, digest: str) -> str | None:
        """The stored scan (JSON text) of an image, by its registry digest."""
        row = self.db.execute("SELECT data FROM vulns WHERE digest = ?", (digest,)).fetchone()
        return row[0] if row else None

    def save_vuln(self, digest: str, data: str) -> None:
        self.db.execute(
            "INSERT INTO vulns (digest, data) VALUES (?, ?) ON CONFLICT(digest) DO UPDATE SET data = excluded.data",
            (digest, data),
        )

    def get_value(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_value(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def add_console_log(self, at: str, data: str) -> int:
        return self.db.execute("INSERT INTO console_log (at, data) VALUES (?, ?)", (at, data)).lastrowid

    def update_console_log(self, row_id: int, data: str) -> None:
        self.db.execute("UPDATE console_log SET data = ? WHERE id = ?", (data, row_id))

    def load_console_log(self, limit: int) -> list[str]:
        """The newest ``limit`` audit rows (JSON text), newest first."""
        return [d for (d,) in self.db.execute("SELECT data FROM console_log ORDER BY id DESC LIMIT ?", (limit,))]

    def prune_console_log(self, before: str) -> None:
        self.db.execute("DELETE FROM console_log WHERE at < ?", (before,))

    def load_backup_places(self) -> dict[str, str]:
        return dict(self.db.execute("SELECT target_id, path FROM backup_places"))

    def set_backup_place(self, target_id: str, path: str | None) -> None:
        if path is None:
            self.db.execute("DELETE FROM backup_places WHERE target_id = ?", (target_id,))
        else:
            self.db.execute(
                "INSERT INTO backup_places (target_id, path) VALUES (?, ?)"
                " ON CONFLICT(target_id) DO UPDATE SET path = excluded.path",
                (target_id, path),
            )

    def load_update_commands(self) -> dict[str, str]:
        return dict(self.db.execute("SELECT target_id, command FROM update_commands"))

    def set_update_command(self, target_id: str, command: str | None) -> None:
        if command is None:
            self.db.execute("DELETE FROM update_commands WHERE target_id = ?", (target_id,))
        else:
            self.db.execute(
                "INSERT INTO update_commands (target_id, command) VALUES (?, ?)"
                " ON CONFLICT(target_id) DO UPDATE SET command = excluded.command",
                (target_id, command),
            )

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
        """Keep one raw probe sample and add it to its hourly rollup, atomically."""
        at = _stamp(checked_at)
        hour = _stamp(checked_at.astimezone(UTC).replace(minute=0, second=0, microsecond=0))
        self.db.execute("BEGIN")
        try:
            self.db.execute(
                "INSERT INTO service_probes (service_id, url, checked_at, ok, status_code, error, latency_ms)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (service_id, url, at, int(ok), status_code, error[:200] if error else None, latency_ms),
            )
            self.db.execute(
                "INSERT INTO service_probe_rollups (service_id, url, hour, up, total) VALUES (?, ?, ?, ?, 1)"
                " ON CONFLICT(service_id, url, hour) DO UPDATE SET up = up + excluded.up, total = total + 1",
                (service_id, url, hour, int(ok)),
            )
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def prune_service_probes(self, raw_before: datetime, rollups_before: datetime) -> None:
        """Drop raw samples older than ``raw_before`` and hourly rollups starting before ``rollups_before``."""
        self.db.execute("DELETE FROM service_probes WHERE checked_at < ?", (_stamp(raw_before),))
        self.db.execute("DELETE FROM service_probe_rollups WHERE hour < ?", (_stamp(rollups_before),))

    def clear_service_probes(self, service_id: str, url: str) -> None:
        """Forget the probe history of one service link."""
        for table in ("service_probes", "service_probe_rollups"):
            self.db.execute(f"DELETE FROM {table} WHERE service_id = ? AND url = ?", (service_id, url))

    def latest_service_probe(self, service_id: str, url: str) -> ProbeSample | None:
        row = self.db.execute(
            "SELECT checked_at, ok, status_code, error, latency_ms FROM service_probes"
            " WHERE service_id = ? AND url = ? ORDER BY checked_at DESC, id DESC LIMIT 1",
            (service_id, url),
        ).fetchone()
        if row is None:
            return None
        checked_at, ok, status_code, error, latency_ms = row
        return ProbeSample(
            checked_at=datetime.fromisoformat(checked_at),
            ok=bool(ok),
            status_code=status_code,
            error=error,
            latency_ms=latency_ms,
        )

    def first_service_probe(self, service_id: str, url: str) -> datetime | None:
        """Earliest retained raw sample or hourly rollup for this service and URL."""
        raw = self.db.execute(
            "SELECT MIN(checked_at) FROM service_probes WHERE service_id = ? AND url = ?", (service_id, url)
        ).fetchone()
        rolled = self.db.execute(
            "SELECT MIN(hour) FROM service_probe_rollups WHERE service_id = ? AND url = ?", (service_id, url)
        ).fetchone()
        times = [
            datetime.fromisoformat(value) for value in (raw[0] if raw else None, rolled[0] if rolled else None) if value
        ]
        return min(times, default=None)

    def service_probe_totals(
        self, service_id: str, url: str, since: datetime, *, rollups: bool = False
    ) -> tuple[int, int]:
        """``(up, total)`` probe counts for this service and URL since ``since``: raw samples or hourly rollups."""
        if rollups:
            row = self.db.execute(
                "SELECT COALESCE(SUM(up), 0), COALESCE(SUM(total), 0) FROM service_probe_rollups"
                " WHERE service_id = ? AND url = ? AND hour >= ?",
                (service_id, url, _stamp(since)),
            ).fetchone()
        else:
            row = self.db.execute(
                "SELECT COALESCE(SUM(ok), 0), COUNT(*) FROM service_probes"
                " WHERE service_id = ? AND url = ? AND checked_at >= ?",
                (service_id, url, _stamp(since)),
            ).fetchone()
        return int(row[0] or 0), int(row[1] or 0)

    def service_probe_rollups(self, service_id: str, url: str, since: datetime) -> list[tuple[datetime, int, int]]:
        """Hourly ``(hour_start, up, total)`` rows since ``since``, oldest first."""
        rows = self.db.execute(
            "SELECT hour, up, total FROM service_probe_rollups"
            " WHERE service_id = ? AND url = ? AND hour >= ? ORDER BY hour",
            (service_id, url, _stamp(since)),
        ).fetchall()
        return [(datetime.fromisoformat(hour), int(up), int(total)) for hour, up, total in rows]

    def load_jobs(self, limit: int) -> list[Job]:
        """The newest ``limit`` jobs, oldest first. Jobs that were still running are marked as failed,
        except those the job manager can pick up again (an upgrade running detached on its target, or
        a reboot it was waiting for)."""
        rows = self.db.execute("SELECT data FROM jobs ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        jobs: list[Job] = []
        for (data,) in reversed(rows):
            try:
                job = Job.model_validate_json(data)
            except ValueError:
                log.warning("dropping unreadable stored job")
                continue
            if job.status in ("queued", "running") and not job.resumable:
                mark_interrupted(job)
                self.save_job(job)
            jobs.append(job)
        # Older rows beyond the limit are no longer reachable from the UI.
        self.db.execute("DELETE FROM jobs WHERE seq NOT IN (SELECT seq FROM jobs ORDER BY seq DESC LIMIT ?)", (limit,))
        return jobs
