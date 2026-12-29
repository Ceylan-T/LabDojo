"""Server and runtime configuration for LabDojo Validate transport drivers and HTTP service.

Supports declarative TOML and JSON configuration files, strict validation,
and adapter resolution without duplicating device or simulator state.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
import json
from math import isfinite
from pathlib import Path
import tomllib
from typing import Any

from ..contract import IdempotencyMode, IdempotencyPolicy
from ..time_manager import ALL_TIME_MODES, TimeMode
from .base import BaseCustomerAdapter, build_adapter_from_config, get_adapter
from .mapping import VALID_IDEMPOTENCY_MODES, load_adapter_config
from .synthetic_enterprise import (
    SYNTHETIC_ENTERPRISE_ADAPTER_NAME,
    build_synthetic_enterprise_adapter,
)


def _policy_override(base: IdempotencyPolicy, mode: IdempotencyMode) -> IdempotencyPolicy:
    if mode not in VALID_IDEMPOTENCY_MODES:
        raise ValueError(
            f"Unsupported idempotency_mode {mode!r}; expected one of {sorted(VALID_IDEMPOTENCY_MODES)}"
        )
    if mode == "none":
        return IdempotencyPolicy(
            mode="none",
            key_field=base.key_field,
            use_native_cli_request_id=False,
            replay_cached_receipt=False,
            reject_conflicting_payload=base.reject_conflicting_payload,
        )
    if mode == "client_request_id":
        return IdempotencyPolicy(
            mode="client_request_id",
            key_field="client_request_id",
            use_native_cli_request_id=True,
            replay_cached_receipt=True,
            reject_conflicting_payload=True,
        )
    return IdempotencyPolicy(
        mode="operation_token",
        key_field="operation_token",
        use_native_cli_request_id=False,
        replay_cached_receipt=True,
        reject_conflicting_payload=True,
    )


@dataclass(frozen=True)
class ServerConfig:
    """Configuration shared by ValidateRuntimeEngine and ValidateHTTPServer."""

    host: str = "127.0.0.1"
    port: int = 0
    state_dir: str | None = None
    adapter_name: str = SYNTHETIC_ENTERPRISE_ADAPTER_NAME
    adapter_config_path: str | None = None
    idempotency_mode: IdempotencyMode | None = None
    auth_token: str | None = None
    time_mode: TimeMode = "fast_sim"
    webhook_timeout_s: float = 2.0
    request_timeout_s: float = 10.0
    wall_scale: float = 0.01
    max_wall_delay_ms: float = 50.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.host == "localhost":
            object.__setattr__(self, "host", "127.0.0.1")
        if self.state_dir is not None and isinstance(self.state_dir, Path):
            object.__setattr__(self, "state_dir", str(self.state_dir))
        if self.adapter_config_path is not None and isinstance(self.adapter_config_path, Path):
            object.__setattr__(self, "adapter_config_path", str(self.adapter_config_path))
        validate_server_config(self)

    def state_dir_path(self) -> Path | None:
        return Path(self.state_dir) if self.state_dir is not None else None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ServerConfig:
        if not isinstance(raw, Mapping):
            raise TypeError(f"ServerConfig expects a mapping, got {type(raw).__name__}")
        data: Mapping[str, Any] = raw
        if isinstance(raw.get("server"), Mapping) and not any(
            k in raw for k in ("host", "port", "adapter_name", "state_dir", "time_mode")
        ):
            data = raw["server"]

        raw_state_dir = data.get("state_dir")
        raw_adapter_cfg = data.get("adapter_config_path")
        raw_idem = data.get("idempotency_mode")
        raw_auth = data.get("auth_token")

        return cls(
            host=str(data.get("host", "127.0.0.1")),
            port=int(data.get("port", 0)),
            state_dir=str(raw_state_dir) if raw_state_dir is not None else None,
            adapter_name=str(data.get("adapter_name", SYNTHETIC_ENTERPRISE_ADAPTER_NAME)),
            adapter_config_path=str(raw_adapter_cfg) if raw_adapter_cfg is not None else None,
            idempotency_mode=str(raw_idem) if raw_idem is not None else None,  # type: ignore[arg-type]
            auth_token=raw_auth,
            time_mode=str(data.get("time_mode", "fast_sim")),  # type: ignore[arg-type]
            webhook_timeout_s=float(data.get("webhook_timeout_s", 2.0)),
            request_timeout_s=float(data.get("request_timeout_s", 10.0)),
            wall_scale=float(data.get("wall_scale", 0.01)),
            max_wall_delay_ms=float(data.get("max_wall_delay_ms", 50.0)),
            metadata=dict(data.get("metadata", {})) if isinstance(data.get("metadata"), Mapping) else {},
        )


def validate_server_config(config: ServerConfig) -> ServerConfig:
    """Validate all ServerConfig fields strictly."""
    if config.host != "127.0.0.1":
        raise ValueError("Validate HTTP is loopback only (127.0.0.1 or localhost)")
    if isinstance(config.port, bool) or not isinstance(config.port, int) or not (0 <= config.port <= 65535):
        raise ValueError(f"ServerConfig.port must be an integer in [0, 65535], got {config.port!r}")
    if config.state_dir is not None and (not isinstance(config.state_dir, str) or not config.state_dir.strip()):
        raise ValueError("ServerConfig.state_dir must be a non-empty path string or None")
    if not isinstance(config.adapter_name, str) or not config.adapter_name.strip():
        raise ValueError("ServerConfig.adapter_name must be a non-empty string")
    if config.adapter_config_path is not None and (
        not isinstance(config.adapter_config_path, str) or not config.adapter_config_path.strip()
    ):
        raise ValueError("ServerConfig.adapter_config_path must be a non-empty path string or None")
    if config.idempotency_mode is not None and config.idempotency_mode not in VALID_IDEMPOTENCY_MODES:
        raise ValueError(
            f"ServerConfig.idempotency_mode must be None or one of {sorted(VALID_IDEMPOTENCY_MODES)}, "
            f"got {config.idempotency_mode!r}"
        )
    if config.auth_token is not None:
        token = config.auth_token
        if not isinstance(token, str):
            raise ValueError("ServerConfig.auth_token must be a string or None")
        if not token.isascii() or not token.isprintable() or token != token.strip():
            raise ValueError("ServerConfig.auth_token must be printable ASCII without surrounding spaces")
    if config.time_mode not in ALL_TIME_MODES:
        raise ValueError(
            f"ServerConfig.time_mode must be one of {ALL_TIME_MODES}, got {config.time_mode!r}"
        )
    for field_name in ("webhook_timeout_s", "request_timeout_s"):
        val = getattr(config, field_name)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not isfinite(val) or val <= 0.0:
            raise ValueError(f"ServerConfig.{field_name} must be finite and > 0, got {val!r}")
    for field_name in ("wall_scale", "max_wall_delay_ms"):
        val = getattr(config, field_name)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not isfinite(val) or val < 0.0:
            raise ValueError(f"ServerConfig.{field_name} must be finite and >= 0, got {val!r}")
    return config


def load_server_config(path: str | Path) -> ServerConfig:
    """Load and validate a ServerConfig from a TOML or JSON file."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Server config file not found: {file_path}")
    raw_text = file_path.read_text(encoding="utf-8")
    suffix = file_path.suffix.lower()
    if suffix == ".toml":
        raw = tomllib.loads(raw_text)
    elif suffix == ".json":
        raw = json.loads(raw_text)
    else:
        try:
            raw = json.loads(raw_text)
        except json.JSONDecodeError:
            raw = tomllib.loads(raw_text)

    if not isinstance(raw, dict):
        raise ValueError(f"Server config root must be a table/object: {file_path}")

    config = ServerConfig.from_dict(raw)

    # Resolve relative paths against the config file directory when applicable.
    updates: dict[str, Any] = {}
    if config.adapter_config_path is not None:
        cfg_p = Path(config.adapter_config_path)
        if not cfg_p.is_absolute():
            candidate = file_path.parent / cfg_p
            if candidate.exists():
                updates["adapter_config_path"] = str(candidate.resolve())
    if config.state_dir is not None:
        st_p = Path(config.state_dir)
        if not st_p.is_absolute():
            updates["state_dir"] = str((file_path.parent / st_p).resolve())

    if updates:
        config = replace(config, **updates)
    return config


def resolve_adapter_for_config(config: ServerConfig) -> BaseCustomerAdapter:
    """Instantiate the customer adapter described by ServerConfig.

    Preserves the strict idempotency boundary: when neither the config nor the
    adapter config enables idempotency, both native CLI dedup and adapter dedup
    remain disabled.
    """
    if config.adapter_config_path is not None:
        if config.adapter_name == SYNTHETIC_ENTERPRISE_ADAPTER_NAME:
            return build_synthetic_enterprise_adapter(
                config_path=config.adapter_config_path,
                idempotency_mode=config.idempotency_mode,
            )
        loaded_cfg = load_adapter_config(config.adapter_config_path)
        if config.idempotency_mode is not None:
            loaded_cfg = replace(
                loaded_cfg,
                idempotency=_policy_override(loaded_cfg.idempotency, config.idempotency_mode),
            )
        return build_adapter_from_config(loaded_cfg)

    if config.adapter_name == SYNTHETIC_ENTERPRISE_ADAPTER_NAME:
        return build_synthetic_enterprise_adapter(idempotency_mode=config.idempotency_mode)

    adapter = get_adapter(config.adapter_name)
    if config.idempotency_mode is not None:
        updated_cfg = replace(
            adapter.config,
            idempotency=_policy_override(adapter.config.idempotency, config.idempotency_mode),
        )
        return type(adapter)(updated_cfg)
    return adapter


__all__ = [
    "ServerConfig",
    "load_server_config",
    "resolve_adapter_for_config",
    "validate_server_config",
]
