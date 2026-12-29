"""Customer-side Validate Adapter Framework base class and extensible registry.

Boundary separation:
- This package (``labdojo.validate.adapters``) implements **customer-side
  interface adapters** that translate external enterprise scheduler protocols,
  IDs, units, status codes, and idempotency policies into LabDojo Validate's
  unified ``OperationRequest`` / ``OperationResponse`` contract.
- Simulator-internal device adapters (such as ``WorldPlateShakerAdapter``,
  ``WorldAbsorbanceReaderAdapter``, and ``WorldKBFAdapter`` under
  ``labdojo/simulator/``) model internal virtual hardware behavior and remain
  strictly separate from customer interface adapters.

Onboarding a new enterprise customer requires only a declarative adapter config
file plus an optional thin ``BaseCustomerAdapter`` subclass registered in
``AdapterRegistry``, with zero edits to Validate or simulator core modules.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

from ..contract import (
    CustomerAdapterConfig,
    IdempotencyPolicy,
    LifecycleFlags,
    OperationError,
    OperationRequest,
    OperationResponse,
    TransportKind,
)
from .mapping import (
    CustomerMapper,
    load_adapter_config,
    validate_adapter_config,
)

AdapterFactory = Callable[..., "BaseCustomerAdapter"]


class BaseCustomerAdapter:
    """Base implementation of CustomerAdapterProtocol driven by CustomerAdapterConfig."""

    def __init__(
        self,
        config: CustomerAdapterConfig,
        *,
        validate: bool = True,
    ) -> None:
        if validate:
            validate_adapter_config(config, strict_idempotency=False)
        self._config = config
        self._mapper = CustomerMapper(config)

    @property
    def config(self) -> CustomerAdapterConfig:
        return self._config

    @property
    def mapper(self) -> CustomerMapper:
        return self._mapper

    @property
    def customer_id(self) -> str:
        return self._config.customer_id

    @property
    def adapter_name(self) -> str:
        return self._config.adapter_name

    @property
    def adapter_version(self) -> str:
        return self._config.adapter_version

    @property
    def config_digest(self) -> str:
        return self._config.digest()

    # --- Explicit Idempotency Semantics (Hard Boundary) ---

    def idempotency_policy(self) -> IdempotencyPolicy:
        return self._config.idempotency

    def should_use_native_cli_request_id(self) -> bool:
        """Return True ONLY when customer interface declares idempotency and opts into native CLI dedup.

        When ``config.idempotency.mode == "none"``, this MUST return False so
        native CLI ``--request-id`` deduplication never masks buggy scheduler retries.
        """
        policy = self._config.idempotency
        if policy.mode == "none":
            return False
        return bool(policy.use_native_cli_request_id)

    def should_deduplicate_in_adapter(self) -> bool:
        """Return True ONLY when customer interface declares idempotency and enables adapter receipt replay.

        When ``config.idempotency.mode == "none"``, this MUST return False so
        the adapter never silently deduplicates on behalf of a non-idempotent interface.
        """
        policy = self._config.idempotency
        if policy.mode == "none":
            return False
        return bool(policy.replay_cached_receipt)

    def extract_idempotency_key(
        self,
        customer_payload: Mapping[str, Any],
        *,
        client_request_id: str | None = None,
    ) -> str | None:
        """Extract the active idempotency key when idempotency is enabled, or None when mode == 'none'."""
        policy = self._config.idempotency
        if policy.mode == "none":
            return None
        if policy.key_field in customer_payload and customer_payload[policy.key_field] is not None:
            return str(customer_payload[policy.key_field])
        if client_request_id is not None:
            return str(client_request_id)
        return None

    # --- Coverage & Extension Hooks ---

    def is_supported_operation(self, customer_op: str) -> bool:
        return self._mapper.is_supported_operation(customer_op)

    def supported_customer_operations(self) -> tuple[str, ...]:
        return tuple(
            op.customer_op
            for op in self._config.operations
            if op.supported and op.unified_op != "unknown_op"
        )

    def unsupported_customer_operations(self) -> tuple[str, ...]:
        return tuple(
            op.customer_op
            for op in self._config.operations
            if (not op.supported) or op.unified_op == "unknown_op"
        )

    def coverage_manifest(self) -> dict[str, Any]:
        """Return a machine-readable boundary manifest of covered vs unsupported customer operations."""
        return {
            "customer_id": self._config.customer_id,
            "adapter_name": self._config.adapter_name,
            "adapter_version": self._config.adapter_version,
            "config_digest": self._config.digest(),
            "idempotency": {
                **self._config.idempotency.to_dict(),
                "effective_use_native_cli_request_id": self.should_use_native_cli_request_id(),
                "effective_deduplicate_in_adapter": self.should_deduplicate_in_adapter(),
            },
            "mapped_devices": dict(self._config.device_map),
            "mapped_slots": dict(self._config.slot_map),
            "mapped_carriers": dict(self._config.carrier_map),
            "supported_operations": list(self.supported_customer_operations()),
            "unsupported_operations": list(self.unsupported_customer_operations()),
            "http_routes": [
                {
                    "customer_op": op.customer_op,
                    "unified_op": op.unified_op,
                    "http_method": op.http_method,
                    "http_path": op.http_path,
                    "default_async": op.default_async,
                    "supported": op.supported,
                }
                for op in self._config.operations
            ],
        }

    def before_translate_request(
        self,
        customer_op: str,
        customer_payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Hook for thin customer subclasses to normalize raw customer payloads."""
        _ = customer_op
        return customer_payload

    def after_translate_response(
        self,
        response: OperationResponse,
        translated: dict[str, Any],
    ) -> dict[str, Any]:
        """Hook for thin customer subclasses to decorate translated customer responses."""
        _ = response
        return translated

    # --- Unsupported Operation Explicit Error Helpers ---

    def build_unsupported_operation_error(self, customer_op: str) -> OperationError:
        """Build an explicit UNSUPPORTED_OPERATION (HTTP 501) error for unknown/uncovered operations."""
        customer_code, http_status = self.map_error_code("UNSUPPORTED_OPERATION")
        return OperationError(
            code="UNSUPPORTED_OPERATION",
            message=f"Operation {customer_op!r} is not supported by adapter {self._config.adapter_name!r}",
            customer_code=customer_code,
            http_status=http_status,
            retryable=False,
            fix="Use an operation declared as supported in the customer adapter configuration.",
            details={
                "customer_op": str(customer_op),
                "adapter_name": self._config.adapter_name,
            },
        )

    def build_unsupported_operation_response(
        self,
        request: OperationRequest,
        *,
        operation_id: str,
        attempt_id: str,
        session_id: str,
        sim_time_s: float = 0.0,
        wall_time_ms: float = 0.0,
    ) -> OperationResponse:
        """Build an explicit failed OperationResponse with UNSUPPORTED_OPERATION (HTTP 501)."""
        customer_op = str(request.params.get("customer_op", request.operation))
        err = self.build_unsupported_operation_error(customer_op)
        resp = OperationResponse(
            ok=False,
            operation="unknown_op",
            operation_id=operation_id,
            attempt_id=attempt_id,
            session_id=session_id,
            client_request_id=request.client_request_id,
            error=err,
            lifecycle=LifecycleFlags(
                request_received=True,
                action_started=False,
                action_effective=False,
                action_completed=False,
                receipt_sent=True,
                client_confirmed=False,
            ),
            sim_time_s=sim_time_s,
            wall_time_ms=wall_time_ms,
            transport_delivered=True,
            customer_status=err.customer_code,
        )
        translated = self.translate_response(resp)
        return OperationResponse(
            ok=resp.ok,
            operation=resp.operation,
            operation_id=resp.operation_id,
            attempt_id=resp.attempt_id,
            session_id=resp.session_id,
            client_request_id=resp.client_request_id,
            job_id=resp.job_id,
            result=resp.result,
            error=resp.error,
            lifecycle=resp.lifecycle,
            sim_time_s=resp.sim_time_s,
            wall_time_ms=resp.wall_time_ms,
            transport_delivered=resp.transport_delivered,
            duplicate_of=resp.duplicate_of,
            customer_status=err.customer_code,
            customer_payload=translated,
        )

    # --- CustomerAdapterProtocol Implementation ---

    def translate_request(
        self,
        customer_op: str,
        customer_payload: Mapping[str, Any],
        *,
        client_request_id: str | None = None,
        session_id: str | None = None,
        transport: TransportKind = "python",
        async_mode: bool | None = None,
        timeout_s: float | None = None,
        callback_url: str | None = None,
    ) -> OperationRequest:
        payload = self.before_translate_request(customer_op, customer_payload)
        raw_copy = deepcopy(dict(payload))

        # Preserve caller correlation ID for structured event logging (never enables dedup by itself).
        resolved_req_id: str | None = client_request_id
        if resolved_req_id is None:
            key_field = self._config.idempotency.key_field
            if key_field in payload and payload[key_field] is not None:
                resolved_req_id = str(payload[key_field])
            elif "client_request_id" in payload and payload["client_request_id"] is not None:
                resolved_req_id = str(payload["client_request_id"])

        caller = str(payload["caller"]) if "caller" in payload and payload["caller"] is not None else "scheduler"

        # Unknown or explicitly unsupported operations MUST NOT be silently ignored.
        if not self._mapper.is_supported_operation(customer_op):
            customer_code, http_status = self.map_error_code("UNSUPPORTED_OPERATION")
            target_dev: str | None = None
            for dev_key in ("equipment_id", "device", "target_device"):
                if dev_key in payload and payload[dev_key] is not None:
                    target_dev = self.to_canonical_device(str(payload[dev_key]))
                    break
            return OperationRequest(
                operation="unknown_op",
                target_device=target_dev,
                params={
                    "customer_op": str(customer_op),
                    "error_code": "UNSUPPORTED_OPERATION",
                    "customer_code": customer_code,
                    "http_status": http_status,
                    "unsupported": True,
                },
                client_request_id=resolved_req_id,
                caller=caller,
                async_mode=bool(async_mode) if async_mode is not None else False,
                timeout_s=float(timeout_s) if timeout_s is not None else None,
                callback_url=callback_url,
                session_id=session_id,
                transport=transport,
                raw_customer_payload=raw_copy,
            )

        op_mapping = self._mapper.resolve_operation(customer_op)
        canonical_params = self._mapper.to_canonical_params(customer_op, payload)

        target_device: str | None = None
        if "device" in canonical_params:
            raw_dev = canonical_params.pop("device")
            if raw_dev is not None:
                target_device = str(raw_dev)
        elif "target_device" in canonical_params:
            raw_dev = canonical_params.pop("target_device")
            if raw_dev is not None:
                target_device = self.to_canonical_device(str(raw_dev))
        if target_device is None:
            target_device = "world"

        effective_async = op_mapping.default_async if async_mode is None else bool(async_mode)

        effective_timeout_s: float | None = None
        param_timeout = canonical_params.pop("timeout_s", None)
        if timeout_s is not None:
            effective_timeout_s = float(timeout_s)
        elif param_timeout is not None:
            effective_timeout_s = float(param_timeout)

        effective_callback_url: str | None = callback_url
        param_callback = canonical_params.pop("callback_url", None)
        if effective_callback_url is None and param_callback is not None:
            effective_callback_url = str(param_callback)

        return OperationRequest(
            operation=op_mapping.unified_op,
            target_device=target_device,
            params=canonical_params,
            client_request_id=resolved_req_id,
            caller=caller,
            async_mode=effective_async,
            timeout_s=effective_timeout_s,
            callback_url=effective_callback_url,
            session_id=session_id,
            transport=transport,
            raw_customer_payload=raw_copy,
        )

    def translate_response(self, response: OperationResponse) -> dict[str, Any]:
        ok_status = str(self._config.metadata.get("ok_status_code", "OK"))
        translated_error: dict[str, Any] | None = None

        if response.ok and response.error is None:
            customer_status: str = ok_status
            if (
                response.operation == "submit_job"
                and response.job_id is not None
                and not response.lifecycle.action_completed
            ):
                http_status = 202
            else:
                http_status = 200
        else:
            canonical_code = response.error.code if response.error is not None else "INTERNAL_ERROR"
            customer_code, http_status = self.map_error_code(canonical_code)
            customer_status = customer_code
            err_details = (
                self._mapper.translate_result_to_customer(response.error.details)
                if response.error is not None and response.error.details
                else {}
            )
            translated_error = {
                "code": canonical_code,
                "customer_code": customer_code,
                "http_status": http_status,
                "message": response.error.message if response.error is not None else "Operation failed",
                "retryable": bool(response.error.retryable) if response.error is not None else False,
                "fix": response.error.fix if response.error is not None else None,
                "details": err_details,
            }

        translated_data = self._mapper.translate_result_to_customer(
            response.result,
            unified_op=response.operation,
        )
        customer_op = self._mapper.to_customer_operation(response.operation)

        payload: dict[str, Any] = {
            "ok": response.ok,
            "status_code": customer_status,
            "http_status": http_status,
            "customer_operation": customer_op,
            "operation": response.operation,
            "operation_id": response.operation_id,
            "attempt_id": response.attempt_id,
            "session_id": response.session_id,
            "client_request_id": response.client_request_id,
            "job_id": response.job_id,
            "lifecycle": response.lifecycle.to_dict(),
            "lifecycle_stage": response.lifecycle_stage,
            "sim_time_s": response.sim_time_s,
            "sim_time_ms": round(response.sim_time_s * 1000.0, 6),
            "wall_time_ms": response.wall_time_ms,
            "transport_delivered": response.transport_delivered,
            "duplicate_of": response.duplicate_of,
            "data": translated_data,
            "error": translated_error,
        }
        return self.after_translate_response(response, payload)

    def to_canonical_device(self, customer_device: str) -> str:
        return self._mapper.to_canonical_device(customer_device)

    def to_customer_device(self, canonical_device: str) -> str:
        return self._mapper.to_customer_device(canonical_device)

    def to_canonical_slot(self, customer_slot: str) -> str:
        return self._mapper.to_canonical_slot(customer_slot)

    def to_customer_slot(self, canonical_slot: str) -> str:
        return self._mapper.to_customer_slot(canonical_slot)

    def to_canonical_carrier(self, customer_carrier: str) -> str:
        return self._mapper.to_canonical_carrier(customer_carrier)

    def to_customer_carrier(self, canonical_carrier: str) -> str:
        return self._mapper.to_customer_carrier(canonical_carrier)

    def map_error_code(self, canonical_code: str) -> tuple[str, int]:
        return self._mapper.map_error_code(canonical_code)


def build_adapter_from_config(
    config_or_path: CustomerAdapterConfig | str | Path,
    *,
    adapter_cls: type[BaseCustomerAdapter] = BaseCustomerAdapter,
) -> BaseCustomerAdapter:
    """Instantiate a customer adapter directly from a config object or TOML/JSON file."""
    cfg = (
        config_or_path
        if isinstance(config_or_path, CustomerAdapterConfig)
        else load_adapter_config(config_or_path)
    )
    return adapter_cls(cfg)


class AdapterRegistry:
    """Extensible registry mapping customer adapter names to factory callables."""

    def __init__(self) -> None:
        self._factories: dict[str, AdapterFactory] = {}

    def register(
        self,
        name: str,
        factory: AdapterFactory,
        *,
        replace: bool = False,
    ) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Adapter name must be a non-empty string")
        if not callable(factory):
            raise TypeError(f"Adapter factory for {name!r} must be callable")
        if name in self._factories and not replace:
            raise ValueError(f"Adapter {name!r} is already registered")
        self._factories[name] = factory

    def unregister(self, name: str) -> None:
        self._factories.pop(name, None)

    def has(self, name: str) -> bool:
        return name in self._factories

    def get(self, name: str, **kwargs: Any) -> BaseCustomerAdapter:
        factory = self._factories.get(name)
        if factory is None:
            raise KeyError(
                f"Unknown customer adapter {name!r}; registered: {list(self.list())}"
            )
        adapter = factory(**kwargs)
        if not isinstance(adapter, BaseCustomerAdapter):
            raise TypeError(
                f"Adapter factory for {name!r} returned {type(adapter).__name__}, "
                "expected BaseCustomerAdapter"
            )
        return adapter

    def list(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories))

    def clear(self) -> None:
        self._factories.clear()


_DEFAULT_REGISTRY = AdapterRegistry()
_BUILTINS_LOADED = False


def _ensure_builtins_registered() -> None:
    global _BUILTINS_LOADED
    if _BUILTINS_LOADED:
        return
    _BUILTINS_LOADED = True
    # Import built-in synthetic enterprise adapter so default registry is ready
    # regardless of import order.
    from . import synthetic_enterprise as _se  # noqa: F401


def get_default_registry() -> AdapterRegistry:
    _ensure_builtins_registered()
    return _DEFAULT_REGISTRY


def register_adapter(
    name: str,
    factory: AdapterFactory,
    *,
    replace: bool = False,
) -> None:
    """Register a customer adapter factory in the default global registry."""
    _DEFAULT_REGISTRY.register(name, factory, replace=replace)


def get_adapter(name: str, **kwargs: Any) -> BaseCustomerAdapter:
    """Instantiate a registered customer adapter from the default global registry."""
    _ensure_builtins_registered()
    return _DEFAULT_REGISTRY.get(name, **kwargs)


def list_adapters() -> tuple[str, ...]:
    """Return sorted names of all registered customer adapters."""
    _ensure_builtins_registered()
    return _DEFAULT_REGISTRY.list()


__all__ = [
    "AdapterFactory",
    "AdapterRegistry",
    "BaseCustomerAdapter",
    "build_adapter_from_config",
    "get_adapter",
    "get_default_registry",
    "list_adapters",
    "register_adapter",
]
