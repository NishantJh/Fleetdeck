from __future__ import annotations

import re
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, computed_field, field_validator

Platform = Literal["proxmox", "incus", "ssh", "demo"]
Kind = Literal["host", "lxc", "vm", "container"]


class BackupInfo(BaseModel):
    """Newest backup of one machine: Proxmox vzdump/PBS, Incus snapshots/exports, or a host's own check."""

    last: datetime | None = None
    storage: str | None = None  # where the newest backup is
    count: int = 0
    # No backup, or the newest is older than the configured maximum age.
    stale: bool = False
    # Whether a scheduled backup job covers this guest (None when unknown).
    in_job: bool | None = None
    # Verification state of the newest backup on PBS (None when not verified / not PBS).
    verified: bool | None = None
    # Why backups couldn't be read, e.g. missing permissions. With not_set_up: how to set it up.
    note: str | None = None
    # Nothing tells the dashboard where this machine's backups are.
    not_set_up: bool = False


class Target(BaseModel):
    """Something whose OS can be updated."""

    id: str
    name: str
    platform: Platform
    source: str  # name of the configured Proxmox/Incus/host entry
    kind: Kind
    parent: str | None = None  # host this guest runs on
    # Set in the config: runs instead of the built-in OS upgrade (see JobManager.update_command).
    update_command: str | None = None
    # Browser-reachable hostname or IP, for links to services by published port. None: only proxy links.
    address: str | None = Field(None, max_length=253)
    status: str = "running"
    updatable: bool = True
    # Can be checked but not upgraded from here (e.g. a Proxmox node without SSH settings).
    check_only: bool = False
    note: str | None = None
    backup: BackupInfo | None = None
    # Why this target must not be rebooted from here (e.g. the node that runs this dashboard).
    no_reboot: str | None = None
    # A Proxmox/Incus guest that can be snapshotted and rolled back.
    can_snapshot: bool = False
    # A stopped, unprotected Proxmox guest; starting does not require guest execution.
    can_start: bool = False
    # A Proxmox guest the Restore test preview works on (see restore_test.py).
    can_restore_test: bool = False
    # A host the "Back up" button works on (see backup_runs.py).
    can_backup: bool = False
    # Set monitor-only in the config: checked as usual, never updated from here (see JobManager.monitor_only).
    monitor_only: bool = False


class Package(BaseModel):
    name: str
    available: str
    current: str | None = None
    # Comes from a security repository (apt only: e.g. bookworm-security, jammy-security).
    security: bool = False
    # Ubuntu apt has deferred this package for this machine while a phased rollout is in progress.
    phased: bool = False
    # The package is not itself phased, but apt can upgrade it only when related phased packages are included.
    phased_dependency: bool = False


class SuccessfulCheck(BaseModel):
    """Historical context only; never used to authorize an upgrade or reboot."""

    packages: list[Package] = Field(default_factory=list)
    reboot_required: bool | None = None
    checked_at: datetime


class CheckResult(BaseModel):
    package_manager: str | None = None
    os: str | None = None
    packages: list[Package] = Field(default_factory=list)
    reboot_required: bool | None = None
    checked_at: datetime
    error: str | None = None
    last_successful: SuccessfulCheck | None = None
    # Extra context to show next to the result, e.g. which repositories were used.
    notes: list[str] = Field(default_factory=list)
    # The dashboard's own container runs on this machine (see updates.self_script).
    runs_dashboard: bool = False
    # Installed by the Proxmox VE Helper-Scripts (community-scripts): the app's name, e.g. "plex".
    community_script: str | None = None
    # Discovered without calling the daemon or downloading any images. None: not discovered yet.
    docker_installed: bool | None = None


class DockerSettings(BaseModel):
    """Per-target Docker policy; OS update permissions are independent."""

    mode: Literal["managed", "monitor", "external", "disabled"] = "managed"
    manager_name: str = Field("External manager", min_length=1, max_length=80)
    manager_url: str | None = Field(None, max_length=2048)
    # Which known external manager runs the containers (see docker_management.EXTERNAL_MANAGERS);
    # None with mode "external" means a plain link to some other tool.
    manager: str | None = Field(None, pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    # Whose Docker Fleetdeck uses: "" finds it by itself (root's, else a user's rootless Docker, see
    # stacks.docker_as_owner), "root" is the system Docker only, a user name is that user's rootless Docker.
    docker_user: str = Field("", pattern=r"^([a-z_][a-z0-9_-]{0,31})?$")
    # Containers made without Compose that Fleetdeck may update (by container name). Off per container until
    # chosen: an update rebuilds the container from its settings (see recreate.py).
    standalone_updates: list[str] = Field(default_factory=list, max_length=500)

    @field_validator("standalone_updates")
    @classmethod
    def _standalone_updates(cls, value: list[str]) -> list[str]:
        names = sorted({v for v in value if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", v)})
        return names

    @field_validator("manager_name")
    @classmethod
    def _manager_name(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(c) < 32 for c in value):
            raise ValueError("manager name must be non-empty text")
        return value

    @field_validator("manager_url")
    @classmethod
    def _manager_url(cls, value: str | None) -> str | None:
        if not value:
            return None
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
            raise ValueError("manager URL must be an http(s) address without embedded credentials")
        if any(ord(c) < 33 for c in value):
            raise ValueError("manager URL must not contain spaces or control characters")
        return value


class ExecResult(BaseModel):
    rc: int
    stdout: str = ""
    stderr: str = ""


class PortMapping(BaseModel):
    """One published or exposed port of a container."""

    host_ip: str = Field("", max_length=64)
    host_port: int | None = Field(None, ge=1, le=65535)
    container_port: int = Field(0, ge=0, le=65535)
    protocol: str = Field("tcp", max_length=8)


class NetworkAddress(BaseModel):
    """A Docker network a container is attached to, with the driver that decides whether its IP is reachable."""

    name: str = Field(max_length=128)
    ip: str = Field("", max_length=64)
    driver: str = Field("", max_length=32)


class ProxyRoute(BaseModel):
    """A public route to a service, as a proxy's labels, Caddyfile or admin API describe it."""

    kind: Literal["caddy", "traefik", "nginx"] = "caddy"
    host: str = Field(max_length=253)
    path: str = Field("/", max_length=256)
    tls: bool = True
    # The proxy's upstream as written (e.g. 172.18.0.5:80 or app:3000); used to match a discovered
    # Caddy/Caddyfile route to the service that runs there. Never rendered as a link.
    upstream: str = Field("", max_length=256)


class StackService(BaseModel):
    """One service of a Docker Compose stack, as its container runs now."""

    name: str
    image: str
    status: str  # the container's state: running, exited, restarting...
    # A newer image for this tag is already on the machine (pulled by a check), but the container
    # was made from an older one.
    outdated: bool = False
    # What the comparison used, shown in the details so a mismatch can be diagnosed: the ID of the image
    # the container was made from, and the ID the tag points at on the machine now ("" if unknown).
    image_id: str = ""
    tag_id: str = ""
    # containerd image store only: the platform manifest the container was made from.
    manifest_id: str = ""
    platform: str = ""  # os/arch[/variant] of the local image, for the registry comparison
    # The tag's registry digests (repo@sha256:...). Empty for an image built on the machine.
    repo_digests: list[str] = Field(default_factory=list)
    # What the registry digest check (registry.py) found: "current", "update" or "unknown" ("" when it did not run,
    # as after a pull-based check), and why when unknown.
    registry: str = ""
    registry_note: str = ""
    # Container identity and networking, for the services catalogue (see services.py). Only host ports and
    # macvlan/ipvlan IPs become links; bridge/overlay IPs are for matching a proxy's upstream only.
    container_id: str = Field("", max_length=64)
    # Whose Docker runs it ("" = the automatic choice), set by the scan; containers made without Compose have no
    # Stack to carry it.
    docker_user: str = Field("", max_length=32)
    container_name: str = Field("", max_length=128)
    network_mode: str = Field("", max_length=64)
    ports: list[PortMapping] = Field(default_factory=list)
    exposed_ports: list[int] = Field(default_factory=list)
    networks: list[NetworkAddress] = Field(default_factory=list)
    # Routes from the service's labels, already parsed and validated (never raw label text).
    proxy: list[ProxyRoute] = Field(default_factory=list)
    # Validated fleetdeck.url values, in the order the labels give them.
    explicit_urls: list[str] = Field(default_factory=list)
    # Unraid's net.unraid.docker.webui URL: a direct IP link, shown after configured/proxy links, never first.
    webui_url: str = Field("", max_length=2048)
    # fleetdeck.ui, when set: True shows the service, False hides it even if it looks like a UI.
    ui: bool | None = None
    # fleetdeck.category, when set and valid.
    category: str = Field("", max_length=40)
    # fleetdeck.description, when set: a one-line description for the card.
    description: str = Field("", max_length=160)
    # A name or icon from a label (homepage.name / homepage.icon), when set and valid.
    display_name: str = Field("", max_length=128)
    icon: str = Field("", max_length=64)


class Stack(BaseModel):
    """A Docker Compose project found on a machine through its containers' compose labels."""

    name: str
    # Whose Docker runs it: "" for the system Docker (root), else the user of a rootless Docker.
    docker_user: str = ""
    working_dir: str = ""
    config_files: list[str] = Field(default_factory=list)
    services: list[StackService] = Field(default_factory=list)
    # The stack that holds this dashboard's own container: never updated from here.
    is_dashboard: bool = False
    # The last pull of this stack's images failed (private registry, no network, a typo in a tag).
    error: str | None = None

    @property
    def running(self) -> list[StackService]:
        return [s for s in self.services if s.status in ("running", "restarting")]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def state(self) -> str:
        n = len(self.running)
        return "stopped" if n == 0 else "running" if n == len(self.services) else "partial"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def update_available(self) -> bool:
        return any(s.outdated for s in self.running)


class StacksResult(BaseModel):
    """What the last Docker check found on a machine."""

    # "yes", "none" (Docker is not installed) or "down" (Docker did not answer this account).
    docker: str = "yes"
    # "v2" (docker compose), "v1" (docker-compose) or "none".
    compose: str = "none"
    docker_version: str | None = Field(default=None, max_length=64)
    stacks: list[Stack] = Field(default_factory=list)
    # Containers that Docker runs without a Compose project. Shown in the services catalogue, never updated.
    standalone: list[StackService] = Field(default_factory=list)
    # Routes read from a Caddyfile or Caddy's admin API. Matched to services by upstream; never rendered raw.
    routes: list[ProxyRoute] = Field(default_factory=list)
    # The machine's own name and default-route address, from the scan. Used for published-port links so
    # they do not fall back to a container-only name.
    host_name: str = Field("", max_length=253)
    host_address: str = Field("", max_length=64)
    # The machine's other names and addresses (FQDN, every IPv4 interface). Only used to match a proxy's
    # upstream to this machine (see services._routes_for); never rendered as a link.
    host_addresses: list[str] = Field(default_factory=list)
    checked_at: datetime
    error: str | None = None


ServiceLinkKind = Literal["explicit", "caddy", "traefik", "nginx", "port", "host", "macvlan", "static"]


class ServiceLink(BaseModel):
    """One URL for a service, with where it came from (shown in the UI)."""

    url: str
    kind: ServiceLinkKind
    label: str = ""


AvailabilityState = Literal["up", "down", "unknown", "unreachable"]


class ProbeSample(BaseModel):
    """One availability probe of a service URL. Display-only: never used for alerts or update decisions."""

    checked_at: datetime
    ok: bool
    status_code: int | None = None
    error: str | None = None
    latency_ms: int | None = None


class ServiceAvailability(BaseModel):
    """Compact availability summary shown on a Services card (when services.availability is on)."""

    url: str
    state: AvailabilityState = "unknown"
    # Percent 0-100 over the last 24 hours (raw samples) and 7 days (hourly rollups); None: no samples yet.
    uptime_24h: float | None = None
    uptime_7d: float | None = None
    samples_24h: int = 0
    samples_7d: int = 0
    last_checked_at: datetime | None = None


class AvailabilityBucket(BaseModel):
    """One hour of probe results for the availability dialog."""

    start: datetime
    up: int = 0
    total: int = 0

    @computed_field
    @property
    def state(self) -> Literal["empty", "up", "down", "partial"]:
        if self.total <= 0:
            return "empty"
        if self.up >= self.total:
            return "up"
        if self.up <= 0:
            return "down"
        return "partial"


class ServiceAvailabilityDetail(BaseModel):
    """Full availability history for one Services card: 24 hourly buckets plus 24 h / 7 d totals."""

    service_id: str
    name: str
    url: str = ""
    enabled: bool = False
    state: AvailabilityState = "unknown"
    uptime_24h: float | None = None
    uptime_7d: float | None = None
    samples_24h: int = 0
    samples_7d: int = 0
    last_checked_at: datetime | None = None
    last_status_code: int | None = None
    last_error: str | None = None
    last_latency_ms: int | None = None
    # First retained sample or hourly rollup for this (service, url); URL changes start a new history.
    since: datetime | None = None
    interval: int = 300
    timeout: float = 5.0
    keep_days: int = 30
    buckets: list[AvailabilityBucket] = Field(default_factory=list)


class ServiceEntry(BaseModel):
    """One card in the Services tab, derived from the last Docker scan or from services.links."""

    id: str
    target_id: str
    machine: str
    stack: str | None = None
    name: str
    image: str = ""
    state: str = ""
    category: str = "Other"
    # One line under the name (fleetdeck.description or services.descriptions); empty: machine/stack.
    description: str = ""
    # A URL set from the Services tab's edit mode (stored in the dashboard's database); empty: automatic.
    configured_url: str = ""
    links: list[ServiceLink] = Field(default_factory=list)
    # Looks like something with a web UI (proxy route, explicit URL, known app, or a web port).
    ui: bool = True
    hidden: bool = False
    updated_at: datetime | None = None
    # From a services-only source (a NAS): listed for its links, never part of updates or monitoring.
    link_only: bool = False
    # Added on the dashboard's Add link form: can be removed there.
    manual: bool = False
    # A newer image is known for this container (from the last container check).
    update: bool = False
    # Icon slug in the dashboard-icons set, e.g. "plex"; "" shows the letter.
    icon: str = ""
    # Opt-in probe history summary (None: services.availability is off or the card has no link to probe).
    availability: ServiceAvailability | None = None


class SourceStatus(BaseModel):
    """The last scan of one services-only source."""

    name: str
    scanned: bool = False
    error: str | None = None
    checked_at: datetime | None = None


class ServicesView(BaseModel):
    """What the Services tab shows. Read-only; built from cached scan results."""

    generated_at: datetime
    enabled: bool = True
    services: list[ServiceEntry] = Field(default_factory=list)
    hidden: int = 0
    checked_at: datetime | None = None
    sources: list[SourceStatus] = Field(default_factory=list)


JobAction = Literal[
    "start",
    "check",
    "upgrade",
    "reboot",
    "rollback",
    "backup",
    "stacks",
    "stack-update",
    "dockhand-update",
    "restore-test",
]
JobStatus = Literal["queued", "running", "succeeded", "failed"]


class RestoreTestState(BaseModel):
    """Where a restore test is and how it ended (see restore_run.py)."""

    storage: str
    step: str = "prepare"  # prepare, restore, isolate, boot, check, cleanup
    copy_id: int | None = None
    failed_step: str | None = None
    result: str | None = None  # pass, partial, fail
    result_note: str | None = None
    cleanup: str | None = None  # done, failed
    cleanup_note: str | None = None


class Job(BaseModel):
    id: str
    target_id: str
    target_name: str
    action: JobAction
    # Upgrade only: reboot afterwards if the upgrade left a reboot pending.
    reboot_if_required: bool = False
    # Upgrade only: install just the packages from a security repository (see updates.SECURITY_UPGRADE_SCRIPT).
    security_only: bool = False
    # Upgrade only: the machine's own update command, run instead of the built-in OS upgrade.
    update_command: str | None = None
    # Upgrade: take a snapshot first (guests only). Upgrade/rollback: the snapshot taken / restored.
    snapshot_first: bool = False
    snapshot: str | None = None
    # Backup only: the folder the user asked for this time (None: the default place).
    destination: str | None = None
    # Stack update only: the Compose project to update, and whether to delete unused old images after.
    stack: str | None = None
    prune: bool = False
    test: RestoreTestState | None = None
    status: JobStatus = "queued"
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    log: list[str] = Field(default_factory=list)
    error: str | None = None
    # While an upgrade runs detached on the target (see detached.py): its folder there, and how many
    # bytes of its log are already in ``log``.
    remote: str | None = None
    remote_offset: int = 0
    # True while ``remote`` is a helper-script app update, not the OS upgrade, so a resume picks the right step.
    app_update: bool = False
    # True once the helper-script app update has run, so a resume of the OS upgrade after it doesn't run it again.
    app_updated: bool = False
    # While waiting for a reboot to finish: the boot id from before it.
    reboot_from: str | None = None

    @property
    def resumable(self) -> bool:
        """Still running and can be picked up again after the dashboard restarts."""
        return self.status == "running" and (self.remote is not None or self.reboot_from is not None)
