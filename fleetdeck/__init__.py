"""Fleetdeck: one dashboard for your homelab."""

import os
from importlib.metadata import PackageNotFoundError, version


def _resolve_version() -> str:
    """The release version: passed by the image build, else the installed package metadata."""
    build = os.environ.get("FLEETDECK_VERSION", "").strip()
    if build:
        return build
    try:
        return version("fleetdeck")
    except PackageNotFoundError:
        return "dev"


__version__ = _resolve_version()
