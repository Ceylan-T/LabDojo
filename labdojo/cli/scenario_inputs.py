"""Read LabWorld input documents without losing the bytes used in replay."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from stat import S_ISREG
import tomllib
from typing import Any, NoReturn


class UnifiedWorldConfigError(ValueError):
    """Structured public configuration refusal with zero hidden values or raw provider chains."""

    def __init__(self, error_id: str, message: str, fix: str | None = None) -> None:
        self.error_id = str(error_id)
        self.message = str(message)
        self.fix = str(fix) if fix is not None else None
        super().__init__(f"[{self.error_id}] {self.message}")
        self.__cause__ = None
        self.__context__ = None

    def payload(self) -> dict[str, str]:
        out = {"type": "UnifiedWorldConfigError", "error_id": self.error_id, "message": self.message}
        if self.fix is not None:
            out["fix"] = self.fix
        return out


def _fail(error_id: str, message: str, fix: str | None = None) -> NoReturn:
    raise UnifiedWorldConfigError(error_id, message, fix)


def _canonical_sha256(value: Any) -> str:
    encoded: str | None = None
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        encoded = None
    if encoded is None:
        _fail("InvalidConfig", "Configuration is not JSON-serializable")
    return sha256(encoded.encode("utf-8")).hexdigest()


def expand_preview_scenario(data):
    """Expand a fresh working copy only after binding the original replay inputs."""
    public = data.get("public")
    if not isinstance(public, dict) or public.get("world") != "unified":
        return data
    if "simulation_seed" not in public and "initial_carriers" not in public:
        return data
    seed = public.get("simulation_seed")
    if type(seed) is not int or seed < 0 or "hidden" in data:
        _fail("InvalidConfig", "Specify one nonnegative simulation_seed without a hidden table")
    data["hidden"] = {"seed": public.pop("simulation_seed"), "carriers": public.pop("initial_carriers", {})}
    return data


def load_raw_toml(source: Path | str | bytes | Mapping[str, Any], *, label: str = "config") -> tuple[dict[str, Any], str]:
    """Load raw TOML from a Path, raw TOML string/bytes, or mapping without mutating caller input."""
    if source is None:
        _fail("MissingConfig", f"Missing required raw {label} configuration")
    if isinstance(source, Mapping):
        if not source:
            _fail("MissingConfig", f"Empty {label} mapping")
        copied = deepcopy(dict(source))
        return copied, _canonical_sha256(copied)
    if isinstance(source, Path):
        if "\0" in str(source):
            _fail("InvalidConfig", f"Invalid {label} path")
        try:
            if not S_ISREG(source.stat().st_mode):
                _fail("InvalidConfig", f"{label} path is not a regular file")
            raw_bytes = source.read_bytes()
        except FileNotFoundError:
            _fail("MissingConfig", f"{label} file not found")
        except OSError:
            _fail("InvalidConfig", f"Cannot read {label} file")
    elif isinstance(source, bytes):
        raw_bytes = source
    elif isinstance(source, str):
        raw_bytes = source.encode("utf-8")
    else:
        _fail("InvalidConfig", f"{label} must be a Path, raw TOML string/bytes, or mapping, got {type(source).__name__}")
    if not raw_bytes.strip():
        _fail("MissingConfig", f"Empty raw {label} TOML content")
    parsed: dict[str, Any] | None = None
    try:
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        parsed = None
    if parsed is None:
        _fail("InvalidToml", f"Failed to parse {label} TOML")
    return parsed, sha256(raw_bytes).hexdigest()
