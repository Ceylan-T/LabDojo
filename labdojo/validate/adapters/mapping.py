"""Declarative configuration loading and bidirectional customer mapping for LabDojo Validate.

This module belongs strictly to the customer-side Validate Adapter Framework
(translating external customer interfaces <-> LabDojo Validate unified contract).
It is decoupled from simulator-internal device adapters under ``labdojo/simulator/``.
"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import json
from math import isfinite
from pathlib import Path
import tomllib
from typing import Any

from ..contract import (
    ALL_ERROR_CODES,
    ALL_UNIFIED_OPS,
    CustomerAdapterConfig,
    OperationMapping,
    ParamMapping,
    UnitConversion,
)

BUILTIN_CONFIGS_DIR: Path = Path(__file__).resolve().parent / "configs"
VALID_IDEMPOTENCY_MODES: frozenset[str] = frozenset(("none", "client_request_id", "operation_token"))
VALID_VALUE_KINDS: frozenset[str] = frozenset(("raw", "device_id", "slot_id", "carrier_id", "number", "bool"))
_UNIFIED_OPS_SET: frozenset[str] = frozenset(ALL_UNIFIED_OPS)

_DEVICE_FIELDS: frozenset[str] = frozenset(("device", "device_id", "owner", "target_device"))
_SLOT_FIELDS: frozenset[str] = frozenset(("slot", "slot_id", "port_id", "to", "from_slot", "to_slot", "location", "position"))
_CARRIER_FIELDS: frozenset[str] = frozenset(("carrier", "carrier_id", "occupant", "uncertain_carrier"))


class AdapterConfigError(ValueError):
    """Raised when a declarative customer adapter configuration is malformed."""


class AdapterMappingError(ValueError):
    """Raised when bidirectional ID, parameter, or unit translation fails."""


class UnsupportedOperationError(AdapterMappingError):
    """Raised when a customer operation is unknown or explicitly unsupported."""

    def __init__(
        self,
        customer_op: str,
        *,
        customer_code: str = "ERR_OP_UNSUPPORTED",
        http_status: int = 501,
        message: str | None = None,
    ) -> None:
        self.customer_op = str(customer_op)
        self.code = "UNSUPPORTED_OPERATION"
        self.customer_code = str(customer_code)
        self.http_status = int(http_status)
        msg = message or f"Unsupported customer operation: {self.customer_op!r}"
        super().__init__(msg)


def _check_bijective(mapping: Mapping[str, str], field_name: str) -> None:
    seen: dict[str, str] = {}
    for customer_key, canonical_val in mapping.items():
        if not isinstance(customer_key, str) or not customer_key.strip():
            raise AdapterConfigError(f"{field_name} contains an empty or non-string customer key")
        if not isinstance(canonical_val, str) or not canonical_val.strip():
            raise AdapterConfigError(f"{field_name}[{customer_key!r}] must map to a non-empty string")
        if canonical_val in seen:
            raise AdapterConfigError(
                f"{field_name} is not bijective: both {seen[canonical_val]!r} and "
                f"{customer_key!r} map to {canonical_val!r}"
            )
        seen[canonical_val] = customer_key


def validate_adapter_config(
    config: CustomerAdapterConfig,
    *,
    strict_idempotency: bool = False,
) -> CustomerAdapterConfig:
    """Validate structural completeness and determinism of a CustomerAdapterConfig."""
    if not config.customer_id.strip():
        raise AdapterConfigError("customer_id must be a non-empty string")
    if not config.adapter_name.strip():
        raise AdapterConfigError("adapter_name must be a non-empty string")
    if not config.adapter_version.strip():
        raise AdapterConfigError("adapter_version must be a non-empty string")

    if config.idempotency.mode not in VALID_IDEMPOTENCY_MODES:
        raise AdapterConfigError(
            f"Unsupported idempotency.mode: {config.idempotency.mode!r}; "
            f"expected one of {sorted(VALID_IDEMPOTENCY_MODES)}"
        )
    if strict_idempotency and config.idempotency.mode == "none":
        if config.idempotency.use_native_cli_request_id or config.idempotency.replay_cached_receipt:
            raise AdapterConfigError(
                "Contradictory idempotency policy: mode='none' forbids "
                "use_native_cli_request_id=True and replay_cached_receipt=True"
            )

    _check_bijective(config.device_map, "device_map")
    _check_bijective(config.slot_map, "slot_map")
    _check_bijective(config.carrier_map, "carrier_map")

    missing_status = [code for code in ALL_ERROR_CODES if code not in config.status_code_map]
    if missing_status:
        raise AdapterConfigError(f"status_code_map is missing canonical error codes: {missing_status}")
    missing_http = [code for code in ALL_ERROR_CODES if code not in config.http_status_map]
    if missing_http:
        raise AdapterConfigError(f"http_status_map is missing canonical error codes: {missing_http}")

    for code, cust_status in config.status_code_map.items():
        if not isinstance(cust_status, str) or not cust_status.strip():
            raise AdapterConfigError(f"status_code_map[{code!r}] must be a non-empty string")
    for code, http_code in config.http_status_map.items():
        if isinstance(http_code, bool) or not isinstance(http_code, int) or not (100 <= http_code <= 599):
            raise AdapterConfigError(f"http_status_map[{code!r}] must be a valid HTTP status integer, got {http_code!r}")
    if config.http_status_map.get("UNSUPPORTED_OPERATION") != 501:
        raise AdapterConfigError(
            f"http_status_map['UNSUPPORTED_OPERATION'] must be 501, got {config.http_status_map.get('UNSUPPORTED_OPERATION')!r}"
        )

    seen_ops: set[str] = set()
    for op in config.operations:
        if not op.customer_op.strip():
            raise AdapterConfigError("OperationMapping.customer_op must be non-empty")
        if op.customer_op in seen_ops:
            raise AdapterConfigError(f"Duplicate customer_op in operations: {op.customer_op!r}")
        seen_ops.add(op.customer_op)
        if op.unified_op not in _UNIFIED_OPS_SET:
            raise AdapterConfigError(
                f"Operation {op.customer_op!r} targets unknown unified_op {op.unified_op!r}"
            )
        seen_customer_params: set[str] = set()
        for param in op.params:
            if not param.customer_name.strip() or not param.canonical_name.strip():
                raise AdapterConfigError(f"Operation {op.customer_op!r} contains empty parameter name")
            if param.customer_name in seen_customer_params:
                raise AdapterConfigError(
                    f"Operation {op.customer_op!r} defines duplicate customer parameter {param.customer_name!r}"
                )
            seen_customer_params.add(param.customer_name)
            if param.value_kind not in VALID_VALUE_KINDS:
                raise AdapterConfigError(
                    f"Operation {op.customer_op!r} param {param.customer_name!r} has invalid value_kind {param.value_kind!r}"
                )
            if param.unit is not None:
                if not isfinite(param.unit.scale) or param.unit.scale == 0.0:
                    raise AdapterConfigError(
                        f"Operation {op.customer_op!r} param {param.customer_name!r} has invalid unit scale {param.unit.scale!r}"
                    )
                if not isfinite(param.unit.offset):
                    raise AdapterConfigError(
                        f"Operation {op.customer_op!r} param {param.customer_name!r} has invalid unit offset {param.unit.offset!r}"
                    )

    return config


def load_adapter_config(
    path: str | Path,
    *,
    strict_idempotency: bool = False,
) -> CustomerAdapterConfig:
    """Load and validate a CustomerAdapterConfig from a TOML or JSON file."""
    config_path = Path(path)
    if not config_path.is_file():
        raise FileNotFoundError(f"Customer adapter config file not found: {config_path}")

    suffix = config_path.suffix.lower()
    try:
        if suffix == ".toml":
            with config_path.open("rb") as fh:
                raw = tomllib.load(fh)
        elif suffix == ".json":
            raw = json.loads(config_path.read_text(encoding="utf-8"))
        else:
            raise AdapterConfigError(
                f"Unsupported adapter config format {suffix!r} for {config_path}; expected .toml or .json"
            )
    except (tomllib.TOMLDecodeError, json.JSONDecodeError) as exc:
        raise AdapterConfigError(f"Failed to parse adapter config {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise AdapterConfigError(f"Adapter config root must be a table/object in {config_path}")

    try:
        config = CustomerAdapterConfig.from_dict(raw)
    except (KeyError, TypeError, ValueError) as exc:
        raise AdapterConfigError(f"Invalid adapter config schema in {config_path}: {exc}") from exc

    return validate_adapter_config(config, strict_idempotency=strict_idempotency)


def list_builtin_adapter_configs() -> tuple[str, ...]:
    """Return sorted names of built-in declarative customer adapter configs."""
    if not BUILTIN_CONFIGS_DIR.is_dir():
        return ()
    names = {p.stem for p in BUILTIN_CONFIGS_DIR.glob("*.toml")}
    names.update(p.stem for p in BUILTIN_CONFIGS_DIR.glob("*.json"))
    return tuple(sorted(names))


def load_builtin_adapter_config(
    name: str = "synthetic_enterprise",
    *,
    strict_idempotency: bool = False,
) -> CustomerAdapterConfig:
    """Load a built-in customer adapter config by name from adapters/configs/."""
    if not isinstance(name, str) or not name.strip():
        raise AdapterConfigError("Built-in adapter config name must be a non-empty string")
    if "/" in name or "\\" in name or ".." in name or Path(name).name != name:
        raise AdapterConfigError(f"Invalid built-in adapter config name: {name!r}")

    toml_path = BUILTIN_CONFIGS_DIR / f"{name}.toml"
    if toml_path.is_file():
        return load_adapter_config(toml_path, strict_idempotency=strict_idempotency)
    json_path = BUILTIN_CONFIGS_DIR / f"{name}.json"
    if json_path.is_file():
        return load_adapter_config(json_path, strict_idempotency=strict_idempotency)
    raise FileNotFoundError(
        f"Unknown built-in adapter config {name!r}; available: {list(list_builtin_adapter_configs())}"
    )


def _coerce_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AdapterMappingError(f"Parameter {name!r} expects a numeric value, got {type(value).__name__}")
    num = float(value)
    if not isfinite(num):
        raise AdapterMappingError(f"Parameter {name!r} must be finite, got {value!r}")
    return num


def _coerce_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise AdapterMappingError(f"Parameter {name!r} expects a boolean value, got {value!r}")


class CustomerMapper:
    """Bidirectional mapper between customer-facing identifiers/units and Validate canonical contracts."""

    def __init__(self, config: CustomerAdapterConfig) -> None:
        self._config = config
        self._device_to_canonical: dict[str, str] = dict(config.device_map)
        self._device_to_customer: dict[str, str] = {v: k for k, v in config.device_map.items()}
        self._slot_to_canonical: dict[str, str] = dict(config.slot_map)
        self._slot_to_customer: dict[str, str] = {v: k for k, v in config.slot_map.items()}
        self._carrier_to_canonical: dict[str, str] = dict(config.carrier_map)
        self._carrier_to_customer: dict[str, str] = {v: k for k, v in config.carrier_map.items()}

        self._status_code_map: dict[str, str] = dict(config.status_code_map)
        self._http_status_map: dict[str, int] = dict(config.http_status_map)
        self._customer_to_canonical_error: dict[str, str] = {}
        for canonical_code, customer_code in config.status_code_map.items():
            self._customer_to_canonical_error.setdefault(customer_code, canonical_code)

        self._op_by_customer: dict[str, OperationMapping] = {
            op.customer_op: op for op in config.operations
        }
        ops_by_unified: dict[str, list[OperationMapping]] = {}
        for op in config.operations:
            ops_by_unified.setdefault(op.unified_op, []).append(op)
        self._ops_by_unified: dict[str, tuple[OperationMapping, ...]] = {
            k: tuple(v) for k, v in ops_by_unified.items()
        }

    @property
    def config(self) -> CustomerAdapterConfig:
        return self._config

    # --- Device / Slot / Carrier bidirectional mappings ---

    def to_canonical_device(self, customer_device: str, *, strict: bool = False) -> str:
        if customer_device in self._device_to_canonical:
            return self._device_to_canonical[customer_device]
        if strict and customer_device not in self._device_to_customer:
            raise AdapterMappingError(f"Unknown customer device identifier: {customer_device!r}")
        return customer_device

    def to_customer_device(self, canonical_device: str, *, strict: bool = False) -> str:
        if canonical_device in self._device_to_customer:
            return self._device_to_customer[canonical_device]
        if strict and canonical_device not in self._device_to_canonical:
            raise AdapterMappingError(f"Unknown canonical device identifier: {canonical_device!r}")
        return canonical_device

    def to_canonical_slot(self, customer_slot: str, *, strict: bool = False) -> str:
        if customer_slot in self._slot_to_canonical:
            return self._slot_to_canonical[customer_slot]
        if strict and customer_slot not in self._slot_to_customer:
            raise AdapterMappingError(f"Unknown customer slot identifier: {customer_slot!r}")
        return customer_slot

    def to_customer_slot(self, canonical_slot: str, *, strict: bool = False) -> str:
        if canonical_slot in self._slot_to_customer:
            return self._slot_to_customer[canonical_slot]
        if strict and canonical_slot not in self._slot_to_canonical:
            raise AdapterMappingError(f"Unknown canonical slot identifier: {canonical_slot!r}")
        return canonical_slot

    def to_canonical_carrier(self, customer_carrier: str, *, strict: bool = False) -> str:
        if customer_carrier in self._carrier_to_canonical:
            return self._carrier_to_canonical[customer_carrier]
        if strict and customer_carrier not in self._carrier_to_customer:
            raise AdapterMappingError(f"Unknown customer carrier identifier: {customer_carrier!r}")
        return customer_carrier

    def to_customer_carrier(self, canonical_carrier: str, *, strict: bool = False) -> str:
        if canonical_carrier in self._carrier_to_customer:
            return self._carrier_to_customer[canonical_carrier]
        if strict and canonical_carrier not in self._carrier_to_canonical:
            raise AdapterMappingError(f"Unknown canonical carrier identifier: {canonical_carrier!r}")
        return canonical_carrier

    # --- Operation mappings ---

    def find_operation(self, customer_op: str) -> OperationMapping | None:
        return self._op_by_customer.get(customer_op)

    def is_supported_operation(self, customer_op: str) -> bool:
        mapping = self._op_by_customer.get(customer_op)
        return bool(mapping is not None and mapping.supported and mapping.unified_op != "unknown_op")

    def resolve_operation(self, customer_op: str) -> OperationMapping:
        mapping = self._op_by_customer.get(customer_op)
        if mapping is None or not mapping.supported or mapping.unified_op == "unknown_op":
            cust_code, http_status = self.map_error_code("UNSUPPORTED_OPERATION")
            raise UnsupportedOperationError(
                customer_op,
                customer_code=cust_code,
                http_status=http_status,
            )
        return mapping

    def to_unified_operation(self, customer_op: str) -> str:
        mapping = self._op_by_customer.get(customer_op)
        if mapping is None or not mapping.supported:
            return "unknown_op"
        return mapping.unified_op

    def to_customer_operation(self, unified_op: str) -> str:
        candidates = self._ops_by_unified.get(unified_op)
        if not candidates:
            return unified_op
        for candidate in candidates:
            if candidate.supported:
                return candidate.customer_op
        return candidates[0].customer_op

    # --- Error & HTTP status mappings ---

    def map_error_code(self, canonical_code: str) -> tuple[str, int]:
        if canonical_code == "UNSUPPORTED_OPERATION":
            cust = self._status_code_map.get("UNSUPPORTED_OPERATION", "ERR_OP_UNSUPPORTED")
            http_status = int(self._http_status_map.get("UNSUPPORTED_OPERATION", 501))
            return cust, http_status
        if canonical_code in self._status_code_map or canonical_code in self._http_status_map:
            cust = self._status_code_map.get(
                canonical_code,
                self._status_code_map.get("INTERNAL_ERROR", "ERR_INTERNAL"),
            )
            http_status = int(
                self._http_status_map.get(
                    canonical_code,
                    self._http_status_map.get("INTERNAL_ERROR", 500),
                )
            )
            return cust, http_status
        return (
            self._status_code_map.get("INTERNAL_ERROR", "ERR_INTERNAL"),
            int(self._http_status_map.get("INTERNAL_ERROR", 500)),
        )

    def to_canonical_error_code(self, customer_code: str, *, strict: bool = False) -> str:
        if customer_code in self._customer_to_canonical_error:
            return self._customer_to_canonical_error[customer_code]
        if customer_code in self._status_code_map:
            return customer_code
        if strict:
            raise AdapterMappingError(f"Unknown customer status code: {customer_code!r}")
        return "INTERNAL_ERROR"

    # --- Unit & parameter bidirectional conversions ---

    def convert_unit_to_canonical(self, unit: UnitConversion, value: float) -> float:
        return unit.to_canonical(_coerce_number(value, unit.customer_unit))

    def convert_unit_to_customer(self, unit: UnitConversion, value: float) -> float:
        return unit.to_customer(_coerce_number(value, unit.canonical_unit))

    def convert_param_to_canonical(self, param: ParamMapping, raw_value: Any) -> Any:
        if raw_value is None:
            return None
        kind = param.value_kind
        if kind == "device_id":
            return self.to_canonical_device(str(raw_value))
        if kind == "slot_id":
            return self.to_canonical_slot(str(raw_value))
        if kind == "carrier_id":
            return self.to_canonical_carrier(str(raw_value))
        if kind == "number":
            num = _coerce_number(raw_value, param.customer_name)
            return param.unit.to_canonical(num) if param.unit is not None else num
        if kind == "bool":
            return _coerce_bool(raw_value, param.customer_name)
        return deepcopy(raw_value)

    def convert_param_to_customer(self, param: ParamMapping, canonical_value: Any) -> Any:
        if canonical_value is None:
            return None
        kind = param.value_kind
        if kind == "device_id":
            return self.to_customer_device(str(canonical_value))
        if kind == "slot_id":
            return self.to_customer_slot(str(canonical_value))
        if kind == "carrier_id":
            return self.to_customer_carrier(str(canonical_value))
        if kind == "number":
            num = _coerce_number(canonical_value, param.canonical_name)
            return param.unit.to_customer(num) if param.unit is not None else num
        if kind == "bool":
            return _coerce_bool(canonical_value, param.canonical_name)
        return deepcopy(canonical_value)

    def to_canonical_params(
        self,
        customer_op: str,
        customer_payload: Mapping[str, Any],
        *,
        validate_required: bool = False,
    ) -> dict[str, Any]:
        """Translate a customer operation's payload into canonical Validate params."""
        op_mapping = self.resolve_operation(customer_op)
        result: dict[str, Any] = {}
        consumed_keys: set[str] = set()

        for param in op_mapping.params:
            if param.customer_name in customer_payload and customer_payload[param.customer_name] is not None:
                consumed_keys.add(param.customer_name)
                result[param.canonical_name] = self.convert_param_to_canonical(
                    param, customer_payload[param.customer_name]
                )
            elif (
                param.canonical_name != param.customer_name
                and param.canonical_name in customer_payload
                and customer_payload[param.canonical_name] is not None
            ):
                consumed_keys.add(param.canonical_name)
                raw_val = customer_payload[param.canonical_name]
                if param.value_kind in ("device_id", "slot_id", "carrier_id"):
                    result[param.canonical_name] = self.convert_param_to_canonical(param, raw_val)
                elif param.value_kind == "number":
                    result[param.canonical_name] = _coerce_number(raw_val, param.canonical_name)
                elif param.value_kind == "bool":
                    result[param.canonical_name] = _coerce_bool(raw_val, param.canonical_name)
                else:
                    result[param.canonical_name] = deepcopy(raw_val)
            elif param.default is not None:
                result[param.canonical_name] = self.convert_param_to_canonical(param, param.default)
            elif validate_required and param.required:
                raise AdapterMappingError(
                    f"Missing required parameter {param.customer_name!r} for operation {customer_op!r}"
                )

        # Preserve unknown extra fields cleanly (excluding envelope control keys)
        control_keys = {
            self._config.idempotency.key_field,
            "client_request_id",
            "caller",
        }
        for key, value in customer_payload.items():
            if key in consumed_keys or key in control_keys or key in result:
                continue
            result[key] = deepcopy(value)

        return result

    def to_customer_params(
        self,
        customer_op: str,
        canonical_params: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Reverse-translate canonical params into customer parameter names, IDs, and units."""
        op_mapping = self.resolve_operation(customer_op)
        result: dict[str, Any] = {}
        consumed_keys: set[str] = set()

        for param in op_mapping.params:
            if param.canonical_name in canonical_params and canonical_params[param.canonical_name] is not None:
                consumed_keys.add(param.canonical_name)
                result[param.customer_name] = self.convert_param_to_customer(
                    param, canonical_params[param.canonical_name]
                )

        for key, value in canonical_params.items():
            if key in consumed_keys or key in result:
                continue
            result[key] = deepcopy(value)

        return result

    # --- Result payload reverse translation ---

    def _translate_slot_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.to_customer_slot(value)
        if (
            isinstance(value, (list, tuple))
            and len(value) == 2
            and isinstance(value[0], str)
            and isinstance(value[1], str)
        ):
            combined = f"{value[0]}.{value[1]}"
            if combined in self._slot_to_customer:
                return self._slot_to_customer[combined]
            return [self.to_customer_device(value[0]), value[1]]
        return deepcopy(value)

    def translate_result_to_customer(
        self,
        result: Mapping[str, Any],
        *,
        unified_op: str | None = None,
    ) -> dict[str, Any]:
        """Recursively translate canonical device/slot/carrier IDs and units in a result payload."""
        param_by_canonical: dict[str, ParamMapping] = {}
        if unified_op is not None:
            candidates = self._ops_by_unified.get(unified_op)
            if candidates:
                for param in candidates[0].params:
                    if param.unit is not None:
                        param_by_canonical[param.canonical_name] = param

        def _translate_obj(obj: Any) -> Any:
            if isinstance(obj, Mapping):
                out: dict[str, Any] = {}
                for k, v in obj.items():
                    if k == "locations" and isinstance(v, Mapping):
                        out[k] = {
                            self.to_customer_carrier(str(cid)): (
                                self._translate_slot_value(slot) if slot is not None else None
                            )
                            for cid, slot in v.items()
                        }
                    elif k == "devices":
                        if isinstance(v, Mapping):
                            out[k] = {
                                self.to_customer_device(str(did)): _translate_obj(dval)
                                for did, dval in v.items()
                            }
                        elif isinstance(v, (list, tuple)):
                            out[k] = [
                                self.to_customer_device(item) if isinstance(item, str) else _translate_obj(item)
                                for item in v
                            ]
                        else:
                            out[k] = deepcopy(v)
                    elif k == "carriers":
                        if isinstance(v, Mapping):
                            out[k] = {
                                self.to_customer_carrier(str(cid)): _translate_obj(cval)
                                for cid, cval in v.items()
                            }
                        elif isinstance(v, (list, tuple)):
                            out[k] = [
                                self.to_customer_carrier(item) if isinstance(item, str) else _translate_obj(item)
                                for item in v
                            ]
                        else:
                            out[k] = deepcopy(v)
                    elif k == "slots":
                        if isinstance(v, Mapping):
                            out[k] = {
                                self.to_customer_slot(str(sid)): _translate_obj(sval)
                                for sid, sval in v.items()
                            }
                        elif isinstance(v, (list, tuple)):
                            out[k] = [self._translate_slot_value(item) for item in v]
                        else:
                            out[k] = deepcopy(v)
                    elif k == "candidate_slots" and isinstance(v, (list, tuple)):
                        out[k] = [self._translate_slot_value(item) for item in v]
                    elif k in _DEVICE_FIELDS and isinstance(v, str):
                        out[k] = self.to_customer_device(v)
                    elif k in _SLOT_FIELDS and v is not None:
                        out[k] = self._translate_slot_value(v)
                    elif k in _CARRIER_FIELDS and isinstance(v, str):
                        out[k] = self.to_customer_carrier(v)
                    elif k == "id" and isinstance(v, str) and v in self._carrier_to_customer:
                        out[k] = self._carrier_to_customer[v]
                    elif k in param_by_canonical and isinstance(v, (int, float)) and not isinstance(v, bool):
                        pm = param_by_canonical[k]
                        out[pm.customer_name] = self.convert_param_to_customer(pm, v)
                    else:
                        out[k] = _translate_obj(v)
                return out
            if isinstance(obj, list):
                return [_translate_obj(item) for item in obj]
            if isinstance(obj, tuple):
                return [_translate_obj(item) for item in obj]
            return deepcopy(obj)

        translated = _translate_obj(result)
        return translated if isinstance(translated, dict) else {"value": translated}


__all__ = [
    "BUILTIN_CONFIGS_DIR",
    "VALID_IDEMPOTENCY_MODES",
    "VALID_VALUE_KINDS",
    "AdapterConfigError",
    "AdapterMappingError",
    "UnsupportedOperationError",
    "CustomerMapper",
    "list_builtin_adapter_configs",
    "load_adapter_config",
    "load_builtin_adapter_config",
    "validate_adapter_config",
]
