"""Public start_operation contract for generic LabWorld workcell stations."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from functools import cache
from math import isfinite
import re
from typing import Any

from labdojo.simulator.device_commands import ValidationError

from .units import MAX_TIME_US, parse_quantity, to_seconds


_OPERATION_KEYS = ("operation", "op")
_TOP_LEVEL_KEYS = (*_OPERATION_KEYS, "arguments")
_DURATION = {"type": "number", "unit": "s", "minimum": 1e-6, "maximum": to_seconds(MAX_TIME_US)}
_EFFICIENCY = {"type": "number", "exclusiveMinimum": 0.0, "maximum": 1.0}
_HUMIDITY = {"type": "number", "minimum": 0.0, "maximum": 1.0}
_WELL = {"type": "string", "pattern": r"[A-H](?:[1-9]|1[0-2])"}
_POSITION = {"type": "string", "pattern": r"(?:[1-9]|[12][0-9]|30)"}
_WELLS = {"well": _WELL, "wells": {"type": "array", "items": _WELL, "minItems": 1, "uniqueItems": True}}


def _number(low: float, high: float, unit: str, *, kind: str = "number") -> dict[str, Any]:
    return {"type": kind, "unit": unit, "minimum": low, "maximum": high}


def _choice(*values: str) -> dict[str, Any]:
    return {"type": "string", "enum": list(values)}


@dataclass(frozen=True)
class _Operation:
    names: tuple[str, ...]
    slots: tuple[str, ...]
    controls: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    material: Mapping[str, dict[str, Any]] = field(default_factory=dict)

    def arguments(self) -> dict[str, dict[str, Any]]:
        return {"slot_id": _choice(*self.slots), "duration_s": _DURATION, **self.controls}


@cache
def _operations() -> dict[str, _Operation]:
    # Catalogs stay lazy so importing the CLI contract does not register instrument models.
    from labdojo.simulator.compound_management.constants import P
    from labdojo.simulator.pellet_devices import centrifuge_5910ri_catalog
    from labdojo.simulator.plate_devices import load_catalog

    catalog = load_catalog()
    washer = catalog["plate_washer"]["parameters"]
    incubator = catalog["plate_incubator"]["parameters"]
    heated_shaker = catalog["incubated_shaker"]["parameters"]
    centrifuge = catalog["centrifuge"]["parameters"]
    refrigerated = centrifuge_5910ri_catalog()["parameters"]
    wash_volume = _number(washer["min_dispense_ul"], washer["max_dispense_ul"], "µL", kind="integer")
    wash_volume["multipleOf"] = washer["dispense_increment_ul"]
    return {
        "plate_shaker": _Operation(("shake_plate", "shake", "resuspend", "mix"), ("nest",), {
            "resuspend_efficiency": _EFFICIENCY,
        }),
        "incubated_shaker": _Operation(("shake_plate", "shake", "resuspend", "mix"), ("platform",), {
            "resuspend_efficiency": _EFFICIENCY,
            "temperature_c": _number(heated_shaker["min_temperature_c"], heated_shaker["max_temperature_c"], "°C"),
        }),
        "plate_incubator": _Operation(("incubate_plate", "incubate"), ("shelf",), {
            "temperature_c": _number(incubator["min_temperature_c"], incubator["max_temperature_c"], "°C"),
            "relative_humidity": _HUMIDITY,
        }),
        "centrifuge": _Operation(("spin_plate", "spin"), ("rotor",), {
            "rcf_g": _number(1.0, centrifuge["plate_rotor_max_rcf_g"], "×g"),
        }),
        "centrifuge_5910ri": _Operation(("spin", "spin_plate"), ("rotor_a", "rotor_b"), {
            "rcf_g": _number(1.0, refrigerated["plate_rotor_max_rcf_g"], "×g"),
            "temperature_c": _number(refrigerated["min_temperature"], refrigerated["max_temperature"], "°C"),
        }),
        "cell_imager": _Operation(("capture_cells",), ("nest",)),
        "rgb_imager": _Operation(("capture_rgb", "start_capture", "capture"), ("nest",), material=_WELLS),
        "vacuum_concentrator": _Operation(("vacuum_evaporation",), tuple(map(str, range(1, 7))), {
            "temperature_c": _number(*P("mivac.temperature_range_c"), "°C"),
        }),
        "plate_sealer": _Operation(("seal_plate", "seal"), ("carrier",), {"seal": _choice("sealed", "foil")}),
        "plate_peeler": _Operation(("peel_plate", "peel"), ("nest",), {"seal": _choice("none")}),
        "tube_decapper": _Operation(("decap_cycle", "decap", "recap"), ("tube",), {"seal": _choice("none", "sealed")}),
        "plate_washer": _Operation(("wash_plate", "wash"), ("nest",), material={
            **_WELLS, "cycles": _number(washer["min_cycles"], washer["max_cycles"], "1", kind="integer"),
            "volume_ul": wash_volume,
        }),
        "powder_dosing_station": _Operation(("powder_dose", "dose_powder", "dose"), ("autosampler",), material={
            "positions": {"type": "array", "items": _POSITION, "minItems": 1, "uniqueItems": True},
            "target_quantity": _number(*P("quantos.target_range_mg"), "mg"),
            "tolerance": _number(*P("quantos.tolerance_range_percent"), "%"),
            "tolerance_mode": _choice("+/-", "0/+"),
        }),
    }


def action_schema(asset: str) -> dict[str, Any] | None:
    """Return the single start_operation schema for a modeled asset, if available."""
    operation = _operations().get(asset) if isinstance(asset, str) else None
    if operation is None:
        return None
    name = _choice(*operation.names) | {"required": False}
    fields = {**operation.arguments(), **operation.material, "operation": name, "op": name}
    if operation.material:
        fields["params"] = {"type": "object", "properties": operation.material, "additionalProperties": False}
    return deepcopy({
        "description": f"Start {operation.names[0]} on {asset}. Specify operation exactly once.",
        "arguments": {
            "operation": name, "op": name,
            "arguments": {"type": "object", "required": False, "properties": fields, "additionalProperties": False},
        },
        "preconditions": "device idle, required carriers seated, and any access door closed",
        "synchronous": False,
        "budget": ["actions"],
    })


def _object(value: Any, name: str) -> dict:
    if not isinstance(value, Mapping):
        raise ValidationError(name, f"{name} must be an object", "provide an object with documented parameters")
    return dict(value)


def _allow_only(values: Mapping, fields, location: str) -> None:
    for key in values:
        if key not in fields:
            raise ValidationError(
                key if isinstance(key, str) else location, f"Unexpected field {key!r} in {location}",
                "use parameters shown by describe for this operation",
            )


def _value(key: str, value: Any, spec: Mapping[str, Any]) -> Any:
    kind = spec["type"]
    if kind == "array":
        if not isinstance(value, list) or not value:
            raise ValidationError(key, f"{key} must be a nonempty array", "provide an array of positions")
        positions = [_value(key, item, spec["items"]) for item in value]
        if len(set(positions)) != len(positions):
            raise ValidationError(key, f"{key} must contain distinct positions", "remove repeated positions")
        return positions
    if kind == "string":
        if isinstance(value, str) and (
            (value in spec["enum"] if "enum" in spec else re.fullmatch(spec["pattern"], value))
        ):
            return value
        expected = ", ".join(spec["enum"]) if "enum" in spec else spec["pattern"]
        raise ValidationError(key, f"Invalid {key}", f"use {expected}")
    if type(value) not in ((int,) if kind == "integer" else (int, float)) or (
        isinstance(value, float) and not isfinite(value)
    ):
        raise ValidationError(key, f"{key} must be a finite {kind}", f"provide a {kind}")
    if value < spec.get("minimum", -float("inf")) or value > spec["maximum"] or value <= spec.get("exclusiveMinimum", -float("inf")):
        raise ValidationError(key, f"{key} is outside its supported range", "use the range shown by describe")
    if "multipleOf" in spec and value % spec["multipleOf"]:
        raise ValidationError(key, f"{key} must use a supported increment", f"use multiples of {spec['multipleOf']}")
    if key == "duration_s":
        return parse_quantity(value, "s", parameter=key, minimum=spec["minimum"], maximum=spec["maximum"])
    return value


def operation_kwargs(asset: str, values: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize a public request to WorldWorkcellStationAdapter.start_operation kwargs."""
    operation = _operations().get(asset) if isinstance(asset, str) else None
    if operation is None:
        raise ValidationError(
            "operation", f"start_operation is unavailable for {asset!r}", "use a documented device action",
        )
    values = _object(values, "request")
    _allow_only(values, _TOP_LEVEL_KEYS, "request")
    arguments = _object(values.get("arguments", {}), "arguments")
    requested = [source[key] for source in (values, arguments) for key in _OPERATION_KEYS if key in source]
    if len(requested) != 1:
        raise ValidationError(
            "operation", "Specify exactly one operation in the request or arguments", "select one operation once",
        )
    name = _value("operation", requested[0], _choice(*operation.names))

    fields = operation.arguments()
    material = operation.material
    allowed = fields.keys() | material.keys() | set(_OPERATION_KEYS)
    if material:
        allowed.add("params")
    _allow_only(arguments, allowed, "arguments")

    params = _object(arguments.get("params", {}), "params")
    _allow_only(params, material, "params")
    for key in material:
        if key in arguments:
            if key in params:
                raise ValidationError(key, f"Duplicate {key} in arguments and params", "specify the parameter once")
            params[key] = arguments[key]
    if "well" in params and "wells" in params:
        raise ValidationError("wells", "Both well and wells were specified", "use well or wells")

    kwargs: dict[str, Any] = {"op": operation.names[0], "slot_id": operation.slots[0]}
    kwargs.update({key: _value(key, arguments[key], spec) for key, spec in fields.items() if key in arguments})
    if params:
        kwargs["params"] = {key: _value(key, value, material[key]) for key, value in params.items()}

    if asset == "tube_decapper":
        implied = {"decap": "none", "recap": "sealed"}.get(name)
        seal = kwargs.get("seal", implied)
        if seal is None or (implied is not None and seal != implied):
            raise ValidationError("seal", "Select one target seal for the cap cycle", "use decap, recap, or set seal")
        kwargs["seal"] = seal
    return kwargs
