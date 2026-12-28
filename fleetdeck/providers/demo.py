"""Fake targets so the dashboard can be explored without real infrastructure."""

from __future__ import annotations

import asyncio
import json
import random
import uuid
import zlib
from datetime import UTC, datetime, timedelta

from .. import recreate
from ..host_backups import NOT_SET_UP
from ..models import BackupInfo, ExecResult, Target
from ..restore_test import (
    BackupRef,
    RestorePlan,
    RestorePreview,
    build_preview,
    build_safe_config,
    parse_config,
)
from ..stacks import SCAN_SCRIPT, US
from ..updates import (
    BOOT_ID_SCRIPT,
    CHECK_SCRIPT,
    COMMUNITY_SCRIPT_DETECT,
    COMMUNITY_UPDATE_SCRIPT,
    CUSTOM_MARK,
    DOCKER_DETECT_SCRIPT,
    REBOOT_NOW_SCRIPT,
)
from ..vulnscan import Finding, ImageScan, Scanner
from . import Discovered

_APT = [
    "curl/stable-security 7.88.1-10+deb12u8 amd64 [upgradable from: 7.88.1-10+deb12u7]",
    "libssl3/stable-security 3.0.15-1~deb12u1 amd64 [upgradable from: 3.0.14-1~deb12u2]",
    "openssh-server/stable 1:9.2p1-2+deb12u4 amd64 [upgradable from: 1:9.2p1-2+deb12u3]",
    "tzdata/stable-updates 2025a-0+deb12u1 all [upgradable from: 2024b-0+deb12u1]",
    "proxmox-kernel-6.8/stable 6.8.12-5 amd64 [upgradable from: 6.8.12-4]",
]
_PHASED_SYSTEMD = [
    "systemd-sysv/noble-updates 255.4-1ubuntu8.12 amd64 [upgradable from: 255.4-1ubuntu8.11]",
    "systemd-timesyncd/noble-updates 255.4-1ubuntu8.12 amd64 [upgradable from: 255.4-1ubuntu8.11]",
    "udev/noble-updates 255.4-1ubuntu8.12 amd64 [upgradable from: 255.4-1ubuntu8.11]",
    "libpam-systemd/noble-updates 255.4-1ubuntu8.12 amd64 [upgradable from: 255.4-1ubuntu8.11]",
    "libsystemd-shared/noble-updates 255.4-1ubuntu8.12 amd64 [upgradable from: 255.4-1ubuntu8.11]",
    "libsystemd0/noble-updates 255.4-1ubuntu8.12 amd64 [upgradable from: 255.4-1ubuntu8.11]",
    "libudev1/noble-updates 255.4-1ubuntu8.12 amd64 [upgradable from: 255.4-1ubuntu8.11]",
    "systemd/noble-updates 255.4-1ubuntu8.12 amd64 [upgradable from: 255.4-1ubuntu8.11]",
    "systemd-cryptsetup/noble-updates 255.4-1ubuntu8.12 amd64 [upgradable from: 255.4-1ubuntu8.11]",
    "systemd-resolved/noble-updates 255.4-1ubuntu8.12 amd64 [upgradable from: 255.4-1ubuntu8.11]",
]
_PHASED_DIRECT = {"systemd-sysv", "systemd-timesyncd", "udev"}
_PHASED_DEPENDENCY = {
    "libpam-systemd",
    "libsystemd-shared",
    "libsystemd0",
    "libudev1",
    "systemd",
    "systemd-cryptsetup",
    "systemd-resolved",
}
_APK = ["busybox-1.36.1-r31 x86_64 {busybox} (GPL-2.0-only) [upgradable from: busybox-1.36.1-r29]"]


def _name(line: str) -> str:
    return line.split("/")[0].split(" ")[0]


class DemoSnapshots:
    def __init__(self, executor: DemoExecutor):
        self.executor = executor
        self.saved: dict[str, list[str]] = {}

    async def create(self, name: str, description: str) -> str | None:
        await asyncio.sleep(0.5)
        self.saved[name] = list(self.executor.lines)
        return None

    async def rollback(self, name: str) -> str | None:
        await asyncio.sleep(1)
        self.executor.lines = list(self.saved[name])
        return None

    async def list_ours(self) -> list[str]:
        return list(self.saved)

    async def delete(self, name: str) -> None:
        del self.saved[name]


class DemoExecutor:
    def __init__(
        self,
        pm: str,
        os_name: str,
        lines: list[str],
        app: str | None = None,
        phased: set[str] | None = None,
        phased_dependency: set[str] | None = None,
    ):
        self.pm, self.os_name, self.lines = pm, os_name, lines
        self.phased = phased or set()
        self.phased_dependency = phased_dependency or set()
        # Made by a community-scripts helper script for this app.
        self.app = app
        self.boot_id = uuid.uuid4().hex
        self.reboot_pending = any("kernel" in line for line in lines)
        # Demo Docker: stack name -> (services, behind). None: Docker is not installed here.
        self.stacks: dict[str, tuple[list[str], bool]] | None = None
        # The demo container made without Compose that has a newer image, until it is "updated".
        self.glances_behind = True

    def _scan(self) -> str:
        if self.stacks is None:
            return "__DOCKER__=none\n"
        out = ["__DOCKER__=yes", "__COMPOSE__=v2", "__DOCKER_VERSION__=28.5.1"]
        images = {}
        port = 8080
        for name, (services, behind) in self.stacks.items():
            for svc in services:
                image = f"{svc}:latest" if svc != "arcane" else "ghcr.io/getarcaneapp/arcane:latest"
                # Like the containerd image store: the tag is a multi-platform index, the container reports
                # its platform's manifest, which the tag lists.
                images[image] = ("sha256:" + "1d" * 32, "sha256:" + "3a" * 32)
                cid = uuid.uuid4().hex * 2
                row = ["__C__", name, svc, f"/opt/{name}", f"/opt/{name}/compose.yaml", image]
                row += ["sha256:" + ("0d" if behind else "3a") * 32, "running", cid, "bridge", f"/{name}-{svc}"]
                out.append(US.join(row))
                published = {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": str(port)}]}
                out.append(US.join(["__P__", cid, json.dumps(published)]))
                out.append(US.join(["__L__", cid, "caddy", f"{svc}.demo.local"]))
                out.append(US.join(["__N__", cid, "bridge", "bridge=172.18.0.2;"]))
                port += 1
        # A standalone UI and a support container, so the catalogue's filtering is visible in demo mode.
        for name, image, ui in (("glances", "glances:latest", True), ("postgres", "postgres:16", False)):
            cid = uuid.uuid4().hex * 2
            behind = name == "glances" and self.glances_behind
            images[image] = ("sha256:" + "1d" * 32, "sha256:" + "3a" * 32)
            row = ["__C__", "", "", "", "", image, "sha256:" + ("0d" if behind else "3a") * 32, "running", cid]
            row += ["bridge", f"/{name}"]
            out.append(US.join(row))
            out.append(US.join(["__P__", cid, json.dumps({"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": str(port)}]})]))
            if ui:
                out.append(US.join(["__L__", cid, "caddy", f"{name}.demo.local"]))
            out.append(US.join(["__N__", cid, "bridge", "bridge=172.18.0.3;"]))
            port += 1
        out.append(US.join(["__ND__", "bridge", "bridge"]))
        out += [US.join(["__I__", image, image_id, manifest]) for image, (image_id, manifest) in images.items()]
        # Registry digests, except for the one image pretended to be built on the machine.
        for image in images:
            repo = image.split(":")[0]
            digest = f"{repo}@sha256:" + format(zlib.crc32(repo.encode()), "08x") * 8
            out.append(US.join(["__R__", image, "" if repo == "pihole" else digest]))
        return "\n".join(out) + "\n"

    async def _docker(self, script: str, on_line) -> ExecResult:
        """The Docker check, pull and update scripts (see stacks.py), as a pretend run."""
        if SCAN_SCRIPT in script:
            return ExecResult(rc=0, stdout=self._scan())
        stacks = self.stacks or {}
        if recreate.IMAGE_MARK in script:  # reading a container made without Compose
            name = script.split("inspect --type container ", 1)[1].split(" ", 1)[0].strip("'")
            container = {
                "Id": uuid.uuid4().hex * 2,
                "Name": f"/{name}",
                "Image": "sha256:" + "0d" * 32,
                "State": {"Running": True},
                "Config": {"Image": f"{name}:latest", "Hostname": "demo", "Env": ["TZ=UTC"], "Labels": {}},
                "HostConfig": {"NetworkMode": "default", "RestartPolicy": {"Name": "unless-stopped"}},
                "Mounts": [{"Type": "volume", "Name": f"{name}-data", "Destination": "/data", "RW": True}],
                "NetworkSettings": {"Networks": {"bridge": {}}},
            }
            return ExecResult(rc=0, stdout=f'{json.dumps([container])}\n{recreate.IMAGE_MARK}\n[{{"Config": {{}}}}]\n')
        if "docker create --name" in script:  # the swap itself
            for line in ("== Pulling glances:latest", "== Stopping glances", "== Creating the new container"):
                if on_line:
                    on_line("stdout", line)
                await asyncio.sleep(0.5)
            self.glances_behind = False
            return ExecResult(rc=0)
        if " up -d " in script:
            name = script.split(" -p ", 1)[1].split(" ", 1)[0]
            for line in (f"== Pulling {name}", f"Image {name} Pulled", f"== Restarting what changed in {name}"):
                if on_line:
                    on_line("stdout", line)
                await asyncio.sleep(0.5)
            if name in stacks:
                stacks[name] = (stacks[name][0], False)
            return ExecResult(rc=0)
        for name in stacks:  # a check: pull every stack
            if on_line:
                on_line("stdout", f"== Checking {name}")
            await asyncio.sleep(0.3)
        return ExecResult(rc=0)

    def _check_output(self, body: str) -> list[tuple[str, str]]:
        """What the real check script prints, so the Activity log looks like a real run."""
        out = [("stdout", "__BEGIN__")]
        out += [("stdout", line) for line in body.splitlines()]
        out += [("stdout", "__END__")]
        if self.phased:
            out.append(("stdout", f"__PHASED__={','.join(sorted(self.phased))}"))
        if self.phased_dependency:
            out.append(("stdout", f"__PHASED_BLOCKED__={','.join(sorted(self.phased_dependency))}"))
        out.append(("stdout", f"__REBOOT__={'yes' if self.reboot_pending else 'no'}"))
        if self.pm == "apt":
            out += [
                ("stderr", "Hit:1 http://deb.debian.org/debian bookworm InRelease"),
                ("stderr", "Get:2 http://deb.debian.org/debian bookworm-updates InRelease [55.4 kB]"),
                ("stderr", "Get:3 http://deb.debian.org/debian-security bookworm-security InRelease [48.0 kB]"),
                ("stderr", "Fetched 103 kB in 1s (151 kB/s)"),
                ("stderr", "Reading package lists..."),
            ]
        return out

    async def run(self, script, on_line=None, timeout=3600) -> ExecResult:
        await asyncio.sleep(random.uniform(0.3, 1.2))
        head = f"__PM__={self.pm}\n__OS__={self.os_name}\n"
        if script == DOCKER_DETECT_SCRIPT:
            return ExecResult(rc=0, stdout=f"__DOCKER_INSTALLED__={'yes' if self.stacks is not None else 'no'}\n")
        if self.app:
            head += f"__CSAPP__={self.app}\n"
        if script == BOOT_ID_SCRIPT:
            return ExecResult(rc=0, stdout=f"__BOOT__={self.boot_id}\n")
        if SCAN_SCRIPT in script or "docker compose version" in script or "docker create --name" in script:
            return await self._docker(script, on_line)
        if recreate.IMAGE_MARK in script:
            return await self._docker(script, on_line)
        if script == REBOOT_NOW_SCRIPT:
            self.boot_id, self.reboot_pending = uuid.uuid4().hex, False
            return ExecResult(rc=0, stdout="== Reboot scheduled (demo)\n")
        if script == COMMUNITY_SCRIPT_DETECT:
            return ExecResult(rc=0, stdout=f"__CSAPP__={self.app}\n" if self.app else "")
        if script == COMMUNITY_UPDATE_SCRIPT:
            for line in (f"Updated {self.app}", f"Restarted {self.app}", "Updated successfully!"):
                if on_line:
                    on_line("stdout", f"\x1b[32m✔️\x1b[m {line}")
                await asyncio.sleep(0.4)
            return ExecResult(rc=0)
        reboot = "yes" if self.reboot_pending else "no"
        if CUSTOM_MARK in script:  # a machine's own update command (updates.custom_update_script)
            for line in ("(demo: the command is not really run)", "Updating the appliance ...", "Done."):
                if on_line:
                    on_line("stdout", line)
                await asyncio.sleep(0.4)
            self.lines = []
            return ExecResult(rc=0, stdout=f"{head}__REBOOT__={reboot}\n")
        if script == CHECK_SCRIPT:
            body = "\n".join(self.lines)
            if on_line:
                for line in self._check_output(body):
                    on_line(*line)
            phased = f"__PHASED__={','.join(sorted(self.phased))}\n" if self.phased else ""
            blocked = (
                f"__PHASED_BLOCKED__={','.join(sorted(self.phased_dependency))}\n" if self.phased_dependency else ""
            )
            return ExecResult(
                rc=0,
                stdout=f"{head}__BEGIN__\n{body}\n__END__\n{phased}{blocked}__REBOOT__={reboot}\n",
            )
        if on_line and self.pm == "apt":
            on_line("stdout", "Reading package lists...")
            on_line("stdout", "Building dependency tree...")
        waiting = self.phased | self.phased_dependency
        installable = [line for line in self.lines if _name(line) not in waiting]
        if on_line and self.pm == "apt":
            on_line("stdout", f"The following packages will be upgraded: {' '.join(_name(x) for x in installable)}")
        for line in installable:
            name = line.split("/")[0].split(" ")[0]
            if on_line:
                on_line("stdout", f"Unpacking {name} ...")
            await asyncio.sleep(0.4)
            if on_line:
                on_line("stdout", f"Setting up {name} ...")
        self.lines = [line for line in self.lines if _name(line) in waiting]
        return ExecResult(rc=0, stdout=f"{head}__REBOOT__={reboot}\n")


class DemoBackup:
    """What the Back up button does in the demo: the steps of a real run, without touching anything."""

    def __init__(self, steps: list[str]):
        self.steps = steps

    async def run(
        self, on_line, destination: str | None = None, dashboard_folder=None, age_recipient=None, password=None
    ) -> None:
        for step in self.steps:
            on_line("stdout", step)
            await asyncio.sleep(0.5)
        if destination:
            on_line(
                "stdout",
                f"(demo: nothing was written to {dashboard_folder if destination == 'dashboard' else destination})",
            )


_DEMO_BACKUPS = {
    "pve": [
        "== Backing up the node's config",
        "sending the node's config to the Proxmox Backup Server storage pbs",
    ],
    "incus01": ["== Saving the Incus settings", "== Archiving the host's config"],
    "pi4": ["== Archiving the machine's config", "wrote /var/backups/homelab-manager/fleetdeck-config-pi4.tar.gz"],
}


_GB = 1024**3
_DEMO_STORAGES = [
    {"storage": "local-lvm", "avail": 400 * _GB, "total": 900 * _GB, "active": 1, "content": "rootdir,images"},
    {"storage": "fast-ssd", "avail": 20 * _GB, "total": 100 * _GB, "active": 1, "content": "rootdir,images"},
]
_DEMO_CONFIGS = {
    "pihole": (
        "arch: amd64\ncores: 2\ndescription: admin password is hunter2\nhostname: pihole\nmemory: 1024\n"
        "net0: name=eth0,bridge=vmbr0,hwaddr=BC:24:11:00:00:01,ip=dhcp\nonboot: 1\nostype: debian\n"
        "rootfs: local-lvm:vm-101-disk-0,size=8G\nswap: 512\nunprivileged: 1\n"
    ),
    "alpine-dns": (
        "arch: amd64\ncores: 1\nhostname: alpine-dns\nmemory: 512\nmp0: /mnt/media,mp=/media\n"
        "mp1: local-lvm:vm-102-disk-1,mp=/data,size=30G\nnet0: name=eth0,bridge=vmbr0,ip=dhcp\nostype: alpine\n"
        "rootfs: local-lvm:vm-102-disk-0,size=2G\nswap: 256\nunprivileged: 1\n"
    ),
}


class DemoRestoreNode:
    """Plays a restore test without a node: the same report lines the real script prints."""

    async def run(self, script, on_line=None, timeout=0) -> ExecResult:
        for line in (
            "@@step prepare",
            "@@id 9900",
            "@@step restore",
            "== Restoring the backup to the new ID 9900 (demo: nothing is restored)",
            "restoring root filesystem ...",
            "@@step isolate",
            "== The copy has no network card and only its own disks",
            "@@step boot",
            "@@step check",
            "@@result pass Restored, started and answered a command inside it",
            "@@step cleanup",
            "@@cleanup done The test copy 9900 was deleted",
        ):
            on_line("stdout", line)
            await asyncio.sleep(0.8)
        return ExecResult(rc=0, stdout="", stderr="")


class DemoRestorePreview:
    """Canned Proxmox answers through the real preview logic."""

    def __init__(self, name: str, kind: str, backup: BackupRef | None, config: str | None):
        self.name, self.kind, self.backup, self.config = name, kind, backup, config
        self.executor = DemoRestoreNode()

    async def plan(self, storage: str | None = None) -> RestorePlan:
        safe = build_safe_config(self.kind, parse_config(self.config or ""))
        return RestorePlan(await self.preview(storage), 100, self.name, self.kind, "demo:backup", safe)

    async def preview(self, storage: str | None = None) -> RestorePreview:
        return build_preview(
            name=self.name,
            kind=self.kind,
            backup=self.backup,
            backup_note=None,
            config_text=self.config,
            config_error=None,
            storages_raw=_DEMO_STORAGES,
            storages_error=None,
            free_memory=12 * _GB,
            has_ssh=True,
            requested_storage=storage,
        )


class DemoProvider:
    name = "demo"

    def __init__(self) -> None:
        self._found: Discovered | None = None
        self.snapshots: dict[str, DemoSnapshots] = {}
        self.backup_runs: dict[str, DemoBackup] = {}
        self.restore_previews: dict[str, DemoRestorePreview] = {}

    async def discover(self) -> Discovered:
        if self._found is not None:
            return self._found
        deb = "Debian GNU/Linux 12 (bookworm)"
        items = [
            ("proxmox", "pve", "host", None, "apt", "Proxmox VE 8.3 (Debian 12)", _APT),
            ("proxmox", "pihole", "lxc", "pve", "apt", deb, _APT[:2]),
            ("proxmox", "alpine-dns", "lxc", "pve", "apk", "Alpine Linux v3.20", _APK),
            ("proxmox", "docker-vm", "vm", "pve", "apt", "Ubuntu 24.04.1 LTS", _PHASED_SYSTEMD),
            ("incus", "incus01", "host", None, "apt", deb, _APT[1:3]),
            ("incus", "web", "container", "incus01", "apt", deb, []),
            ("incus", "fedora-vm", "vm", "incus01", "dnf", "Fedora Linux 40", []),
            ("ssh", "pi4", "host", None, "apt", "Raspberry Pi OS (Debian 12)", _APT[:3]),
        ]
        now = datetime.now(UTC)
        backups = {
            "pihole": BackupInfo(last=now - timedelta(hours=5), storage="pbs", count=14, in_job=True, verified=True),
            "alpine-dns": BackupInfo(last=now - timedelta(days=4), storage="local", count=3, stale=True, in_job=True),
            "docker-vm": BackupInfo(stale=True, in_job=False),
            "web": BackupInfo(last=now - timedelta(hours=20), storage="snapshot", count=7, in_job=True),
            "fedora-vm": BackupInfo(last=now - timedelta(days=9), storage="export", count=1, stale=True),
            "pi4": BackupInfo(last=now - timedelta(hours=11), storage="restic", count=30),
            "pve": BackupInfo(last=now - timedelta(days=1), storage="/mnt/nas/pve-etc", count=12),
            "incus01": BackupInfo(not_set_up=True, note=NOT_SET_UP),
        }
        found: Discovered = []
        for index, (platform, name, kind, parent, pm, os_name, lines) in enumerate(items):
            t = Target(
                id=f"demo:{platform}:{name}",
                name=name,
                platform=platform,  # type: ignore[arg-type]
                source="demo",
                kind=kind,  # type: ignore[arg-type]
                parent=parent,
                address=f"10.0.0.{10 + index}",
                backup=backups.get(name),
                can_snapshot=kind != "host" and platform != "ssh",
                can_backup=name in _DEMO_BACKUPS,
            )
            if platform == "proxmox" and kind in ("lxc", "vm"):
                info = backups.get(name)
                ref = (
                    BackupRef(
                        when=info.last, storage=info.storage or "", volid="", size=3 * _GB, verified=info.verified
                    )
                    if info and info.last
                    else None
                )
                self.restore_previews[t.id] = DemoRestorePreview(
                    name, "qemu" if kind == "vm" else "lxc", ref, _DEMO_CONFIGS.get(name)
                )
            if t.can_backup:
                self.backup_runs[t.id] = DemoBackup(_DEMO_BACKUPS[name])
            ex = DemoExecutor(
                pm,
                os_name,
                list(lines),
                app="pihole" if name == "pihole" else None,
                phased=_PHASED_DIRECT if name == "docker-vm" else None,
                phased_dependency=_PHASED_DEPENDENCY if name == "docker-vm" else None,
            )
            if name == "docker-vm":
                ex.stacks = {"arcane": (["arcane"], False), "media": (["jellyfin", "sonarr"], True)}
            elif name == "pi4":
                ex.stacks = {"pihole": (["pihole"], False)}
            if t.can_snapshot:
                self.snapshots[t.id] = DemoSnapshots(ex)
            found.append((t, ex))
        self._found = found
        return found


class DemoScanner(Scanner):
    """Canned results instead of Trivy, for demo mode."""

    async def update_db(self) -> None:
        await asyncio.sleep(0.3)

    def db_updated_at(self) -> datetime | None:
        return datetime.now(UTC) - timedelta(days=1)

    async def scan(self, ref: str) -> ImageScan:
        await asyncio.sleep(0.4)
        repo = ref.partition("@")[0]
        pkgs = [
            Finding(id="CVE-2025-0001", pkg="openssl", installed="3.0.11", fixed="3.0.15", severity="CRITICAL"),
            Finding(id="CVE-2025-0002", pkg="zlib", installed="1.2.13", fixed="1.3.1", severity="HIGH"),
            Finding(id="CVE-2025-0003", pkg="libxml2", installed="2.9.14", fixed="2.9.15", severity="MEDIUM"),
        ]
        n = zlib.crc32(repo.encode()) % 3  # some images are clean, some are not
        found = pkgs[n:] if n < 2 else []
        counts = {s: sum(f.severity == s for f in found) for s in ("UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL")}
        top = [f for f in found if f.severity in ("HIGH", "CRITICAL")]
        crit = [f"{f.id}|{f.pkg}" for f in found if f.severity == "CRITICAL"]
        return ImageScan(
            ref=ref,
            counts=counts,
            top=top,
            criticals=crit,
            scanned_at=datetime.now(UTC),
            db_updated_at=self.db_updated_at(),
        )
