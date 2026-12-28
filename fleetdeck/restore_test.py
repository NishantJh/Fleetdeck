"""Restore test, the check before a run: what a test restore of a Proxmox guest would do.

The run itself is in restore_run.py.

Read-only. Only GET calls to the Proxmox API, no SSH, no job, nothing is written or started. The pure
functions come first: they turn a backup's guest config into the "safe copy" config (a safe list; every
other line is dropped and shown with a reason) and decide if the test could run. The class at the bottom
gathers the inputs from Proxmox.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from urllib.parse import quote

import httpx
from pydantic import BaseModel

GIB = 1024**3
FREE_AFTER = 0.10  # share of the storage that must still be free after the copy is restored
RAM_HEADROOM = 2 * GIB  # memory the node must still have spare on top of what the copy needs
LXC_COPY_RAM_MB = 1024  # a container copy gets at most this much RAM and no swap, so a test can never grow past it
NO_PRIVS = (
    "Proxmox would not let Fleetdeck read the backup's config: the API token needs VM.Backup and "
    "Datastore.AllocateSpace. Open Setup and press Connect on this machine again to update its permissions"
)

# Lines that are copied as they are. Everything else is dropped.
SAFE_KEYS = {
    "lxc": ("cores", "memory", "swap", "ostype", "arch", "features", "unprivileged"),
    "qemu": ("cores", "sockets", "memory", "ostype", "boot", "bios", "cpu", "machine", "scsihw", "agent"),
}
_DISK_KEY = {
    "lxc": re.compile(r"^(rootfs|mp\d+)$"),
    "qemu": re.compile(r"^((scsi|virtio|sata|ide)\d+|efidisk0|tpmstate0)$"),
}
_REASONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(net\d+)$"), "the copy has no network card"),
    (re.compile(r"^(hostname|name)$"), "the copy gets its own test name"),
    (re.compile(r"^(onboot|startup)$"), "the copy never starts by itself"),
    (
        re.compile(r"^(description|ci\w+|sshkeys|ipconfig\d+|nameserver|searchdomain)$"),
        "text and login settings are not copied",
    ),
    (
        re.compile(r"^(usb\d+|hostpci\d+|dev\d+|serial\d+|parallel\d+|audio\d+|lxc\..*)$"),
        "host hardware and raw LXC lines are not copied",
    ),
    (re.compile(r"^(hookscript)$"), "hook scripts are not copied"),
    (re.compile(r"^(tags|digest|meta|vmgenid|smbios1|lock|protection)$"), "belongs to the live guest"),
)


class Dropped(BaseModel):
    key: str
    reason: str


class Disk(BaseModel):
    key: str
    storage: str
    size_bytes: int | None
    mount: str | None = None  # container mount point


class StorageChoice(BaseModel):
    name: str
    free_bytes: int
    total_bytes: int
    fits: bool
    reason: str | None = None


class BackupSummary(BaseModel):
    when: datetime
    storage: str
    size_bytes: int | None = None
    verified: bool | None = None


class RestorePreview(BaseModel):
    name: str
    kind: str  # "lxc" or "qemu"
    can_run: bool
    blockers: list[str]
    cant_tell: list[str]
    notes: list[str]
    backup: BackupSummary | None = None
    kept: dict[str, str] = {}
    dropped: list[Dropped] = []
    disks: list[Disk] = []
    disk_total_bytes: int = 0
    memory_bytes: int = 0
    storages: list[StorageChoice] = []
    storage: str | None = None


@dataclass
class BackupRef:
    """The newest backup of one guest: where it is and what it is."""

    when: datetime
    storage: str
    volid: str
    node: str | None = None  # node that lists it; None for shared storage, readable from any node
    size: int | None = None
    verified: bool | None = None


@dataclass
class SafeConfig:
    kept: dict[str, str]
    dropped: list[Dropped]
    disks: list[Disk]
    privileged: bool = False
    has_agent: bool = False
    memory_mb: int = 512
    memory_capped_from_mb: int | None = None


@dataclass
class RestorePlan:
    """What a run needs, beyond what the preview shows. Stays on the server."""

    preview: RestorePreview
    vmid: int
    name: str
    kind: str
    volid: str
    safe: SafeConfig


def parse_config(text: str) -> dict[str, str]:
    """`key: value` lines of the guest's own section. Comments and snapshot sections are ignored."""
    conf: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            break  # snapshot sections follow the main one
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        conf[key.strip()] = value.strip()
    return conf


def _size_bytes(text: str | None) -> int | None:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]?)", text or "")
    if not m:
        return None
    return int(float(m.group(1)) * {"": 1, "K": 1024, "M": 1024**2, "G": GIB, "T": 1024**4}[m.group(2)])


def _drop_reason(key: str) -> str:
    return next((why for pattern, why in _REASONS if pattern.match(key)), "not on the safe list")


def build_safe_config(kind: str, conf: dict[str, str]) -> SafeConfig:
    """The copy's config: safe-list lines and storage-backed disks only. Every other line is dropped with a reason.

    Dropped lines name the key, never its value: values can hold passwords, keys or free text.
    """
    kept: dict[str, str] = {}
    dropped: list[Dropped] = []
    disks: list[Disk] = []
    disk_key = _DISK_KEY[kind]
    for key, value in conf.items():
        if key in SAFE_KEYS[kind]:
            kept[key] = value
        elif disk_key.match(key):
            first, *opts = [p.strip() for p in value.split(",")]
            options = dict(o.partition("=")[::2] for o in opts)
            if first.startswith("/"):
                what = "bind mount of a host folder: live data" if kind == "lxc" else "passthrough of a host device"
                dropped.append(Dropped(key=key, reason=f"{what}, left out"))
            elif options.get("media") == "cdrom" or first == "none":
                dropped.append(Dropped(key=key, reason="CD drive, left out"))
            elif options.get("backup") == "0":
                dropped.append(Dropped(key=key, reason="not part of the backup, so it can't come back"))
            else:
                storage = first.partition(":")[0]
                size = _size_bytes(options.get("size"))
                disks.append(Disk(key=key, storage=storage, size_bytes=size, mount=options.get("mp")))
        else:
            dropped.append(Dropped(key=key, reason=_drop_reason(key)))
    memory = int(kept["memory"]) if kept.get("memory", "").isdigit() else 512
    capped_from = None
    if kind == "lxc":
        # A container's RAM is a limit it may grow to, so the copy is held to a small one, with no swap.
        if memory > LXC_COPY_RAM_MB:
            capped_from, memory = memory, LXC_COPY_RAM_MB
        kept["memory"], kept["swap"] = str(memory), "0"
    return SafeConfig(
        kept=kept,
        dropped=dropped,
        disks=disks,
        privileged=kind == "lxc" and kept.get("unprivileged") != "1",
        has_agent=str(kept.get("agent", "0")).startswith(("1", "enabled=1")),
        memory_mb=memory,
        memory_capped_from_mb=capped_from,
    )


def choose_storages(
    kind: str, raw: list[dict], need: int, requested: str | None, disk_storages: set[str]
) -> tuple[list[StorageChoice], str | None]:
    """Storages that may hold the copy, each with room or why not. Picks the requested one, else the best fit."""
    content = "rootdir" if kind == "lxc" else "images"
    choices: list[StorageChoice] = []
    for st in raw:
        if not st.get("active", 1) or content not in str(st.get("content", content)).split(","):
            continue
        free, total = int(st.get("avail") or 0), int(st.get("total") or 0)
        reason = None
        if free < need:
            reason = f"needs {_gb(need)}, only {_gb(free)} free"
        elif free - need < total * FREE_AFTER:
            reason = f"would leave less than {FREE_AFTER:.0%} of the storage free"
        choices.append(
            StorageChoice(name=st["storage"], free_bytes=free, total_bytes=total, fits=reason is None, reason=reason)
        )
    choices.sort(key=lambda c: c.name)
    if requested:
        if requested not in {c.name for c in choices}:
            raise ValueError(f"storage {requested!r} can't hold a {kind} copy on this node")
        return choices, requested
    fitting = [c for c in choices if c.fits]
    best = next((c for c in fitting if c.name in disk_storages), fitting[0] if fitting else None)
    pick = best or (choices[0] if choices else None)
    return choices, pick.name if pick else None


def _gb(n: int) -> str:
    return f"{n / GIB:.1f} GB"


def build_preview(
    *,
    name: str,
    kind: str,
    backup: BackupRef | None,
    backup_note: str | None,
    config_text: str | None,
    config_error: str | None,
    storages_raw: list[dict] | None,
    storages_error: str | None,
    free_memory: int | None,
    has_ssh: bool,
    memory_is_estimate: bool = False,
    busy: str | None = None,
    requested_storage: str | None = None,
) -> RestorePreview:
    blockers: list[str] = []
    notes: list[str] = []
    cant_tell: list[str] = []
    safe = SafeConfig({}, [], [])
    if not has_ssh:
        blockers.append("this node has no SSH settings, and the test runs over SSH")
    if busy:
        blockers.append(busy)
    if backup is None:
        blockers.append(backup_note or "no backup of this guest was found")
    elif backup.verified is False:
        notes.append("the newest backup failed its verification, so the test may fail too")
    if backup is not None:
        if config_error:
            blockers.append(config_error)
        elif config_text is not None:
            safe = build_safe_config(kind, parse_config(config_text))
    if safe.privileged:
        blockers.append("privileged containers share more with the host, so they are not tested in this version")
    if backup is not None and not config_error and not safe.disks:
        blockers.append("the backup's config has no disk the test could restore")
    if safe.memory_capped_from_mb:
        notes.append(
            f"the copy gets {safe.memory_mb} MB of RAM and no swap, not the live guest's "
            f"{safe.memory_capped_from_mb} MB, "
            "so the test cannot take more memory from the node"
        )
    unsized = [d.key for d in safe.disks if d.size_bytes is None]
    if unsized:
        blockers.append(f"could not read the size of {', '.join(unsized)}")
    disk_total = sum(d.size_bytes or 0 for d in safe.disks)
    memory_bytes = safe.memory_mb * 1024 * 1024
    storages: list[StorageChoice] = []
    chosen: str | None = None
    if backup is not None and safe.disks:
        if storages_error or storages_raw is None:
            blockers.append(f"could not list the storages: {storages_error or 'unknown error'}")
        else:
            try:
                storages, chosen = choose_storages(
                    kind, storages_raw, disk_total, requested_storage, {d.storage for d in safe.disks}
                )
            except ValueError as e:
                blockers.append(str(e))
            else:
                pick = next((s for s in storages if s.name == chosen), None)
                if pick is None:
                    blockers.append(f"no storage on this node can hold a {'container' if kind == 'lxc' else 'VM'} disk")
                elif not pick.fits:
                    blockers.append(f"not enough space on {pick.name}: {pick.reason}")
        needed = memory_bytes
        if free_memory is None:
            blockers.append("could not read the node's memory")
        elif free_memory < needed + RAM_HEADROOM:
            blockers.append(
                f"not enough memory (RAM, not disk space) on the node: the copy needs {_gb(needed)} of RAM "
                f"plus {_gb(RAM_HEADROOM)} spare, and the node has {_gb(free_memory)} "
                + (
                    "free (this Proxmox version does not report how much is available)"
                    if memory_is_estimate
                    else "available"
                )
            )
    dropped_keys = [d.key for d in safe.dropped]
    if any(k.startswith("net") for k in dropped_keys):
        cant_tell.append("anything that needs the network: updates, outside services, pages other machines fetch")
    if any("bind mount" in d.reason or "passthrough" in d.reason for d in safe.dropped):
        cant_tell.append("data on the mounts and devices that are left out")
    if kind == "qemu" and backup is not None and config_text is not None and not safe.has_agent:
        cant_tell.append("anything past 'started': this VM has no QEMU guest agent to look inside")
    summary = (
        BackupSummary(when=backup.when, storage=backup.storage, size_bytes=backup.size, verified=backup.verified)
        if backup
        else None
    )
    return RestorePreview(
        name=name,
        kind=kind,
        can_run=not blockers,
        blockers=blockers,
        cant_tell=cant_tell,
        notes=notes,
        backup=summary,
        kept=safe.kept,
        dropped=safe.dropped,
        disks=safe.disks,
        disk_total_bytes=disk_total,
        memory_bytes=memory_bytes,
        storages=storages,
        storage=chosen,
    )


class RestorePreviewer(Protocol):
    executor: object  # runs a script on the guest's node, or None without SSH

    async def preview(self, storage: str | None = None) -> RestorePreview: ...

    async def plan(self, storage: str | None = None) -> RestorePlan: ...


BACKUP_SOON = 3600  # seconds: no test this close to a backup job that would take the copy along


def backup_busy(tasks: list[dict], jobs: list[dict], now: float) -> str | None:
    """Why a test copy could end up in a backup right now, if it could."""
    if any(t.get("type") == "vzdump" and not t.get("endtime") for t in tasks):
        return "a backup is running on this node, try again when it has finished"
    for job in jobs:
        # Only jobs that pick up every guest (or a whole pool) could include a new ID.
        if str(job.get("enabled", 1)) == "0" or not (job.get("all") or job.get("pool")):
            continue
        due = job.get("next-run")
        if due and 0 <= float(due) - now < BACKUP_SOON:
            return "a backup job of all guests starts within the hour, try again after it"
    return None


BackupFinder = Callable[[], Awaitable[tuple[BackupRef | None, str | None]]]


class ProxmoxRestorePreview:
    """Reads what the preview needs from one node's API. GET calls only."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        node: str,
        kind: str,
        vmid: int,
        name: str,
        executor: object,
        find_backup: BackupFinder,
    ):
        if kind not in ("lxc", "qemu"):
            raise ValueError("only Proxmox VMs and LXCs can be restore-tested")
        self.client, self.node, self.kind, self.vmid = client, node, kind, vmid
        self.name, self.executor, self.find_backup = name, executor, find_backup

    async def _data(self, path: str, **params):
        r = await self.client.get(path, params=params)
        r.raise_for_status()
        return r.json()["data"]

    async def _busy(self) -> str | None:
        try:
            tasks = await self._data(f"/nodes/{quote(self.node, safe='')}/tasks", source="active")
            jobs = await self._data("/cluster/backup")
            return backup_busy(tasks, jobs, datetime.now().timestamp())
        except (httpx.HTTPError, TypeError, ValueError, AttributeError) as e:
            return f"could not check for running backups: {e}"

    async def preview(self, storage: str | None = None) -> RestorePreview:
        return (await self.plan(storage)).preview

    async def plan(self, storage: str | None = None) -> RestorePlan:
        backup, note = await self.find_backup()
        node = (backup.node if backup else None) or self.node
        config_text = config_error = None
        if backup is not None:
            try:
                config_text = await self._data(
                    f"/nodes/{quote(node, safe='')}/vzdump/extractconfig", volume=backup.volid
                )
            except httpx.HTTPStatusError as e:
                config_error = (
                    NO_PRIVS if e.response.status_code in (401, 403) else f"could not read the backup's config: {e}"
                )
            except httpx.HTTPError as e:
                config_error = f"could not read the backup's config: {e}"
        storages_raw = storages_error = free_memory = None
        memory_is_estimate = False
        if backup is not None and config_error is None:
            content = "rootdir" if self.kind == "lxc" else "images"
            try:
                storages_raw = await self._data(
                    f"/nodes/{quote(self.node, safe='')}/storage", content=content, enabled=1
                )
            except httpx.HTTPError as e:
                storages_error = str(e)
            try:
                mem = (await self._data(f"/nodes/{quote(self.node, safe='')}/status"))["memory"]
                # "available" counts memory the kernel can give back (page cache). Older Proxmox only has "free".
                if mem.get("available") is not None:
                    free_memory = int(mem["available"])
                else:
                    free_memory, memory_is_estimate = int(mem["free"]), True
            except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError):
                free_memory = None
        busy = await self._busy() if backup is not None and config_error is None else None
        if backup is not None and backup.node and backup.node != self.node:
            busy = f"the newest backup is on local storage of node {backup.node}, not on this guest's node"
        preview = build_preview(
            name=self.name,
            kind=self.kind,
            backup=backup,
            backup_note=note,
            config_text=config_text if isinstance(config_text, str) else None,
            config_error=config_error,
            storages_raw=storages_raw,
            storages_error=storages_error,
            free_memory=free_memory,
            has_ssh=self.executor is not None,
            busy=busy,
            memory_is_estimate=memory_is_estimate,
            requested_storage=storage,
        )
        safe = SafeConfig({}, [], [])
        if isinstance(config_text, str):
            safe = build_safe_config(self.kind, parse_config(config_text))
        return RestorePlan(preview, self.vmid, self.name, self.kind, backup.volid if backup else "", safe)
