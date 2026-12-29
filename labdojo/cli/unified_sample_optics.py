"""Pure sample optical-parameter resolution for unified CLI carrier construction.

Decoupled from ``labdojo.cli.unified_world``, ``labdojo.cli.core``, and legacy
simulator internals (zero circular imports, stdlib-only).

Behavior summary:
- ``material_version < 2`` (v1) or ``blank_optics is None`` (no reader capability)
  or ``carrier_format != "microplate_96"``: preserves exact historical behavior
  (returns ``{"extinction_per_mM_cm": dict(blank_optics)}`` for v1 reader
  ``microplate_96`` and ``{}`` otherwise).
- ``material_version >= 2`` (v2+) with reader capability enabled on
  ``microplate_96``: requires an explicit ``extinction_per_mM_cm`` mapping in
  ``hidden_carrier_cfg``, validates every key against the wavelengths supported
  by installed plate readers (from ``blank_optics``), validates finite
  nonnegative numbers with at least one strictly positive value, and converts
  to the canonical ``{"extinction_per_mM_cm": dict[str, float]}`` format.
- Never infers hidden optical parameters, never reads public carrier metadata,
  and never includes hidden keys or values in error messages.
"""

from __future__ import annotations

from collections.abc import Mapping
from math import isfinite
from typing import Any

OPTICAL_KEY: str = "extinction_per_mM_cm"
READER_CARRIER_FORMAT: str = "microplate_96"


class SampleOpticsConfigError(ValueError):
    """Public configuration refusal for sample optics with zero hidden data leakage."""

    def __init__(self, error_id: str, message: str, fix: str | None = None) -> None:
        self.error_id = str(error_id)
        self.message = str(message)
        self.fix = str(fix) if fix is not None else None
        super().__init__(f"[{self.error_id}] {self.message}")
        self.__cause__ = None
        self.__context__ = None

    def payload(self) -> dict[str, str]:
        out = {
            "type": "SampleOpticsConfigError",
            "error_id": self.error_id,
            "message": self.message,
        }
        if self.fix is not None:
            out["fix"] = self.fix
        return out


def _normalize_wavelength_key(raw_key: Any) -> str | None:
    """Return canonical positive integer wavelength string, or ``None`` if invalid."""
    if type(raw_key) is int:
        return str(raw_key) if raw_key > 0 else None
    if isinstance(raw_key, str):
        if raw_key and raw_key.isascii() and raw_key.isdigit() and raw_key[0] != "0":
            return raw_key
        return None
    return None


def _supported_wavelengths(
    carrier_id: str,
    blank_optics: Mapping[str, float],
) -> frozenset[str]:
    supported: set[str] = set()
    for raw_wl in blank_optics:
        wl_key = _normalize_wavelength_key(raw_wl)
        if wl_key is None:
            raise SampleOpticsConfigError(
                "InvalidConfig",
                f"Supported reader wavelength table for carrier {carrier_id!r} contains an invalid key",
            ) from None
        supported.add(wl_key)
    if not supported:
        raise SampleOpticsConfigError(
            "InvalidConfig",
            f"No supported reader wavelengths available for carrier {carrier_id!r}",
        ) from None
    return frozenset(supported)


def optical_kwargs(
    carrier_id: str,
    carrier_format: str,
    hidden_carrier_cfg: Mapping[str, Any] | None,
    blank_optics: Mapping[str, float] | None,
    material_version: int,
) -> dict[str, Any]:
    """Return ``opt_kw`` for ``build_seeded_family_carrier`` without mutating inputs."""
    if not isinstance(carrier_id, str) or not carrier_id.strip():
        raise SampleOpticsConfigError(
            "InvalidConfig",
            "carrier_id must be a non-empty string",
        ) from None
    if not isinstance(carrier_format, str) or not carrier_format.strip():
        raise SampleOpticsConfigError(
            "InvalidConfig",
            f"carrier_format for carrier {carrier_id!r} must be a non-empty string",
        ) from None
    if type(material_version) is not int or material_version < 1:
        raise SampleOpticsConfigError(
            "InvalidConfig",
            f"material_version for carrier {carrier_id!r} must be a positive integer",
        ) from None
    if blank_optics is not None and not isinstance(blank_optics, Mapping):
        raise SampleOpticsConfigError(
            "InvalidConfig",
            f"blank_optics for carrier {carrier_id!r} must be a mapping or None",
        ) from None

    # Reader capability disabled or non-microplate_96 carrier: keep exact legacy behavior.
    if blank_optics is None or carrier_format != READER_CARRIER_FORMAT:
        return {}

    # Material v1: preserve historical blank zero-optics table unchanged.
    if material_version < 2:
        return {OPTICAL_KEY: dict(blank_optics)}

    # Material v2+: require explicit hidden extinction_per_mM_cm validated against reader wavelengths.
    supported = _supported_wavelengths(carrier_id, blank_optics)
    if hidden_carrier_cfg is None:
        raise SampleOpticsConfigError(
            "InvalidConfig",
            f"Carrier {carrier_id!r} requires explicit hidden {OPTICAL_KEY} configuration for reader optics",
            f"define hidden.carriers.{carrier_id}.{OPTICAL_KEY} with at least one positive value at a supported reader wavelength",
        ) from None
    if not isinstance(hidden_carrier_cfg, Mapping):
        raise SampleOpticsConfigError(
            "InvalidConfig",
            f"Hidden carrier configuration for {carrier_id!r} must be a mapping",
        ) from None
    if OPTICAL_KEY not in hidden_carrier_cfg or hidden_carrier_cfg[OPTICAL_KEY] is None:
        raise SampleOpticsConfigError(
            "InvalidConfig",
            f"Carrier {carrier_id!r} is missing required hidden {OPTICAL_KEY} configuration",
            f"define hidden.carriers.{carrier_id}.{OPTICAL_KEY} for supported reader wavelengths",
        ) from None

    raw_table = hidden_carrier_cfg[OPTICAL_KEY]
    if not isinstance(raw_table, Mapping) or len(raw_table) == 0:
        raise SampleOpticsConfigError(
            "InvalidConfig",
            f"Carrier {carrier_id!r} hidden {OPTICAL_KEY} must be a non-empty mapping",
        ) from None

    parsed: dict[str, float] = {}
    for raw_key, raw_val in raw_table.items():
        wl_key = _normalize_wavelength_key(raw_key)
        if wl_key is None:
            raise SampleOpticsConfigError(
                "InvalidConfig",
                f"Carrier {carrier_id!r} hidden {OPTICAL_KEY} contains an invalid wavelength key",
            ) from None
        if wl_key in parsed:
            raise SampleOpticsConfigError(
                "InvalidConfig",
                f"Carrier {carrier_id!r} hidden {OPTICAL_KEY} contains duplicate wavelength keys",
            ) from None
        if wl_key not in supported:
            raise SampleOpticsConfigError(
                "InvalidConfig",
                f"Carrier {carrier_id!r} hidden {OPTICAL_KEY} contains a wavelength unsupported by installed plate readers",
            ) from None
        if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
            raise SampleOpticsConfigError(
                "InvalidConfig",
                f"Carrier {carrier_id!r} hidden {OPTICAL_KEY} values must be finite nonnegative numbers",
            ) from None
        fval = float(raw_val)
        if not isfinite(fval) or fval < 0.0:
            raise SampleOpticsConfigError(
                "InvalidConfig",
                f"Carrier {carrier_id!r} hidden {OPTICAL_KEY} values must be finite nonnegative numbers",
            ) from None
        parsed[wl_key] = 0.0 if fval == 0.0 else fval

    if not any(v > 0.0 for v in parsed.values()):
        raise SampleOpticsConfigError(
            "InvalidConfig",
            f"Carrier {carrier_id!r} hidden {OPTICAL_KEY} must include at least one positive extinction coefficient",
        ) from None

    ordered = {k: parsed[k] for k in sorted(parsed, key=int)}
    return {OPTICAL_KEY: ordered}


__all__ = [
    "OPTICAL_KEY",
    "READER_CARRIER_FORMAT",
    "SampleOpticsConfigError",
    "optical_kwargs",
]
