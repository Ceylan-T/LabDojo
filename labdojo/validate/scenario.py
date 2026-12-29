"""Declarative workcell and scenario suite loaders for LabDojo Validate.

Supports TOML and JSON definitions, initial_slots overrides, and strict
validation without importing any test modules at runtime.
"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
import json
from math import isfinite
from pathlib import Path
import re
import tomllib
from typing import Any

from .contract import (
    ALL_FAULT_TYPES,
    FaultRule,
    ScenarioSpec,
    SuiteSpec,
    WorkcellSpec,
)

SCENARIOS_DIR: Path = Path(__file__).resolve().parent / "scenarios"
DEFAULT_EMPTY_WORKCELL_PATH: Path = SCENARIOS_DIR / "empty_workcell.toml"
DEFAULT_SUITE_V1_PATH: Path = SCENARIOS_DIR / "suite_v1.toml"

REQUIRED_SUITE_V1_CASE_IDS: tuple[str, ...] = (
    "normal_execution",
    "target_slot_conflict",
    "device_busy",
    "request_lost",
    "receipt_lost",
    "bad_retry",
    "async_job_timeout",
    "disconnect_reconnect",
    "service_restart",
    "late_receipt",
    "duplicate_notification",
    "concurrent_resource_contention",
    "job_cancellation",
    "unknown_interface",
    "session_isolation",
)

_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _load_structured_file(path: Path | str) -> dict[str, Any]:
    """Load a TOML or JSON file into a plain dictionary."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Validate specification file not found: {file_path}")
    raw_text = file_path.read_text(encoding="utf-8")
    suffix = file_path.suffix.lower()
    if suffix == ".toml":
        data = tomllib.loads(raw_text)
    elif suffix == ".json":
        data = json.loads(raw_text)
    else:
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            data = tomllib.loads(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"Specification root must be a table/object: {file_path}")
    return data


def _toml_key(key: str) -> str:
    if _BARE_TOML_KEY_RE.fullmatch(key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError(f"TOML float must be finite, got {value!r}")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, Mapping):
        inner = ", ".join(f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items())
        return "{ " + inner + " }"
    raise TypeError(f"Unsupported TOML value type: {type(value).__name__}")


def _emit_toml_table(lines: list[str], table: Mapping[str, Any], prefix: tuple[str, ...]) -> None:
    scalars: list[tuple[str, Any]] = []
    subtables: list[tuple[str, Mapping[str, Any]]] = []
    for key, value in table.items():
        if value is None:
            continue
        if isinstance(value, Mapping):
            subtables.append((str(key), value))
        else:
            scalars.append((str(key), value))

    if prefix and (scalars or not subtables):
        header = ".".join(_toml_key(part) for part in prefix)
        lines.append(f"[{header}]")
    for key, value in scalars:
        lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
    if prefix and (scalars or not subtables):
        lines.append("")

    for key, subtable in subtables:
        _emit_toml_table(lines, subtable, (*prefix, key))


def render_toml_document(data: Mapping[str, Any]) -> str:
    """Serialize a validated configuration mapping into canonical TOML and verify roundtrip."""
    lines: list[str] = []
    _emit_toml_table(lines, data, ())
    rendered = "\n".join(lines).rstrip() + "\n"
    parsed = tomllib.loads(rendered)
    if parsed != dict(data):
        raise ValueError("Rendered TOML failed roundtrip equivalence check")
    return rendered


def _validate_fault_rule(rule: FaultRule) -> None:
    if not rule.fault_id or rule.fault_id != rule.fault_id.strip():
        raise ValueError(f"Invalid fault_id: {rule.fault_id!r}")
    if rule.fault_type not in ALL_FAULT_TYPES:
        raise ValueError(f"Unsupported fault_type {rule.fault_type!r} in rule {rule.fault_id!r}")
    if rule.max_triggers < 0:
        raise ValueError(f"max_triggers must be >= 0 for rule {rule.fault_id!r}")
    if rule.trigger_on_call is not None and rule.trigger_on_call < 1:
        raise ValueError(f"trigger_on_call must be >= 1 for rule {rule.fault_id!r}")
    if rule.trigger_at_sim_time_s is not None and (
        not isfinite(rule.trigger_at_sim_time_s) or rule.trigger_at_sim_time_s < 0.0
    ):
        raise ValueError(f"trigger_at_sim_time_s must be finite and >= 0 for rule {rule.fault_id!r}")
    if rule.probability is not None and (
        not isfinite(rule.probability) or not (0.0 <= rule.probability <= 1.0)
    ):
        raise ValueError(f"probability must be in [0.0, 1.0] for rule {rule.fault_id!r}")


def _validate_scenario_spec(spec: ScenarioSpec) -> None:
    if (not spec.case_id or spec.case_id != spec.case_id.strip()
            or spec.case_id in (".", "..") or "/" in spec.case_id or "\\" in spec.case_id
            or "\x00" in spec.case_id):
        raise ValueError(f"Invalid scenario case_id: {spec.case_id!r}")
    seen_fault_ids: set[str] = set()
    for rule in spec.faults:
        _validate_fault_rule(rule)
        if rule.fault_id in seen_fault_ids:
            raise ValueError(f"Duplicate fault_id {rule.fault_id!r} in scenario {spec.case_id!r}")
        seen_fault_ids.add(rule.fault_id)
    for carrier_id, slot_ref in spec.initial_slots.items():
        if not isinstance(carrier_id, str) or not carrier_id.strip():
            raise ValueError(f"Invalid carrier_id in initial_slots for {spec.case_id!r}")
        if not isinstance(slot_ref, str) or not slot_ref.strip():
            raise ValueError(f"Invalid slot override for carrier {carrier_id!r} in {spec.case_id!r}")


def load_workcell_spec(path: Path | str) -> WorkcellSpec:
    """Load a standalone WorkcellSpec from a TOML or JSON file."""
    file_path = Path(path)
    raw = _load_structured_file(file_path)
    data = deepcopy(raw)
    if "layout_toml" not in data and "layout_path" in data:
        layout_path = Path(str(data["layout_path"]))
        if not layout_path.is_absolute():
            layout_path = file_path.parent / layout_path
        data["layout_toml"] = layout_path.read_text(encoding="utf-8")
    if "scenario_toml" not in data and "scenario_path" in data:
        scenario_path = Path(str(data["scenario_path"]))
        if not scenario_path.is_absolute():
            scenario_path = file_path.parent / scenario_path
        data["scenario_toml"] = scenario_path.read_text(encoding="utf-8")

    spec = WorkcellSpec.from_dict(data)
    # Validate embedded TOML documents up front so malformed configs fail closed.
    layout_doc = tomllib.loads(spec.layout_toml)
    scenario_doc = tomllib.loads(spec.scenario_toml)
    if not isinstance(layout_doc.get("devices"), Mapping):
        raise ValueError(f"Workcell {spec.workcell_id!r} layout_toml must define [devices]")
    if not isinstance(scenario_doc.get("public"), Mapping):
        raise ValueError(f"Workcell {spec.workcell_id!r} scenario_toml must define [public]")
    return spec


def default_empty_workcell_spec() -> WorkcellSpec:
    """Load the default standalone empty-carrier three-device WorkcellSpec."""
    return load_workcell_spec(DEFAULT_EMPTY_WORKCELL_PATH)


def load_suite_spec(path: Path | str | None = None) -> SuiteSpec:
    """Load a SuiteSpec from a TOML or JSON file (defaults to suite_v1.toml)."""
    suite_path = DEFAULT_SUITE_V1_PATH if path is None else Path(path)
    raw = _load_structured_file(suite_path)

    if isinstance(raw.get("workcell"), Mapping):
        workcell_raw = deepcopy(dict(raw["workcell"]))
        if "layout_toml" in workcell_raw and "scenario_toml" in workcell_raw:
            workcell = WorkcellSpec.from_dict(workcell_raw)
        elif "path" in workcell_raw:
            wc_path = Path(str(workcell_raw["path"]))
            if not wc_path.is_absolute():
                wc_path = suite_path.parent / wc_path
            workcell = load_workcell_spec(wc_path)
        else:
            workcell = default_empty_workcell_spec()
    elif raw.get("workcell_path"):
        wc_path = Path(str(raw["workcell_path"]))
        if not wc_path.is_absolute():
            wc_path = suite_path.parent / wc_path
        workcell = load_workcell_spec(wc_path)
    else:
        workcell = default_empty_workcell_spec()

    raw_scenarios = raw.get("scenarios", ())
    if not isinstance(raw_scenarios, list) or not raw_scenarios:
        raise ValueError(f"Suite file {suite_path} must declare a non-empty list of scenarios")

    scenarios: list[ScenarioSpec] = []
    seen_case_ids: set[str] = set()
    for item in raw_scenarios:
        if not isinstance(item, Mapping):
            raise ValueError(f"Each scenario entry in {suite_path} must be a table/object")
        spec = ScenarioSpec.from_dict(dict(item))
        _validate_scenario_spec(spec)
        if spec.case_id in seen_case_ids:
            raise ValueError(f"Duplicate case_id {spec.case_id!r} in suite {suite_path}")
        seen_case_ids.add(spec.case_id)
        scenarios.append(spec)

    return SuiteSpec(
        suite_id=str(raw["suite_id"]),
        title=str(raw.get("title", raw["suite_id"])),
        workcell=workcell,
        scenarios=tuple(scenarios),
        adapter_config_name=str(raw.get("adapter_config_name", "synthetic_enterprise")),
        metadata=dict(raw.get("metadata", {})),
    )


def default_suite_spec() -> SuiteSpec:
    """Load the default 15-scenario Validate Suite v1."""
    return load_suite_spec(DEFAULT_SUITE_V1_PATH)


def load_scenario_spec(
    case_id: str,
    suite_path: Path | str | None = None,
    *,
    initial_slots: Mapping[str, str] | None = None,
) -> ScenarioSpec:
    """Load a single ScenarioSpec by case_id with optional initial_slots override."""
    suite = load_suite_spec(suite_path)
    for spec in suite.scenarios:
        if spec.case_id == case_id:
            if initial_slots:
                merged_slots = {**spec.initial_slots, **{str(k): str(v) for k, v in initial_slots.items()}}
                updated = replace(spec, initial_slots=merged_slots)
                _validate_scenario_spec(updated)
                return updated
            return spec
    available = ", ".join(s.case_id for s in suite.scenarios)
    raise KeyError(f"Unknown scenario case_id {case_id!r}; available: {available}")


def apply_workcell_overrides(
    workcell: WorkcellSpec,
    *,
    initial_slots: Mapping[str, str] | None = None,
    seed: int | str | None = None,
    device_parameters: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], str, str]:
    """Apply initial_slots, seed, and device parameter overrides to a WorkcellSpec.

    Returns ``(layout_dict, scenario_dict, layout_toml, scenario_toml)`` without
    mutating the source WorkcellSpec.
    """
    layout_dict = tomllib.loads(workcell.layout_toml)
    scenario_dict = tomllib.loads(workcell.scenario_toml)

    merged_dev_params: dict[str, dict[str, Any]] = {
        str(dev_id): deepcopy(dict(params))
        for dev_id, params in workcell.device_parameters.items()
    }
    if device_parameters:
        for dev_id, params in device_parameters.items():
            merged_dev_params.setdefault(str(dev_id), {}).update(deepcopy(dict(params)))

    if merged_dev_params:
        devices = layout_dict.get("devices", {})
        for dev_id, params in merged_dev_params.items():
            if dev_id not in devices:
                raise ValueError(f"Unknown device {dev_id!r} in device_parameters override")
            existing = dict(devices[dev_id].get("parameters", {}))
            existing.update(params)
            devices[dev_id]["parameters"] = existing

    if initial_slots:
        carriers = scenario_dict.get("public", {}).get("carriers", {})
        if not isinstance(carriers, dict):
            raise ValueError("Workcell scenario_toml must define [public.carriers]")
        for carrier_id, slot_ref in initial_slots.items():
            if carrier_id not in carriers:
                raise ValueError(
                    f"initial_slots references unknown carrier {carrier_id!r}; "
                    f"declared carriers: {sorted(carriers)}"
                )
            if not isinstance(slot_ref, str) or not slot_ref.strip():
                raise ValueError(f"Invalid slot override {slot_ref!r} for carrier {carrier_id!r}")
            carriers[carrier_id]["slot"] = slot_ref.strip()

        assigned_slots: dict[str, str] = {}
        for cid, cfg in carriers.items():
            slot_val = str(cfg["slot"])
            if slot_val in assigned_slots:
                raise ValueError(
                    f"Duplicate initial slot {slot_val!r} assigned to both "
                    f"{assigned_slots[slot_val]!r} and {cid!r}"
                )
            assigned_slots[slot_val] = cid

    if seed is not None:
        if isinstance(seed, bool) or not isinstance(seed, (int, str)):
            raise ValueError(f"Scenario seed must be int or str, got {type(seed).__name__}")
        scenario_dict.setdefault("hidden", {})["seed"] = seed

    layout_toml = render_toml_document(layout_dict)
    scenario_toml = render_toml_document(scenario_dict)
    return layout_dict, scenario_dict, layout_toml, scenario_toml


__all__ = [
    "DEFAULT_EMPTY_WORKCELL_PATH",
    "DEFAULT_SUITE_V1_PATH",
    "REQUIRED_SUITE_V1_CASE_IDS",
    "SCENARIOS_DIR",
    "apply_workcell_overrides",
    "default_empty_workcell_spec",
    "default_suite_spec",
    "load_scenario_spec",
    "load_suite_spec",
    "load_workcell_spec",
    "render_toml_document",
]
