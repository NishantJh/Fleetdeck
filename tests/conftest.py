"""Shared test setup."""

import pytest

from fleetdeck.providers import ssh_hosts


@pytest.fixture(autouse=True)
def no_network_probe(request, monkeypatch):
    """Test hosts have made-up names and addresses: treat them as answering, whatever the runner's network says."""
    if request.module.__name__.endswith("test_offline"):
        return

    async def answers(host):
        return False

    monkeypatch.setattr(ssh_hosts, "_offline", answers)
