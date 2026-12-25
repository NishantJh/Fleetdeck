"""A machine that is switched off reads as offline; one that answers badly stays a real problem."""

import asyncio
import errno

import asyncssh
import pytest

from fleetdeck.config import HostConfig
from fleetdeck.executors import SSHExecutor, Unreachable, is_offline
from fleetdeck.inventory import Inventory
from fleetdeck.models import Target
from fleetdeck.providers import ssh_hosts

NO_ROUTE = OSError(errno.EHOSTUNREACH, "No route to host")


def test_only_silence_counts_as_offline():
    assert is_offline(NO_ROUTE) and is_offline(TimeoutError())
    wrapped = RuntimeError("api call failed")
    wrapped.__cause__ = NO_ROUTE
    assert is_offline(wrapped)
    assert not is_offline(OSError(errno.ECONNREFUSED, "Connection refused"))
    assert not is_offline(asyncssh.PermissionDenied("Permission denied"))


@pytest.mark.parametrize(
    ("error", "offline"), [(NO_ROUTE, True), (ConnectionRefusedError(errno.ECONNREFUSED, "no"), False)]
)
async def test_ssh_host_status(monkeypatch, error, offline):
    async def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(asyncio, "open_connection", fail)
    provider = ssh_hosts.SSHHostsProvider([HostConfig(name="pi", host="10.0.0.2", known_hosts="/kh")])
    ((target, _),) = await provider.discover()
    assert target.status == ("offline" if offline else "running")
    assert target.updatable is not offline
    assert bool(provider.backup_runs) is not offline


async def test_connecting_to_a_silent_host_says_offline(monkeypatch):
    class Silent:
        async def __aenter__(self):
            raise NO_ROUTE

    monkeypatch.setattr(asyncssh, "connect", lambda **kwargs: Silent())
    executor = SSHExecutor(HostConfig(name="pi", host="10.0.0.2", insecure_skip_host_key_check=True))
    with pytest.raises(Unreachable, match="offline: 10.0.0.2"):
        await executor.run("true")


class _Provider:
    name = "lab"

    def __init__(self):
        self.error = None

    async def discover(self):
        if self.error:
            raise self.error
        target = Target(id="p:lab:pve", name="pve", platform="proxmox", source="lab", kind="host", can_backup=True)
        return [(target, None)]


async def test_platform_switched_off_keeps_its_machines_as_offline():
    provider = _Provider()
    inventory = Inventory([provider], ttl=0, min_interval=0)
    await inventory.refresh()
    provider.error = NO_ROUTE
    await inventory.refresh(force=True)
    target, _ = inventory.get("p:lab:pve")
    assert (target.status, target.updatable, target.can_backup) == ("offline", False, False)
    assert inventory.errors == {}
    provider.error = None
    await inventory.refresh(force=True)
    assert inventory.get("p:lab:pve")[0].status == "running"


async def test_platform_off_since_start_gets_a_readable_banner():
    provider = _Provider()
    provider.error = NO_ROUTE
    inventory = Inventory([provider])
    await inventory.refresh()
    assert inventory.errors == {"lab": "offline, can't be reached"}
