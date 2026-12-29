"""Explicit CLI action bindings for existing specialized LabWorld adapters."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .errors import UnsupportedAction


_BATCH1 = ("unchained_sunscreen", "unchained_lunatic", "unchained_stunner")
_BATCH2 = ("unchained_aunty", "malvern_peaqdsc_automated", "hte_96well_reactor")
ASSETS = (*_BATCH1, *_BATCH2, "ignite")


def attach(
    world: Any,
    asset: str,
    *,
    device_id: str,
    seed: int | str,
    ambient_c: float,
    public_meta: Mapping[str, Any] | None,
    hidden_meta: Mapping[str, Any] | None,
    faults: Mapping[int, str] | None,
) -> Any:
    """Attach a dedicated adapter using its native slot and clock registration."""
    if asset not in ASSETS:
        raise ValueError(f"Unknown specialized asset {asset!r}")
    if faults:
        raise ValueError(f"{asset} specialized adapter does not accept scheduled faults")

    config = {
        "world": world,
        "device_id": device_id,
        "public_meta": public_meta,
        "hidden_meta": hidden_meta,
    }
    if asset in _BATCH1:
        from labdojo.simulator.world_sbs_batch1_adapters import create_sbs_batch1_adapter

        return create_sbs_batch1_adapter(asset, seed=seed, temperature_c=ambient_c, **config)
    if asset in _BATCH2:
        from labdojo.simulator.world_sbs_batch2_adapters import create_sbs_batch2_adapter

        from .unified_family_registry import _seed_to_int

        return create_sbs_batch2_adapter(asset, seed=_seed_to_int(seed), ambient_c=ambient_c, **config)

    from labdojo.simulator.world_ignite_adapter import WorldNanoAssemblrAdapter

    return WorldNanoAssemblrAdapter(seed=seed, temperature_c=ambient_c, **config)


@dataclass(frozen=True)
class _Action:
    method: str
    schema: dict[str, Any]


def _action(
    method: str,
    description: str,
    *,
    preconditions: str = "device idle",
    synchronous: bool = True,
    **arguments: dict[str, Any],
) -> _Action:
    return _Action(method, {
        "description": description,
        "arguments": arguments,
        "preconditions": preconditions,
        "synchronous": synchronous,
        "budget": ["actions"],
    })


def _job(method: str, description: str, preconditions: str, **arguments: dict[str, Any]) -> _Action:
    return _action(method, description, preconditions=preconditions, synchronous=False, **arguments)


_STRING = {"type": "string", "required": True}
_WELL = {"type": "string", "required": False}
_WELLS = {"type": "array", "required": True, "items": {"type": "string"}}
_NUMBER = {"type": "number", "required": False}
_POSITIVE = {**_NUMBER, "minimum": 1e-6}
_PLATE_MODE = {**_WELL, "enum": ["standard", "high"]}
_APPLICATION = {**_WELL, "enum": ["dsDNA", "RNA", "protein"]}
_CLOSED = "device idle and access closed"
_PLATE_SEATED = f"{_CLOSED} and a compatible plate seated"

_COMMON = {
    "open_access": _action("open_access", "Open sample access."),
    "close_access": _action("close_access", "Close sample access."),
    "recover": _action("recover", "Clear the device fault.", preconditions="device faulted"),
}

_ACTIONS = {
    "unchained_sunscreen": {
        "prime_system": _job("prime_system", "Start a simulated system prime.", _CLOSED, volume_ul=_POSITIVE),
        "wash_circuit": _job("wash_circuit", "Start a simulated circuit wash.", _CLOSED),
    },
    "unchained_lunatic": {
        "blank_uv": _job("blank_uv", "Start a UV blank reading.", _PLATE_SEATED,
                         well=_WELL, plate_mode=_PLATE_MODE, application=_APPLICATION),
        "measure_uv": _job("measure_uv", "Start UV readings on the specified wells.", _PLATE_SEATED,
                           wells=_WELLS, plate_mode=_PLATE_MODE, application=_APPLICATION),
    },
    "unchained_stunner": {
        "blank_uv": _job("blank_uv", "Start a UV blank reading.", _PLATE_SEATED,
                         well=_WELL, application=_APPLICATION),
        "measure_uv": _job("measure_lnp_qc", "Start UV readings on the specified wells.", _PLATE_SEATED,
                           wells=_WELLS, application=_APPLICATION),
    },
    "unchained_aunty": {
        "run_tm_tagg": _job("run_tm_tagg", "Start a simulated thermal stability measurement.", _PLATE_SEATED,
                            wells=_WELLS, start_c=_NUMBER, end_c=_NUMBER, ramp_c_min=_POSITIVE),
    },
    "malvern_peaqdsc_automated": {
        "wash_cell": _job("wash_cell", "Start a simulated cell wash.", _CLOSED),
        "run_scan": _job("run_scan", "Start a simulated DSC measurement of a seated well.", _PLATE_SEATED,
                         slot_id=_STRING, well=_STRING, start_c=_NUMBER, end_c=_NUMBER, scan_rate_c_h=_POSITIVE),
    },
    "hte_96well_reactor": {
        "open_access": _action("open_lid", "Release and open the compression lid."),
        "close_access": _action("close_lid", "Close and secure the compression lid."),
        "cool_down": _job("cool_down", "Cool the simulated block to ambient.", _PLATE_SEATED, duration_s=_POSITIVE),
        "sample_well_to_plate": _action(
            "sample_well_to_plate", "Transfer liquid from the seated block plate to a destination well.",
            preconditions="device idle, block cool, and lid open",
            source_well=_STRING, dst_carrier_id=_STRING, dst_well=_STRING,
            volume_ul={**_POSITIVE, "required": True},
        ),
    },
    "ignite": {
        "load_cartridge": _action("load_cartridge", "Register a simulated cartridge.",
                                  preconditions="device idle and lid open", cartridge_id=_STRING),
        "verify_cartridge": _action("verify_cartridge", "Verify the simulated cartridge.",
                                    preconditions="device idle, lid closed, and cartridge installed"),
        "eject_cartridge": _action("eject_cartridge", "Eject the simulated cartridge.",
                                   preconditions="device idle and lid open"),
        "prime_lines": _job("prime_lines", "Start a simulated line prime.",
                           "device idle, lid closed, cartridge installed, and inlet carriers seated"),
        "purge_bubbles": _job("purge_bubbles", "Start a simulated line purge.",
                              "device idle, lid closed, cartridge installed, and inlet carriers seated"),
    },
}


def _actions(asset: str) -> dict[str, _Action]:
    return {**_COMMON, **_ACTIONS[asset]} if asset in _ACTIONS else {}


def action_schemas(asset: str) -> dict[str, dict[str, Any]]:
    """Return an independent copy of the public declarations for an asset."""
    return {name: deepcopy(action.schema) for name, action in _actions(asset).items()}


def invoke(adapter: Any, asset: str, action: str, values: Mapping[str, Any]) -> dict[str, Any]:
    """Invoke one whitelisted method and return its public receipt."""
    from .unified_family_dispatch import normalize_family_call_arguments

    binding = _actions(asset).get(action)
    if binding is None or adapter.asset_id != asset:
        raise UnsupportedAction(f"Unsupported specialized action {action!r} for {asset!r}")
    args = normalize_family_call_arguments(binding.schema, values)
    if asset == "unchained_stunner" and action == "measure_uv":
        args["mode"] = "uv_only"
    method = getattr(adapter, binding.method)
    result = method(**args)
    if action == "sample_well_to_plate":
        return result.inspect()
    return result


__all__ = ["ASSETS", "attach", "action_schemas", "invoke"]
