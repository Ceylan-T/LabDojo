"""Configuration and host preparation for the synthetic reference lab."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from labdojo.simulator.station_catalog import all_instruments

from . import CONNECTED_LAYOUT_ID, FULL_LAYOUT_ID, FULL_LAYOUT_IDS
from .transport import NAMED_VERSION

if TYPE_CHECKING:
    from labdojo.cli.session import Session


_REQUIRED_ROUTES = {
    "armA": ("plate_mover", (("bench.start", "A.tray"), ("bench.out", "A.tray"))),
    "armB": ("rail_arm", (("bench.start", "B.tray"), ("bench.out", "B.tray"))),
    "flex": ("liquid_handler", (("bench.start", "bench.out"),)),
}


def full_scenario_path(layout_id: str = FULL_LAYOUT_ID) -> Path:
    """The original helper stays pinned for callers that omit the historical layout ID."""
    if layout_id not in FULL_LAYOUT_IDS:
        raise ValueError("Expected an installed full layout")
    return Path(__file__).resolve().parent / "layouts" / f"{layout_id}-scenario.toml"


def validate_full_layout(layout: Mapping, *, version: int = 3) -> None:
    """Check the versioned roster, reference routes and unique headspace pairing."""
    from labdojo.cli.unified_world import _fail, _iter_named_entries, _req_str

    if layout.get("id") not in FULL_LAYOUT_IDS:
        _fail("InvalidConfig", "Reference layout must declare an installed full layout ID")
    devices = dict(_iter_named_entries(layout.get("devices"), section="devices",
                                      dup_error_id="DuplicateDeviceId"))
    installed = {
        device: _req_str(config.get("asset"), f"devices.{device}.asset")
        for device, config in devices.items()
    }

    headspaces = [device for device, asset in installed.items() if asset == "agilent_hs8697"]
    chromatographs = [device for device, asset in installed.items() if asset == "agilent_gc8890b"]
    if (len(headspaces) != 1 or len(chromatographs) != 1
            or layout.get("pairings") != {headspaces[0]: chromatographs[0]}):
        _fail("InvalidConfig", "Full layout requires one explicit, unambiguous headspace to GC pairing")

    assets = set(installed.values())
    catalog = set(all_instruments())
    if layout["id"] == CONNECTED_LAYOUT_ID and version >= NAMED_VERSION:
        catalog.discard("arx_x5")
    if assets != catalog:
        _fail("InvalidConfig", f"Full layout catalog mismatch. Missing {sorted(catalog - assets)}, "
              f"unknown {sorted(assets - catalog)}")
    for device in ("A", "B"):
        if installed.get(device) != "absorbance_reader":
            _fail("InvalidConfig", f"Full layout requires an absorbance_reader at {device}")

    if layout["id"] == CONNECTED_LAYOUT_ID:
        from .connected import validate_ring
        validate_ring(layout, version=version)
        return
    for device, (asset, required) in _REQUIRED_ROUTES.items():
        if installed.get(device) != asset:
            _fail("InvalidConfig", f"Full layout requires {asset} at {device}")
        params = devices[device].get("parameters", {})
        routes = params.get("routes") if isinstance(params, Mapping) else None
        for source, target in required:
            if not isinstance(routes, list) or [source, target] not in routes:
                _fail("InvalidConfig", f"Full layout requires a route on {device} from {source} to {target}")


def prepare_full(session: Session, *, seed: int) -> None:
    """Open both empty trays and schedule A's initial host occupancy on the world clock."""
    if type(seed) is not int:
        raise ValueError("Full layout preparation requires an integer seed")
    unified = getattr(session, "unified_session", None)
    if unified is None or unified.layout_id not in FULL_LAYOUT_IDS:
        raise ValueError("Full layout preparation requires a full-lab session")
    with session.lock:
        a, b = (unified.adapters[device] for device in ("A", "B"))
        if (session.world.time_us != 0 or any(
            reader.state != "idle" or reader.loaded_carrier_id is not None for reader in (a, b)
        )):
            raise ValueError("Full layout preparation requires fresh readers with empty trays")

        start_busy = a.start_host_busy
        a.open_tray()
        b.open_tray()
        start_busy(8.0 if seed % 2 == 0 else 1.0)
