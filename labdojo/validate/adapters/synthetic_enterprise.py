"""Thin customer-side Validate adapter for the synthetic enterprise empty-carrier workcell.

Demonstrates the intended enterprise onboarding pattern: declarative TOML
configuration plus a thin ``BaseCustomerAdapter`` subclass registered in
``AdapterRegistry``, with zero modifications to Validate core or simulator code.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from ..contract import (
    CustomerAdapterConfig,
    IdempotencyMode,
    IdempotencyPolicy,
    OperationResponse,
)
from .base import BaseCustomerAdapter, register_adapter
from .mapping import (
    VALID_IDEMPOTENCY_MODES,
    load_adapter_config,
    load_builtin_adapter_config,
)

SYNTHETIC_ENTERPRISE_ADAPTER_NAME: str = "synthetic_enterprise"


class SyntheticEnterpriseAdapter(BaseCustomerAdapter):
    """Customer-side adapter for the synthetic enterprise laboratory interface."""

    def __init__(
        self,
        config: CustomerAdapterConfig | None = None,
        *,
        validate: bool = True,
    ) -> None:
        resolved = config if config is not None else load_builtin_adapter_config(SYNTHETIC_ENTERPRISE_ADAPTER_NAME)
        super().__init__(resolved, validate=validate)

    def after_translate_response(
        self,
        response: OperationResponse,
        translated: dict[str, Any],
    ) -> dict[str, Any]:
        _ = response
        out = dict(translated)
        out["adapter_name"] = self.adapter_name
        out["protocol"] = str(self.config.metadata.get("protocol", "synthetic_enterprise_v1"))
        return out


def _policy_for_mode(base: IdempotencyPolicy, mode: IdempotencyMode) -> IdempotencyPolicy:
    if mode not in VALID_IDEMPOTENCY_MODES:
        raise ValueError(
            f"Unsupported idempotency_mode: {mode!r}; expected one of {sorted(VALID_IDEMPOTENCY_MODES)}"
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


def build_synthetic_enterprise_adapter(
    config_path: str | Path | None = None,
    *,
    idempotency_mode: IdempotencyMode | None = None,
) -> SyntheticEnterpriseAdapter:
    """Build a SyntheticEnterpriseAdapter from a custom config path or the built-in TOML.

    Args:
        config_path: Optional path to a TOML or JSON CustomerAdapterConfig file.
            Defaults to the built-in ``synthetic_enterprise.toml``.
        idempotency_mode: Optional explicit override for ``config.idempotency.mode``
            (``"none"``, ``"client_request_id"``, or ``"operation_token"``).
            When omitted, preserves the declarative config setting (default ``"none"``).
    """
    config = (
        load_adapter_config(config_path)
        if config_path is not None
        else load_builtin_adapter_config(SYNTHETIC_ENTERPRISE_ADAPTER_NAME)
    )
    if idempotency_mode is not None:
        config = replace(config, idempotency=_policy_for_mode(config.idempotency, idempotency_mode))
    return SyntheticEnterpriseAdapter(config)


register_adapter(
    SYNTHETIC_ENTERPRISE_ADAPTER_NAME,
    build_synthetic_enterprise_adapter,
    replace=True,
)


__all__ = [
    "SYNTHETIC_ENTERPRISE_ADAPTER_NAME",
    "SyntheticEnterpriseAdapter",
    "build_synthetic_enterprise_adapter",
]
