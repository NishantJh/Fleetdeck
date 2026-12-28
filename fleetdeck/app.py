from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import socket
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__
from .availability import AvailabilityMonitor
from .backup import add_backup_routes
from .backup_runs import check_destination
from .config import MAX_UPDATE_COMMAND, AppConfig, StaticServiceLink, check_update_command, config_path, load_config
from .console import Console, client_ip, network_problem
from .console_routes import add_console_routes
from .dockhand import DockhandReader, DockhandStatus, demo_status
from .dockhand_updates import DockhandUpdateRequest, excluded, install, validate_selection
from .icons import IconCache, valid_slug
from .inventory import Inventory, build_providers
from .jobs import JobManager
from .models import CheckResult, DockerSettings, Job, JobAction, ServicesView, StacksResult, Target
from .notify import Notifier
from .onboarding import Paths
from .providers.proxmox import PROTECTED_NOTE
from .registry import RegistryClient
from .report import build_report
from .scheduler import Scheduler
from .security import LoginThrottle, Sessions, add_login_routes, make_guard, password_ok, session_secret
from .selfupdate import SELF_UPDATE_LOG, find_dashboard, finish_startup, mark_stale
from .selfupdate import begin as self_update_begin
from .selfupdate import info as self_update_info
from .selfupdate import mark_failed as self_update_failed
from .selfupdate import pull_script as self_update_pull
from .selfupdate import read_result as self_update_result
from .selfupdate import recreate_script as self_update_recreate
from .service_sources import SourceCache, demo_source
from .services import build_services
from .setup_routes import add_setup_routes
from .stacks import _own_id
from .store import Store
from .tunnels import TunnelManager
from .tunnels import manager as tunnel_manager
from .urls import safe_url
from .vulnscan import Scanner, StackVulns, VulnScans

log = logging.getLogger("fleetdeck")
STATIC = Path(__file__).parent / "static"


class TargetView(BaseModel):
    target: Target
    check: CheckResult | None = None
    active_job: Job | None = None
    hidden: bool = False
    # Why this host can't be updated or rebooted right now (a guest or Docker on it is updating).
    blocked: str | None = None
    # What the last Docker check found (None: never checked).
    stacks: StacksResult | None = None
    # Looks like the machine this dashboard runs on: shown with a "dashboard" tag.
    runs_dashboard: bool = False
    docker_settings: DockerSettings = Field(default_factory=DockerSettings)
    # Configured monitor-only, including restrictions retained from legacy dashboard overrides.
    monitor_only: bool = False
    dockhand: DockhandStatus | None = None
    dockhand_updates_allowed: bool = False
    # The machine's own command that Update runs instead of the OS upgrade (from the config or set here).
    update_command: str | None = None
    # Vulnerability scan of each stack's images, by stack name (empty unless security.scan_images is on).
    vulns: dict[str, StackVulns] = Field(default_factory=dict)


class ActionRequest(BaseModel):
    action: JobAction
    target_ids: list[str] = Field(max_length=1000)
    # Upgrade only: reboot afterwards when the upgrade leaves a reboot pending.
    reboot_if_required: bool = False
    # Upgrade only: snapshot guests first.
    snapshot_first: bool = False
    # Backup only: a folder (or mounted network share) on the machine to put it in, instead of the default.
    destination: str | None = Field(None, max_length=1024)
    # Stack update only: the Compose project to update, and whether to remove unused old images after.
    stack: str | None = Field(None, max_length=160)
    prune: bool = False


class RestoreTestRequest(BaseModel):
    storage: str | None = Field(None, max_length=100)


class BackupPlaceRequest(BaseModel):
    target_id: str
    # The folder to always back up to; None goes back to the default place.
    path: str | None = Field(None, max_length=1024)


class UpdateCommandRequest(BaseModel):
    target_id: str
    # None or empty removes it: Update runs the built-in OS upgrade again.
    command: str | None = Field(None, max_length=MAX_UPDATE_COMMAND)
    # The dashboard password again: the command runs as root.
    password: str = Field(max_length=1024)


class HideRequest(BaseModel):
    target_ids: list[str] = Field(max_length=1000)
    hidden: bool = True


class HideServicesRequest(BaseModel):
    service_ids: list[str] = Field(min_length=1, max_length=500)
    hidden: bool = True


class MoveServicesRequest(BaseModel):
    service_ids: list[str] = Field(min_length=1, max_length=500)
    category: str = Field("", max_length=40)  # blank: back to the automatic group


class SetServiceUrlRequest(BaseModel):
    service_id: str = Field(min_length=1, max_length=512)
    url: str = Field("", max_length=2048)  # blank clears the card's own URL


SERVICE_ID = re.compile(r"^[A-Za-z0-9:._/@|\-]{1,512}$")
SERVICE_CATEGORY = re.compile(r"^[A-Za-z0-9 &_-]{1,40}$")


class DockerSettingsRequest(DockerSettings):
    target_id: str


class DockhandCheckRequest(BaseModel):
    target_id: str = Field(min_length=1, max_length=512)


class StandaloneUpdateRequest(BaseModel):
    target_id: str = Field(min_length=1, max_length=512)
    container: str = Field(min_length=1, max_length=128)
    enabled: bool


class MonitorOnlyRequest(BaseModel):
    target_ids: list[str] = Field(max_length=1000)
    monitor_only: bool = True


def _runs_dashboard(target: Target, check: CheckResult | None, hostname: str) -> bool:
    """Whether the target is (or holds) this dashboard: found by the check, protected in the Proxmox
    config for that reason, or named like the machine we run on (when not in a container)."""
    if check is not None and check.runs_dashboard:
        return True
    return target.note == PROTECTED_NOTE or target.name.lower() == hostname


def create_app(
    cfg: AppConfig | None = None,
    inventory: Inventory | None = None,
    *,
    config_file: str | None = None,
    restart: Callable[[], None] | None = None,
) -> FastAPI:
    """``config_file`` is the file the setup page edits; ``restart`` reloads the app with it."""
    cfg = cfg or load_config(config_file)
    paths = Paths(Path(config_file or config_path()).absolute())
    # No login yet (a fresh install): only the setup page works, and only with a one-time link from
    # the logs, until it has created one. A demo without real machines stays usable, but its setup
    # API still needs the link: it can SSH anywhere and write the config.
    setup_token = None
    if cfg.auth is None and not cfg.allow_no_auth:
        setup_token = secrets.token_urlsafe(24)
    locked = setup_token is not None and (cfg.has_real_targets or not cfg.demo)
    if locked and cfg.has_real_targets:
        log.warning("No `auth:` in the config: the dashboard stays locked until an admin login is set up.")
    inventory = inventory or Inventory(build_providers(cfg) if not locked else [])
    store = _open_store(cfg.state_file)
    backup_folder = cfg.dashboard_backup_folder
    if backup_folder is not None and not cfg.backup_folder:
        # The default sits in the data volume, so it is ours to make; a folder the user names must be there already.
        try:
            backup_folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as e:
            log.warning("Could not create %s for backups saved on the dashboard: %s", backup_folder, e)
    jobs = JobManager(
        inventory,
        cfg.max_parallel,
        store,
        cfg.snapshot_keep,
        cfg.community_scripts_update,
        backup_folder,
        cfg.backup_age_recipient,
        cfg.backup_password,
        dockhand_targets={m.target_id: cfg.dockhand.url for m in cfg.dockhand.environments} if cfg.dockhand else {},
    )
    # Demo mode must never contact a configured external manager.
    dockhand = DockhandReader(cfg.dockhand, store=store) if cfg.dockhand and not cfg.demo and not locked else None
    demo_dockhand = (
        {m.target_id: demo_status(cfg.dockhand.url) for m in cfg.dockhand.environments}
        if cfg.demo and cfg.dockhand
        else {}
    )
    notifier = Notifier(cfg.notify, cfg.public_url)  # targets can change from the Settings page
    sec = cfg.security
    scanner = Scanner(paths.config.parent / "trivy", sec.ignore_unfixed, sec.min_severity)
    if cfg.demo and not cfg.has_real_targets:
        from .providers.demo import DemoScanner

        scanner = DemoScanner(scanner.cache_dir, sec.ignore_unfixed, sec.min_severity)
    vulns = VulnScans(scanner, store, lambda tid: jobs.stacks.get(tid), notifier) if sec.scan_images else None
    background: set[asyncio.Task] = set()  # notifications and scans running, kept so they aren't garbage collected

    def scan_after_check(target_id: str) -> None:
        if vulns is not None:
            task = asyncio.create_task(vulns.scan_run([target_id]))
            background.add(task)
            task.add_done_callback(background.discard)

    jobs.after_stacks_check = scan_after_check
    # Docker checks ask the registries about digests instead of pulling. Demo images are made up: no lookups.
    registry = None if cfg.demo else RegistryClient()
    jobs.registry = registry
    scheduler = Scheduler(
        cfg.schedule.check_every,
        inventory,
        jobs,
        notifier,
        store,
        cfg.schedule.check_docker,
        cfg.schedule.auto_security_updates,
        cfg.schedule.auto_security_window,
        dockhand=dockhand,
        vulns=vulns,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if locked:
            log.warning(
                "First run: open http://<this machine>:%s to create the admin login and add machines. "
                "It asks for the setup code below, which changes every time the container starts. "
                "Or open http://<this machine>:%s/setup#token=%s",
                _published_port(),
                _published_port(),
                setup_token,
            )
            log.warning("Setup code: %s", setup_token)
        elif setup_token:
            log.info("Setup page: http://<this machine>:%s/setup#token=%s", _published_port(), setup_token)
            log.info("Setup code: %s", setup_token)
        elif cfg.auth is not None:
            # Setup is done: the one-time link is gone, so say where to go instead.
            log.info(
                "Setup is done: open http://<this machine>:%s and log in as %r. "
                "Add or remove machines with its Setup button.",
                _published_port(),
                cfg.auth.username,
            )
        if cfg.auth is None and not locked:
            log.warning("No auth configured: anyone who can reach this dashboard can update your machines.")
            if not cfg.allowed_hosts:
                log.warning("allowed_hosts is not set: without auth, web pages can reach the API via DNS rebinding.")
        if cfg.notify and not scheduler.interval:
            log.warning("Notifications are set up but schedule.check_every isn't, so nothing will be sent.")
        # Tunnels to machines that can't be reached directly; restarted if one dies.
        wanted = {h.name: h.tunnel for h in cfg.hosts if h.tunnel}
        tunnels = tunnel_manager(paths.keys / "tunnels")
        await asyncio.to_thread(tunnels.sync, wanted)
        watchdog = asyncio.create_task(_keep_tunnels(tunnels, wanted)) if wanted else None
        scheduler.start()
        availability.start()
        jobs.resume()  # upgrades and reboots a restart cut off, still going on their machines
        yield
        if watchdog is not None:
            watchdog.cancel()
        await scheduler.stop()  # first, so it can't queue checks during shutdown
        await availability.stop()
        await jobs.shutdown()
        if dockhand is not None:
            await dockhand.aclose()
        await notifier.aclose()
        if registry is not None:
            await registry.aclose()
        for provider in inventory.providers:
            client = getattr(provider, "client", None)
            if client is not None:
                await client.aclose()
        if store is not None:
            store.close()

    app = FastAPI(title="Fleetdeck", lifespan=lifespan)
    app.state.jobs = jobs
    app.state.inventory = inventory
    app.state.scheduler = scheduler
    app.state.vulns = vulns
    app.state.notifier = notifier
    app.state.dockhand = dockhand
    app.state.demo_dockhand = demo_dockhand
    app.state.setup_token = setup_token
    app.state.store = store

    # The login page's cookie; HTTP Basic (scripts, curl -u) keeps working alongside it.
    sessions = Sessions(cfg.auth, session_secret(store)) if cfg.auth is not None else None
    throttle = LoginThrottle()
    app.state.throttle = throttle
    guard = make_guard(cfg.auth, throttle, setup_token, locked, sessions)
    app.middleware("http")(guard)
    add_login_routes(app, cfg.auth, guard, throttle, sessions, STATIC / "login.html")
    if cfg.allowed_hosts:
        # Added last so it runs first: a request for a foreign Host never reaches the API.
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=cfg.allowed_hosts)

    hostname = socket.gethostname().split(".")[0].lower()
    own_id = _own_id()
    data_dir = Path(cfg.state_file).parent if cfg.state_file else paths.config.parent
    app_started = datetime.now(UTC)
    instance = secrets.token_hex(8)
    finish_startup(data_dir, app_started, __version__)
    self_update_lock = asyncio.Lock()

    def self_update_state() -> dict:
        mark_stale(data_dir, app_started)
        return {
            **self_update_info(jobs.stacks, own_id, __version__, inventory.targets, self_update_result(data_dir)),
            "instance": instance,
        }

    @app.get("/api/targets")
    async def list_targets(refresh: bool = False):
        await inventory.refresh(force=refresh)
        if dockhand is not None:
            await dockhand.refresh(force=refresh)
        errors = dict(inventory.errors)
        if cfg.dockhand:
            missing = [m for m in cfg.dockhand.environments if m.target_id not in inventory.targets]
            if missing:
                errors["Dockhand mapping"] = (
                    "No matching Fleetdeck machine for "
                    + ", ".join(f"environment {m.environment_id}: {m.target_id}" for m in missing)
                    + ". Use the exact target.id from /api/targets in dockhand.environments; "
                    "display names do not match."
                )
        views = [
            TargetView(
                target=t.model_copy(
                    update={
                        "can_start": t.can_start and t.id in inventory.power,
                        "can_restore_test": t.id in inventory.restore_previews,
                    }
                ),
                check=(check := jobs.checks.get(t.id)),
                active_job=_light(jobs.active_job(t.id)),
                hidden=t.id in jobs.hidden,
                blocked=jobs.update_blocked(t),
                stacks=jobs.stacks.get(t.id),
                runs_dashboard=_runs_dashboard(t, check, hostname),
                docker_settings=jobs.get_docker_settings(t.id),
                dockhand_updates_allowed=bool(
                    cfg.dockhand and any(m.target_id == t.id and m.allow_updates for m in cfg.dockhand.environments)
                ),
                monitor_only=jobs.monitor_only(t),
                dockhand=dockhand.status.get(t.id) if dockhand is not None else demo_dockhand.get(t.id),
                update_command=jobs.update_command(t),
                vulns=vulns.target_vulns(t.id) if vulns else {},
            )
            for t, _ in inventory.targets.values()
        ]
        return {
            "targets": views,
            "errors": errors,
            "backup_places": jobs.backup_places,
            "backup_folder": str(backup_folder) if backup_folder else None,
            "scanning": bool(vulns and vulns.running),
            "self_update": self_update_state(),
            "settings": {
                "scan_images": vulns is not None,
                "min_severity": sec.min_severity,
                "snapshot_before_upgrade": cfg.snapshot_before_upgrade,
                "community_scripts_update": cfg.community_scripts_update,
                "containers_visible": True,
                "dockhand_checks_allowed": bool(cfg.dockhand and cfg.dockhand.allow_checks),
                "dockhand_poll_seconds": cfg.dockhand.poll_seconds if cfg.dockhand else None,
                "dockhand_results_persistent": store is not None,
                "scheduled_container_checks": cfg.schedule.check_docker,
                "services": cfg.services.enabled,
            },
        }

    @app.get("/api/self-update")
    async def get_self_update():
        """This dashboard's version, whether it can update itself, and the last attempt."""
        return self_update_state()

    @app.post("/api/self-update")
    async def update_self():
        """Pull the newest image and recreate this dashboard's own container, detached.

        The pull is awaited, so a failure changes nothing. The recreate runs on the host after a
        short delay and survives this process stopping. Only the dashboard's own service is named."""
        state = self_update_state()
        if not state["supported"]:
            raise HTTPException(400, state["reason"] or "Fleetdeck cannot update itself here")
        if state.get("last", {}).get("state") == "recreating":
            raise HTTPException(409, "An update is already running")
        found = find_dashboard(jobs.stacks, own_id)
        if found is None:
            raise HTTPException(400, "Fleetdeck cannot see its own Compose stack")
        target_id, stack, service = found
        await inventory.refresh()
        entry = inventory.targets.get(target_id)
        if entry is None:
            raise HTTPException(400, "The machine that runs Fleetdeck is not in the inventory")
        target, executor = entry
        if self_update_lock.locked():
            raise HTTPException(409, "Fleetdeck is already updating")
        async with self_update_lock:
            try:
                pulled = await executor.run(self_update_pull(stack, service.name), timeout=300)
            except Exception as exc:  # a transport problem, not a Compose error
                log.info("self-update pull failed: %s", type(exc).__name__)
                raise HTTPException(502, f"Could not reach the machine that runs Fleetdeck: {exc}") from None
            if pulled.rc != 0:
                lines = (pulled.stderr or pulled.stdout).strip().splitlines()[-4:]
                detail = " ".join(lines)[:400] or "docker compose pull failed"
                raise HTTPException(502, f"Could not pull the new image: {detail}")
            # From here the container will be replaced: record it first, so the new process knows.
            self_update_begin(
                data_dir,
                version=__version__,
                image=service.image,
                target=getattr(target, "name", ""),
                service=service.name,
                stack=stack.name,
            )
            try:
                started = await executor.run(self_update_recreate(stack, service.name), timeout=30)
            except Exception as exc:
                self_update_failed(data_dir, f"The recreate could not be started: {exc}")
                raise HTTPException(502, "Could not start the container recreate on the host") from None
        if started.rc != 0:
            self_update_failed(data_dir, "The recreate could not be started on the host")
            raise HTTPException(502, "Could not start the container recreate on the host")
        log.info("self-update: pulled %s; recreating %s", service.image, stack.name)
        return {"started": True, "log": SELF_UPDATE_LOG}

    @app.post("/api/dockhand/check", status_code=202)
    async def check_dockhand(req: DockhandCheckRequest):
        if not cfg.dockhand or not cfg.dockhand.allow_checks:
            raise HTTPException(403, "Enable dockhand.allow_checks in Settings for explicit Dockhand checks")
        await inventory.refresh()
        if req.target_id not in inventory.targets or req.target_id not in jobs.dockhand_targets:
            raise HTTPException(404, "No Dockhand mapping for this machine")
        if any(
            j.target_id == req.target_id and j.action == "dockhand-update" and j.status in {"queued", "running"}
            for j in jobs.jobs.values()
        ):
            raise HTTPException(409, "Wait for the container update to finish")
        if cfg.demo:
            previous = demo_dockhand[req.target_id]
            now = datetime.now(UTC)
            demo_dockhand[req.target_id] = previous.model_copy(
                update={
                    "last_check_at": now,
                    "synced_at": now,
                    "containers": [
                        c.model_copy(
                            update={
                                "status": "current" if c.status in {"unknown", "updated"} else c.status,
                                "checked_at": now,
                                "source": "fleetdeck_button",
                            }
                        )
                        for c in previous.containers
                    ],
                }
            )
            return {"started": True, "simulated": True}
        if dockhand is None:
            raise HTTPException(409, "Dockhand status integration unavailable")
        try:
            dockhand.request_check(req.target_id)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except KeyError:
            raise HTTPException(404, "No Dockhand mapping for this machine") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"started": True}

    def update_guard(target_id: str, own_job=None):
        mapping = (
            next((m for m in cfg.dockhand.environments if m.target_id == target_id), None) if cfg.dockhand else None
        )
        if not mapping or not mapping.allow_updates or target_id not in jobs.dockhand_targets:
            raise HTTPException(403, "Enable Install container updates for this Dockhand machine first")
        try:
            target, _ = inventory.get(target_id)
        except KeyError:
            raise HTTPException(404, "Unknown target") from None
        if (
            not target.updatable
            or target.check_only
            or target.status not in {"running", "online"}
            or jobs.monitor_only(target)
        ):
            raise HTTPException(409, "Machine is unavailable, check-only or monitor-only")
        host_id = jobs._host_id(target)
        related = {target_id, host_id}
        if target.kind == "host":
            related.update(j.target_id for j in jobs._guest_jobs(target))
        if any(
            j.id != own_job and j.target_id in related and j.status in {"queued", "running"} for j in jobs.jobs.values()
        ):
            raise HTTPException(409, "Wait for machine/host jobs to finish before updating containers")
        if host_id in jobs._rebooting or target_id in jobs._rebooting:
            raise HTTPException(409, "Machine or its host is rebooting")
        if dockhand and target_id in dockhand.tasks:
            raise HTTPException(409, "A Dockhand check is running")
        return target

    @app.get("/api/dockhand/update-options")
    async def dockhand_update_options(target_id: str):
        await inventory.refresh()
        update_guard(target_id)
        if dockhand:
            await dockhand.refresh(force=True)
        status = dockhand.status.get(target_id) if dockhand else demo_dockhand.get(target_id)
        if status is None or status.stale or status.error or status.checking or status.check_error:
            raise HTTPException(409, "Dockhand reports unavailable; refresh/check before updating")
        return {
            "containers": [{**c.model_dump(mode="json"), "excluded_reason": excluded(c)} for c in status.containers]
        }

    @app.post("/api/dockhand/update", status_code=202)
    async def update_dockhand(req: DockhandUpdateRequest):
        await inventory.refresh()
        update_guard(req.target_id)
        status = dockhand.status.get(req.target_id) if dockhand else demo_dockhand.get(req.target_id)
        try:
            validate_selection(status, req.containers)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

        async def operation(on_line):
            await inventory.refresh(force=True)

            def guard():
                return update_guard(req.target_id, job.id)

            guard()
            if cfg.demo:
                selected = validate_selection(demo_dockhand[req.target_id], req.containers)
                ids = {r.container_id for r in selected}
                current = demo_dockhand[req.target_id]
                demo_dockhand[req.target_id] = current.model_copy(
                    update={
                        "containers": [
                            c.model_copy(
                                update={
                                    "status": "current",
                                    "image_update": False,
                                    "checked_at": None,
                                    "updated_at": datetime.now(UTC),
                                    "source": "fleetdeck_update",
                                    "check_issue": None,
                                }
                            )
                            if c.container_id in ids
                            else c
                            for c in current.containers
                        ]
                    }
                )
                on_line("stdout", "== Simulated Dockhand update; no manager was contacted")
            elif dockhand:
                await install(dockhand, req.target_id, req.containers, guard, on_line)
            else:
                raise ValueError("Dockhand unavailable")

        try:
            job = jobs.submit_dockhand_update(req.target_id, operation)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"job": _light(job), "simulated": cfg.demo}

    @app.put("/api/docker-settings")
    async def set_docker_settings(req: DockerSettingsRequest):
        await inventory.refresh()
        try:
            settings = DockerSettings.model_validate(req.model_dump(exclude={"target_id"}))
            jobs.set_docker_settings(req.target_id, settings)
        except KeyError:
            raise HTTPException(404, "unknown target") from None
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        return {"docker_settings": settings}

    @app.post("/api/docker/standalone-updates")
    async def set_standalone_update(req: StandaloneUpdateRequest):
        """Turn Fleetdeck updates on or off for one container that was not made with Compose."""
        try:
            settings = jobs.set_standalone_update(req.target_id, req.container, req.enabled)
        except KeyError:
            raise HTTPException(404, "unknown target") from None
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        return {"docker_settings": settings}

    @app.post("/api/actions")
    async def run_action(req: ActionRequest):
        if req.action == "rollback":
            raise HTTPException(400, "roll back from the upgrade job: POST /api/jobs/{id}/rollback")
        destination = None
        if req.destination and req.action == "backup":
            try:
                destination = check_destination(req.destination)
            except ValueError as e:
                raise HTTPException(400, str(e)) from None
        await inventory.refresh()
        submitted, rejected = [], {}
        for tid in req.target_ids:
            try:
                submitted.append(
                    _light(
                        jobs.submit(
                            tid, req.action, req.reboot_if_required, snapshot_first=req.snapshot_first,
                            destination=destination, stack=req.stack, prune=req.prune,
                        )
                    )
                )  # fmt: skip
            except KeyError:
                rejected[tid] = "unknown target"
            except ValueError as e:
                rejected[tid] = str(e)
        return {"jobs": submitted, "rejected": rejected}

    @app.post("/api/targets/{target_id}/scan", status_code=202)
    async def scan_images(target_id: str):
        """Scan the images of this machine's Docker stacks with Trivy (here, not on the machine), in the background.
        Uses the stacks the last Docker check found; poll /api/targets for ``scanning`` and each stack's ``vulns``."""
        if vulns is None:
            raise HTTPException(400, "image scanning is off: set security.scan_images: true")
        await inventory.refresh()
        if target_id not in inventory.targets:
            raise HTTPException(404, "unknown target")
        if not jobs.stacks.get(target_id):
            raise HTTPException(400, "run a Docker check on this machine first")
        if vulns.running:
            raise HTTPException(409, "a scan is already running")
        task = asyncio.create_task(vulns.scan_run([target_id]))
        background.add(task)
        task.add_done_callback(background.discard)
        return {"started": True}

    @app.put("/api/backup-places")
    async def set_backup_place(req: BackupPlaceRequest):
        """Remember the folder a host's Back up button uses (None: back to the default place)."""
        await inventory.refresh()
        if req.target_id not in inventory.targets:
            raise HTTPException(404, "unknown target")
        try:
            path = check_destination(req.path) if req.path else None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        jobs.set_backup_place(req.target_id, path)
        return {"backup_places": jobs.backup_places}

    @app.put("/api/update-command")
    async def set_update_command(req: UpdateCommandRequest, request: Request):
        """Set a machine's own update command (e.g. omv-upgrade), or remove it. It runs as root, so this asks for
        the password again, works only from the console's networks (console.allow_from), and is logged."""
        if (why := network_problem(request, cfg.console.allow_from, cfg.trusted_proxies)) is not None:
            raise HTTPException(403, f"update commands can't be changed from here: {why}")
        ip = client_ip(request)
        if (left := throttle.blocked_for(ip)) > 0:
            raise HTTPException(429, f"too many failed attempts, try again in {int(left) + 1} s")
        user = cfg.auth.username if cfg.auth else "demo"
        if not await asyncio.to_thread(password_ok, cfg.auth, req.password):
            throttle.failed(ip)  # not the password: CodeQL flags hashing it, and the audit row counts each try
            _audit(store, {"kind": "update-command-failed", "user": user, "ip": ip, "target": req.target_id})
            raise HTTPException(403, "Wrong password.")
        throttle.succeeded(ip)
        await inventory.refresh()
        if req.target_id not in inventory.targets:
            raise HTTPException(404, "unknown target")
        target = inventory.targets[req.target_id][0]
        if target.update_command:
            raise HTTPException(400, f"{target.name}: its update command is set in the config file; change it there")
        try:
            command = check_update_command(req.command) if req.command and req.command.strip() else None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        before = jobs.update_commands.get(target.id)
        jobs.set_update_command(target.id, command)
        row = {"kind": "update-command", "user": user, "ip": ip, "target": target.id, "machine": target.name}
        _audit(store, {**row, "command": command, "before": before})
        what = f"set to: {command}" if command else "removed (back to the built-in OS upgrade)"
        log.warning("%s changed the update command of %s from %s: %s", user, target.name, ip, what)
        if command != before:
            # Another way to run commands as root on the machine: worth telling about, like the console does.
            task = asyncio.create_task(
                notifier.send(f"Update command changed on {target.name}", f"{user} ({ip}) {what}")
            )
            background.add(task)
            task.add_done_callback(background.discard)
        return {"update_command": command}

    # Services-only sources (a NAS): kept apart from the inventory, so no check, update or backup can reach them.
    sources = SourceCache(cfg.services.sources)
    app.state.sources = sources
    if cfg.demo and not cfg.has_real_targets and not cfg.services.sources:
        demo_source(sources)
    added: dict[str, StaticServiceLink] = {}
    if store is not None:
        for link_id, data in store.load_service_links().items():
            try:
                added[link_id] = StaticServiceLink.model_validate_json(data)
            except ValueError:
                continue

    def catalogue_view() -> ServicesView:
        targets = {tid: target for tid, (target, _) in inventory.targets.items()} | sources.targets
        stacks = {**jobs.stacks, **sources.stacks}
        return build_services(
            targets,
            stacks,
            cfg.services,
            jobs.hidden_services,
            added=added,
            checks=jobs.checks,
            sources=sources.status_models(),
            categories=jobs.service_categories,
            urls=jobs.service_urls,
        )

    # Opt-in, display-only URL probes for the cards above. Reads config through a callback because saving the
    # Settings form replaces ``cfg.services``.
    availability = AvailabilityMonitor(lambda: cfg.services.availability, catalogue_view, store)
    app.state.availability = availability

    def services_view() -> ServicesView:
        view = catalogue_view()
        for entry in view.services:
            entry.availability = availability.summary_for(entry)
        return view

    @app.get("/api/services")
    async def list_services(response: Response):
        """Read-only catalogue from the last Docker scan plus manual links; no machine is contacted."""
        response.headers["Cache-Control"] = "no-store"
        return services_view()

    @app.get("/api/services/availability")
    async def service_availability(response: Response, service_id: str = Query(..., min_length=1, max_length=512)):
        """Availability history for one card (opt-in with services.availability.enabled; display-only)."""
        response.headers["Cache-Control"] = "no-store"
        sid = service_id.strip()
        if not SERVICE_ID.fullmatch(sid):
            raise HTTPException(400, "invalid service id")
        entry = next((item for item in services_view().services if item.id == sid), None)
        if entry is None:
            raise HTTPException(404, "unknown service")
        return availability.detail_for(entry)

    icon_dir = (Path(cfg.state_file).parent if cfg.state_file else paths.config.parent) / "icons"
    icons = IconCache(icon_dir, enabled=cfg.services.icons)

    @app.get("/api/icons/{slug}")
    async def service_icon(slug: str):
        """An app icon for a service tile, cached in the data folder (see icons.py). 404: show the letter."""
        if not valid_slug(slug):
            raise HTTPException(404, "no icon")
        found = await icons.get(slug)
        if found is None:
            raise HTTPException(404, "no icon")
        path, media = found
        headers = {
            "Cache-Control": "private, max-age=604800",
            # Opened directly, an SVG is a document: no scripts, no requests.
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        }
        return FileResponse(path, media_type=media, headers=headers)

    @app.post("/api/services/scan")
    async def scan_services(force: bool = False):
        """Read the containers of the services-only sources (read-only listing). Rate limited per source."""
        await sources.scan(force=force)
        return services_view()

    @app.post("/api/services/links")
    async def add_service_link(req: StaticServiceLink):
        """Add a link card by hand (a router, a NAS page). Only stored here; nothing contacts the address."""
        if safe_url(req.url) is None:
            raise HTTPException(400, "That is not a usable http(s) address.")
        if len(added) >= 200:
            raise HTTPException(400, "There are too many added links; remove one first.")
        link_id = secrets.token_hex(6)
        link = req.model_copy(update={"url": safe_url(req.url), "name": req.name.strip()})
        added[link_id] = link
        if store is not None:
            store.save_service_link(link_id, link.model_dump_json())
        return services_view()

    @app.delete("/api/services/links/{link_id}")
    async def remove_service_link(link_id: str):
        if link_id not in added:
            raise HTTPException(404, "unknown link")
        del added[link_id]
        jobs.set_hidden_services([f"manual|{link_id}"], False)
        jobs.set_service_categories([f"manual|{link_id}"], "")
        if store is not None:
            store.delete_service_link(link_id)
        return services_view()

    @app.post("/api/services/hidden")
    async def set_hidden_services(req: HideServicesRequest):
        """Hide services from the Services tab, or show them again. Never affects checks or updates."""
        ids = list(dict.fromkeys(req.service_ids))
        if any(not SERVICE_ID.fullmatch(sid) for sid in ids):
            raise HTTPException(400, "invalid service id")
        if req.hidden:
            known = {entry.id for entry in services_view().services}
            unknown = [sid for sid in ids if sid not in known]
            if unknown:
                raise HTTPException(404, f"unknown service: {', '.join(unknown[:5])}")
        jobs.set_hidden_services(ids, req.hidden)
        return {"hidden": sorted(jobs.hidden_services)}

    @app.post("/api/services/category")
    async def move_services(req: MoveServicesRequest):
        """Move cards to another group on the Services tab. Stored here; labels and config.yaml are untouched."""
        ids = list(dict.fromkeys(req.service_ids))
        if any(not SERVICE_ID.fullmatch(sid) for sid in ids):
            raise HTTPException(400, "invalid service id")
        category = req.category.strip()
        if category and not SERVICE_CATEGORY.fullmatch(category):
            raise HTTPException(400, "that is not a usable group name")
        if category:
            known = {entry.id for entry in services_view().services}
            unknown = [sid for sid in ids if sid not in known]
            if unknown:
                raise HTTPException(404, f"unknown service: {', '.join(unknown[:5])}")
        jobs.set_service_categories(ids, category)
        return services_view()

    @app.post("/api/services/url")
    async def set_service_url(req: SetServiceUrlRequest):
        """Set the URL a card opens (an empty url clears it). Stored here; the machine is untouched."""
        sid = req.service_id.strip()
        if not SERVICE_ID.fullmatch(sid):
            raise HTTPException(400, "invalid service id")
        if sid not in {entry.id for entry in services_view().services}:
            raise HTTPException(404, "unknown service")
        url = req.url.strip()
        if url:
            clean = safe_url(url)
            if clean is None:
                raise HTTPException(400, "That is not a usable http(s) address.")
            url = clean
        jobs.set_service_url(sid, url)
        return services_view()

    @app.post("/api/hidden")
    async def set_hidden(req: HideRequest):
        """Hide machines from the dashboard (and from scheduled checks), or show them again."""
        ids = list(dict.fromkeys(req.target_ids))
        if req.hidden:
            await inventory.refresh()
            unknown = [t for t in ids if t not in inventory.targets]
            if unknown:
                raise HTTPException(404, f"unknown target: {', '.join(unknown)}")
        jobs.set_hidden(ids, req.hidden)
        return {"hidden": sorted(jobs.hidden)}

    @app.post("/api/monitor-only")
    async def set_monitor_only(req: MonitorOnlyRequest):
        """Only monitor machines (checks and reports, no updates), or allow updates again. Machines set to
        monitor-only in the config stay that way."""
        ids = list(dict.fromkeys(req.target_ids))
        await inventory.refresh()
        unknown = [t for t in ids if t not in inventory.targets]
        if req.monitor_only and unknown:
            raise HTTPException(404, f"unknown target: {', '.join(unknown)}")
        in_config = [
            inventory.targets[t][0].name for t in ids if t not in unknown and inventory.targets[t][0].monitor_only
        ]
        if not req.monitor_only and in_config:
            raise HTTPException(400, f"set to monitor only in the config file: {', '.join(in_config)}")
        jobs.set_monitor_only(ids, req.monitor_only)
        return {"monitor_only": sorted(jobs.monitor_only_ids)}

    @app.get("/api/targets/{target_id}/restore-test")
    async def restore_test_preview(target_id: str, storage: str | None = Query(None, max_length=100)):
        """What a test restore of this Proxmox guest would do. Read-only: nothing is restored or started."""
        await inventory.refresh()
        previewer = inventory.restore_previews.get(target_id)
        if previewer is None:
            raise HTTPException(404, "restore test is only available for Proxmox guests")
        return await previewer.preview(storage)

    @app.post("/api/targets/{target_id}/restore-test", status_code=202)
    async def restore_test_run(target_id: str, req: RestoreTestRequest):
        """Restore a copy of the guest's newest backup, boot it, check it and delete the copy."""
        await inventory.refresh()
        try:
            job = await jobs.submit_restore_test(target_id, req.storage)
        except KeyError:
            raise HTTPException(404, "unknown target") from None
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        return {"job": _light(job)}

    @app.get("/api/jobs")
    async def list_jobs(limit: int = Query(50, ge=1, le=500)):
        return [_light(j) for j in list(jobs.jobs.values())[-limit:][::-1]]

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: str, since: int = Query(0, ge=0)):
        job = jobs.jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        data = job.model_dump(mode="json")
        data["log"] = job.log[since:]
        data["log_offset"] = since
        return data

    @app.get("/api/report")
    async def error_report():
        """Everything that is failing, as a text file to attach when asking for help."""
        name = f"fleetdeck-errors-{datetime.now(UTC):%Y%m%d-%H%M}.txt"
        return PlainTextResponse(
            build_report(cfg, inventory, jobs), headers={"Content-Disposition": f'attachment; filename="{name}"'}
        )

    @app.get("/api/schedule")
    async def schedule():
        return {
            "check_every": scheduler.interval,
            "check_docker": scheduler.check_docker,
            "next_run": scheduler.next_run,
            "last_run": scheduler.last_run,
            "last_notified": scheduler.last_notified,
            "notify_targets": len(cfg.notify),
        }

    @app.post("/api/notify/test")
    async def notify_test():
        if not notifier.targets:
            raise HTTPException(400, "No notification targets are set up. Add one in Settings, Notifications.")
        errors = await notifier.send("Fleetdeck test", "Notifications from your homelab dashboard work.")
        return {"sent": len(cfg.notify) - len(errors), "errors": errors}

    @app.post("/api/jobs/{job_id}/rollback")
    async def rollback(job_id: str):
        """Restore the snapshot an upgrade job took before it ran."""
        job = jobs.jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        if job.action != "upgrade" or not job.snapshot:
            raise HTTPException(400, "this job took no snapshot")
        await inventory.refresh()
        snaps = inventory.snapshots.get(job.target_id)
        if snaps is not None:
            try:
                exists = job.snapshot in await snaps.list_ours()
            except Exception:  # noqa: BLE001 - let the job itself report what is wrong
                exists = True
            if not exists:
                raise HTTPException(
                    400,
                    f"snapshot {job.snapshot} no longer exists (only the newest {cfg.snapshot_keep} are kept); "
                    "roll back to an older one in Proxmox or Incus",
                )
        try:
            return _light(jobs.submit(job.target_id, "rollback", snapshot=job.snapshot))
        except KeyError:
            raise HTTPException(404, "target no longer exists") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    def busy() -> list[str]:
        names = {j.target_name for j in jobs.jobs.values() if j.status in ("queued", "running")}
        if dockhand is not None and any(not task.done() for task in dockhand.tasks.values()):
            names.add("Dockhand container checks")
        return sorted(names)

    restart = _when_idle(restart, busy) if restart is not None else None
    if cfg.console.enabled:
        # Off unless the server config says so, and never without a login (a demo without real machines excepted).
        if locked or setup_token is not None and cfg.has_real_targets:
            log.warning("The command console stays off until setup is finished.")
        elif cfg.auth is None and (cfg.has_real_targets or not cfg.demo):
            log.warning("console.enabled is set but there is no `auth:` login, so the command console stays off.")
        else:
            console = Console(cfg.console, cfg.auth, store, notifier.send)
            app.state.console = console
            # Its own lockout: the login's is reset by every request that carries the right password.
            add_console_routes(app, cfg, console, inventory, LoginThrottle())
            log.warning("The command console is ON: users who unlock it can run commands as root on your machines.")
    add_setup_routes(app, cfg, paths, restart, setup_token is not None, busy)
    add_backup_routes(app, cfg, paths, store, restart, busy, first_run=setup_token is not None)

    @app.get("/")
    async def index():
        # Revalidate the shell too: it names the versioned scripts and styles. A cached copy after an
        # update can otherwise keep an old page pointing at an old settings.js or services.js.
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/static", _RevalidatedStatic(directory=STATIC), name="static")
    return app


class _RevalidatedStatic(StaticFiles):
    """Static files the browser re-checks (cheap 304 via ETag) on every load.

    Without a Cache-Control header browsers cache app.js heuristically, so after an update a page can keep
    running the old script (e.g. without the "blocked" buttons) until a hard refresh.
    """

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def _when_idle(restart: Callable[[], None], busy: Callable[[], list[str]]) -> Callable[[], None]:
    """``restart``, held back while jobs run (one may start between a request and its restart)."""

    def go() -> None:
        if names := busy():
            log.info("Restart waits for the running jobs to finish: %s", ", ".join(names))
            asyncio.get_running_loop().call_later(2, go)
        else:
            restart()

    return go


async def _keep_tunnels(tunnels: TunnelManager, wanted: dict) -> None:
    while True:
        await asyncio.sleep(30)
        await asyncio.to_thread(tunnels.sync, wanted)


def _published_port() -> str:
    """The port people open the dashboard on: the host side of the Docker mapping, when known."""
    return os.environ.get("FLEETDECK_PORT") or os.environ.get("PORT", "8080")


def _open_store(path: str | None) -> Store | None:
    if not path:
        log.info("No state_file configured: check results and job history are kept in memory only.")
        return None
    try:
        return Store(path)
    except Exception:  # noqa: BLE001 - a bad volume shouldn't stop the dashboard from starting
        log.exception("Could not open state file %s; keeping state in memory only.", path)
        return None


def _audit(store: Store | None, row: dict) -> None:
    """Into the console's audit log (shown under Run command when the console is on)."""
    if store is None:
        return
    at = datetime.now(UTC).isoformat(timespec="seconds")
    try:
        store.add_console_log(at, json.dumps({**row, "at": at}))
    except Exception:  # noqa: BLE001 - the change itself is logged to the app log too
        log.exception("could not write the audit log")


def _light(job: Job | None) -> Job | None:
    return job.model_copy(update={"log": []}) if job else None
