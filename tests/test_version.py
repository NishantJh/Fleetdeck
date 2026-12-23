from importlib.metadata import version

import fleetdeck
from fleetdeck import _resolve_version


def test_version_uses_build_env(monkeypatch):
    monkeypatch.setenv("FLEETDECK_VERSION", "2.7.2")
    assert _resolve_version() == "2.7.2"


def test_version_ignores_blank_build_env(monkeypatch):
    monkeypatch.setenv("FLEETDECK_VERSION", "  ")
    assert _resolve_version() == version("fleetdeck")


def test_version_falls_back_to_package_metadata(monkeypatch):
    monkeypatch.delenv("FLEETDECK_VERSION", raising=False)
    assert _resolve_version() == version("fleetdeck")


def test_version_is_not_empty():
    assert fleetdeck.__version__
