from __future__ import annotations

import asyncio

from ..backup_runs import BackupRun, SshHostBackup
from ..config import HostConfig
from ..executors import SSHExecutor, is_offline
from ..host_backups import HostBackups
from ..models import Target
from . import Discovered

# How long a machine gets to answer before it is shown as offline.
PROBE_TIMEOUT = 5.0


async def _offline(host: HostConfig) -> bool:
    """Whether nothing answers on the SSH port. Every other failure is left for the check to report."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host.host, host.port), PROBE_TIMEOUT)
    except (OSError, TimeoutError) as e:
        return is_offline(e)
    writer.close()
    return False


class SSHHostsProvider:
    """Standalone machines reached over SSH, such as a Raspberry Pi."""

    name = "hosts"

    def __init__(self, hosts: list[HostConfig]):
        self.hosts = hosts
        self.backups = HostBackups()
        self.backup_runs: dict[str, BackupRun] = {}

    async def discover(self) -> Discovered:
        offline = dict(zip((h.name for h in self.hosts), await asyncio.gather(*map(_offline, self.hosts)), strict=True))
        self.backup_runs = {
            f"ssh:{h.name}": SshHostBackup(SSHExecutor(h), h.backup, name=h.name)
            for h in self.hosts
            if h.host_key_problem is None and not offline[h.name]
        }
        backups = await asyncio.gather(
            *(self.backups.for_machine(h.name, h, online=not offline[h.name]) for h in self.hosts)
        )
        return [
            (
                Target(
                    id=f"ssh:{h.name}",
                    name=h.name,
                    platform="ssh",
                    source="hosts",
                    update_command=h.update_command,
                    kind="host",
                    status="offline" if offline[h.name] else "running",
                    updatable=h.host_key_problem is None and not offline[h.name],
                    address=h.host,
                    note="offline" if offline[h.name] else h.host_key_problem,
                    backup=backup,
                    can_backup=h.host_key_problem is None and not offline[h.name],
                    monitor_only=h.monitor_only,
                ),
                SSHExecutor(h),
            )
            for h, backup in zip(self.hosts, backups, strict=True)
        ]
