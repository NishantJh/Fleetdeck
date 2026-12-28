import time
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from fleetdeck.app import create_app
from fleetdeck.config import AppConfig
from fleetdeck.models import RestoreTestState
from fleetdeck.restore_run import TAG, apply_marker, build_script
from fleetdeck.restore_test import (
    GIB,
    BackupRef,
    ProxmoxRestorePreview,
    RestorePlan,
    backup_busy,
    build_preview,
    build_safe_config,
    parse_config,
)

LXC = """\
#secret notes
arch: amd64
cores: 2
cipassword: hunter2
description: root password is hunter2
hostname: web
memory: 1024
mp0: /mnt/media,mp=/media
mp1: local-lvm:vm-100-disk-1,mp=/data,size=30G
mp2: local-lvm:vm-100-disk-2,mp=/scratch,size=5G,backup=0
net0: name=eth0,bridge=vmbr0,ip=dhcp
onboot: 1
ostype: debian
rootfs: local-lvm:vm-100-disk-0,size=8G
swap: 512
unprivileged: 1
usb0: host=1-1
lxc.cgroup2.devices.allow: c 189:* rwm

[snap1]
cores: 8
net9: name=eth9
"""
VM = """\
agent: 1
boot: order=scsi0;ide2
cores: 2
ide2: none,media=cdrom
memory: 2048
net0: virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr0
scsi0: local-lvm:vm-200-disk-0,size=32G
scsi1: /dev/disk/by-id/ata-x
hostpci0: 0000:01:00.0
sockets: 1
"""
REF = BackupRef(when=datetime(2026, 12, 1, tzinfo=UTC), storage="pbs", volid="pbs:backup/ct/100/x", size=3 * GIB)
STORAGES = [
    {"storage": "big", "avail": 400 * GIB, "total": 900 * GIB, "active": 1, "content": "rootdir,images"},
    {"storage": "small", "avail": 20 * GIB, "total": 100 * GIB, "active": 1, "content": "rootdir,images"},
    {"storage": "isos", "avail": 900 * GIB, "total": 900 * GIB, "active": 1, "content": "iso"},
    {"storage": "off", "avail": 900 * GIB, "total": 900 * GIB, "active": 0, "content": "rootdir,images"},
]


def preview(kind="lxc", config=LXC, **over):
    args = dict(
        name="g", kind=kind, backup=REF, backup_note=None, config_text=config, config_error=None,
        storages_raw=STORAGES, storages_error=None, free_memory=8 * GIB, has_ssh=True,
    )  # fmt: skip
    return build_preview(**{**args, **over})


def test_parse_config_stops_at_snapshots_and_skips_comments():
    conf = parse_config(LXC)
    assert conf["cores"] == "2" and "net9" not in conf and "#secret notes" not in conf


def test_lxc_safe_config_keeps_only_the_safe_list_and_never_shows_values():
    safe = build_safe_config("lxc", parse_config(LXC))
    assert safe.kept == {
        "arch": "amd64", "cores": "2", "memory": "1024", "ostype": "debian", "swap": "0", "unprivileged": "1",
    }  # fmt: skip
    assert [(d.key, d.storage, d.size_bytes) for d in safe.disks] == [
        ("mp1", "local-lvm", 30 * GIB),
        ("rootfs", "local-lvm", 8 * GIB),
    ]
    reasons = {d.key: d.reason for d in safe.dropped}
    assert "bind mount" in reasons["mp0"] and "not part of the backup" in reasons["mp2"]
    assert "network card" in reasons["net0"] and "login" in reasons["cipassword"]
    assert "hardware" in reasons["usb0"] and "hardware" in reasons["lxc.cgroup2.devices.allow"]
    assert "never starts" in reasons["onboot"]
    assert "hunter2" not in repr(safe.dropped) and "hunter2" not in repr(safe.kept)


def test_unknown_lines_are_dropped_and_shown():
    safe = build_safe_config("lxc", {"cores": "1", "weird": "x", "rootfs": "a:b,size=1G"})
    assert [(d.key, d.reason) for d in safe.dropped] == [("weird", "not on the safe list")]


def test_vm_drops_cdrom_passthrough_and_hardware():
    safe = build_safe_config("qemu", parse_config(VM))
    assert [d.key for d in safe.disks] == ["scsi0"]
    assert {d.key for d in safe.dropped} == {"ide2", "net0", "scsi1", "hostpci0"}
    assert safe.has_agent and safe.kept["boot"] == "order=scsi0;ide2"


def test_preview_can_run_and_picks_a_fitting_storage():
    p = preview()
    assert p.can_run and p.blockers == []
    assert p.storage == "big" and [s.name for s in p.storages] == ["big", "small"]  # no iso-only or inactive storage
    assert p.disk_total_bytes == 38 * GIB
    assert any("network" in c for c in p.cant_tell) and any("mounts" in c for c in p.cant_tell)


def test_space_rule_needs_the_disks_and_ten_percent_free_after():
    p = preview(requested_storage="small")  # 20 GB free of 100 GB, copy needs 38 GB
    assert not p.can_run and any("not enough space on small" in b for b in p.blockers)
    p = preview(config=LXC.replace("30G", "8G"), requested_storage="small")  # 16 GB: leaves 4 GB, under 10 GB
    assert not p.can_run and "less than 10%" in p.blockers[0]


def test_unknown_storage_is_a_blocker():
    p = preview(requested_storage="isos")
    assert not p.can_run and "can't hold" in p.blockers[0]


def test_container_copy_is_held_to_one_gb_and_no_swap():
    big = LXC.replace("memory: 1024", "memory: 8192")
    p = preview(config=big, free_memory=3 * GIB)
    assert p.can_run and p.memory_bytes == GIB
    assert p.kept["memory"] == "1024" and p.kept["swap"] == "0"
    assert any("8192 MB" in n for n in p.notes)
    assert not preview(config=big, free_memory=3 * GIB - 1).can_run
    small = preview(free_memory=3 * GIB)
    assert not any("no swap" in n for n in small.notes)


def test_vm_needs_its_whole_ram_plus_two_gb():
    assert not preview("qemu", VM, free_memory=4 * GIB - 1).can_run
    assert preview("qemu", VM, free_memory=4 * GIB).can_run


def test_memory_blocker_says_ram_and_how_much_is_short():
    msg = preview(free_memory=1 * GIB).blockers[0]
    assert "RAM, not disk space" in msg and "1.0 GB of RAM plus 2.0 GB spare" in msg and "1.0 GB available" in msg
    assert "does not report" in preview(free_memory=1 * GIB, memory_is_estimate=True).blockers[0]


def test_blockers():
    assert "no SSH" in preview(has_ssh=False).blockers[0]
    p = preview(backup=None, config_text=None, backup_note="no storage")
    assert p.blockers == ["no storage"] and p.backup is None
    assert "privileged" in preview(config=LXC.replace("unprivileged: 1\n", "")).blockers[0]
    assert "size" in preview(config="cores: 1\nrootfs: a:b\nunprivileged: 1").blockers[0]
    assert "403" in preview(config_text=None, config_error="403").blockers[0]


def test_vm_without_agent_says_cant_tell():
    p = preview("qemu", VM.replace("agent: 1\n", ""))
    assert p.can_run and any("guest agent" in c for c in p.cant_tell)


async def _previewer(handler, backup=REF, has_ssh=True):
    async def find():
        return backup, None

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://pve:8006/api2/json")
    return ProxmoxRestorePreview(client, "pve", "lxc", 100, "web", object() if has_ssh else None, find)


async def test_preview_uses_only_get_calls():
    calls = []

    def handle(req):
        calls.append((req.method, req.url.path, dict(req.url.params)))
        data = {
            "/api2/json/nodes/pve/vzdump/extractconfig": LXC,
            "/api2/json/nodes/pve/storage": STORAGES,
            "/api2/json/nodes/pve/status": {"memory": {"free": 8 * GIB}},
            "/api2/json/nodes/pve/tasks": [],
            "/api2/json/cluster/backup": [],
        }[req.url.path]
        return httpx.Response(200, json={"data": data})

    p = await (await _previewer(handle)).preview("big")
    assert p.can_run and p.storage == "big"
    assert {m for m, _, _ in calls} == {"GET"}
    assert calls[0][2] == {"volume": "pbs:backup/ct/100/x"}


async def _mem_preview(memory: dict):
    def handle(req):
        data = {
            "/api2/json/nodes/pve/vzdump/extractconfig": LXC,
            "/api2/json/nodes/pve/storage": STORAGES,
            "/api2/json/nodes/pve/status": {"memory": memory},
            "/api2/json/nodes/pve/tasks": [],
            "/api2/json/cluster/backup": [],
        }[req.url.path]
        return httpx.Response(200, json={"data": data})

    return await (await _previewer(handle)).preview("big")


async def test_preview_uses_available_memory_when_proxmox_reports_it():
    # 0.5 GB "free" but 6 GB available (page cache the kernel can give back): fine
    assert (await _mem_preview({"free": GIB // 2, "available": 6 * GIB})).can_run


async def test_preview_falls_back_to_free_memory_on_older_proxmox():
    p = await _mem_preview({"free": GIB})
    assert not p.can_run and "does not report" in p.blockers[0]
    assert (await _mem_preview({"free": 8 * GIB})).can_run


async def test_preview_403_on_config_explains_the_permissions():
    def handle(req):
        return httpx.Response(403, json={"data": None})

    p = await (await _previewer(handle)).preview()
    assert not p.can_run and "VM.Backup" in p.blockers[0]


def test_demo_route_previews_guests_only():
    with TestClient(create_app(AppConfig(demo=True))) as client:
        targets = {t["target"]["name"]: t["target"] for t in client.get("/api/targets").json()["targets"]}
        assert targets["pihole"]["can_restore_test"] and not targets["pve"]["can_restore_test"]
        assert not targets["pi4"]["can_restore_test"] and not targets["web"]["can_restore_test"]
        ok = client.get(f"/api/targets/{targets['pihole']['id']}/restore-test").json()
        assert ok["can_run"] and "hunter2" not in str(ok)
        bind = client.get(f"/api/targets/{targets['alpine-dns']['id']}/restore-test").json()
        assert any(d["key"] == "mp0" for d in bind["dropped"])
        tight = client.get(f"/api/targets/{targets['alpine-dns']['id']}/restore-test?storage=fast-ssd").json()
        assert not tight["can_run"] and "not enough space" in tight["blockers"][0]
        none = client.get(f"/api/targets/{targets['docker-vm']['id']}/restore-test").json()
        assert not none["can_run"] and none["backup"] is None
        odd = client.get(f"/api/targets/{targets['pihole']['id']}/restore-test?storage=nope").json()
        assert not odd["can_run"] and "can't hold" in odd["blockers"][0]
        assert client.get(f"/api/targets/{targets['pve']['id']}/restore-test").status_code == 404
        assert client.get("/api/targets/zzz/restore-test").status_code == 404


@pytest.mark.parametrize("bad", ["", "x"])
def test_unreadable_config_text_is_not_a_crash(bad):
    assert not preview(config=bad).can_run


def _plan(kind="lxc", config=LXC, name="web"):
    safe = build_safe_config(kind, parse_config(config))
    return RestorePlan(preview(kind, config), 100, name, kind, "pbs:backup/ct/100/x", safe)


def test_lxc_script_names_the_disks_so_bind_mounts_stay_out():
    script = build_script(_plan(), "big", "abc123")
    restore = next(line for line in script.splitlines() if "pct restore" in line)
    assert "--rootfs big:8" in restore and "--mp1 big:30,mp=/data" in restore
    assert "--mp0" not in restore and "--mp2" not in restore and "/mnt/media" not in script
    assert "--onboot 0" in restore and f"--tags {TAG}" in restore and "--swap 0" in restore
    assert "hunter2" not in script and "--destroy-unreferenced-disks" not in script


def test_vm_script_restores_and_checks_the_agent():
    script = build_script(_plan("qemu", VM), "big", "abc123")
    assert 'qmrestore pbs:backup/ct/100/x "$ID" --storage big --unique 1' in script
    assert "qm agent" in script and "pct " not in script


def test_script_refuses_odd_input():
    with pytest.raises(ValueError):
        build_script(_plan(config=LXC.replace("mp=/data", "mp=/da ta;x")), "big", "abc123")
    with pytest.raises(ValueError):
        build_script(_plan(), "big;reboot", "abc123")


def test_markers_build_the_state_and_the_first_verdict_counts():
    state = RestoreTestState(storage="big")
    assert not apply_marker(state, "restoring ...")
    for line in (
        "@@step boot",
        "@@id 9900",
        "@@result fail It did not start",
        "@@result fail stopped",
        "@@cleanup done ok",
    ):
        assert apply_marker(state, line)
    assert (state.step, state.copy_id, state.result_note, state.cleanup) == ("boot", 9900, "It did not start", "done")
    assert state.failed_step == "boot"


def test_backup_busy():
    assert "running" in backup_busy([{"type": "vzdump"}], [], 1000)
    assert backup_busy([], [{"all": 1, "next-run": 1600}], 1000)
    assert backup_busy([], [{"all": 1, "next-run": 9000}, {"vmid": "100", "next-run": 1100}], 1000) is None
    assert backup_busy([], [{"all": 1, "enabled": 0, "next-run": 1100}], 1000) is None


def test_demo_route_runs_a_test_to_the_end():
    with TestClient(create_app(AppConfig(demo=True))) as client:
        client.headers["origin"] = "http://testserver"
        targets = {t["target"]["name"]: t["target"] for t in client.get("/api/targets").json()["targets"]}
        url = f"/api/targets/{targets['pihole']['id']}/restore-test"
        res = client.post(url, json={})
        assert res.status_code == 202, res.text
        job_id = res.json()["job"]["id"]
        assert client.post(url, json={}).json()["job"]["id"] == job_id  # a second click starts nothing
        deadline = time.monotonic() + 30
        while (job := client.get(f"/api/jobs/{job_id}").json())["status"] in ("queued", "running"):
            assert time.monotonic() < deadline
            time.sleep(0.2)
        assert job["status"] == "succeeded", job
        assert job["test"]["result"] == "pass" and job["test"]["cleanup"] == "done"
        assert not any(line.startswith("@@") for line in job["log"])
        blocked = f"/api/targets/{targets['docker-vm']['id']}/restore-test"
        assert client.post(blocked, json={}).status_code == 409
