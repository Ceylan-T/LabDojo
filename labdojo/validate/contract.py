"""Shared JSON data contracts for scheduler validation and reports."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
from typing import Any, Literal


VALIDATE_SCHEMA_VERSION = "labdojo.validate.v1"
VALIDATE_ENGINE_VERSION = "0.2.0"

# CI and CLI exit codes (frozen per Validate spec).
EXIT_PASS = 0
EXIT_VIOLATION = 1
EXIT_INCONCLUSIVE = 2

VerdictStatus = Literal["PASS", "FAIL", "INCONCLUSIVE"]

DiffCategory = Literal[
    "regression",
    "existing_issue",
    "fixed",
    "unchanged_pass",
    "incomparable",
]
DIFF_CATEGORIES: tuple[str, ...] = (
    "regression",
    "existing_issue",
    "fixed",
    "unchanged_pass",
    "incomparable",
)

UnifiedOp = Literal[
    "list_devices",
    "list_carriers",
    "list_slots",
    "read_state",
    "describe_device",
    "move_carrier",
    "confirm_carrier_slot",
    "open_tray",
    "close_tray",
    "open_door",
    "close_door",
    "set_door_fractions",
    "submit_job",
    "query_job",
    "cancel_job",
    "wait_job",
    "confirm_receipt",
    "advance_time",
    "unknown_op",
]

ALL_UNIFIED_OPS: tuple[str, ...] = (
    "list_devices",
    "list_carriers",
    "list_slots",
    "read_state",
    "describe_device",
    "move_carrier",
    "confirm_carrier_slot",
    "open_tray",
    "close_tray",
    "open_door",
    "close_door",
    "set_door_fractions",
    "submit_job",
    "query_job",
    "cancel_job",
    "wait_job",
    "confirm_receipt",
    "advance_time",
    "unknown_op",
)

ErrorCode = Literal[
    "DEVICE_BUSY",
    "POSITION_OCCUPIED",
    "DEVICE_OFFLINE",
    "DOOR_CLOSED",
    "CARRIER_MISSING",
    "WRONG_FORMAT",
    "POSITION_UNKNOWN",
    "COMMAND_REJECTED",
    "UNSUPPORTED_OPERATION",
    "REQUEST_LOST",
    "RECEIPT_LOST",
    "TIMEOUT",
    "UNCERTAIN_STATE",
    "DUPLICATE_REQUEST",
    "SESSION_CLOSED",
    "JOB_NOT_FOUND",
    "INVALID_ARGUMENT",
    "INTERNAL_ERROR",
]

ALL_ERROR_CODES: tuple[str, ...] = (
    "DEVICE_BUSY",
    "POSITION_OCCUPIED",
    "DEVICE_OFFLINE",
    "DOOR_CLOSED",
    "CARRIER_MISSING",
    "WRONG_FORMAT",
    "POSITION_UNKNOWN",
    "COMMAND_REJECTED",
    "UNSUPPORTED_OPERATION",
    "REQUEST_LOST",
    "RECEIPT_LOST",
    "TIMEOUT",
    "UNCERTAIN_STATE",
    "DUPLICATE_REQUEST",
    "SESSION_CLOSED",
    "JOB_NOT_FOUND",
    "INVALID_ARGUMENT",
    "INTERNAL_ERROR",
)

# Six distinct lifecycle stages (never collapsed into plain success/failure).
LifecycleStage = Literal[
    "none",
    "request_received",
    "action_started",
    "action_effective",
    "action_completed",
    "receipt_sent",
    "client_confirmed",
]

ALL_LIFECYCLE_STAGES: tuple[str, ...] = (
    "request_received",
    "action_started",
    "action_effective",
    "action_completed",
    "receipt_sent",
    "client_confirmed",
)

JobStatus = Literal[
    "accepted",
    "running",
    "effective",
    "completed",
    "cancelled",
    "timed_out",
    "failed",
    "uncertain",
]

FaultType = Literal[
    "device_busy",
    "position_occupied",
    "device_offline",
    "request_lost",
    "receipt_lost",
    "response_delay",
    "duplicate_request",
    "uncertain_state",
]

ALL_FAULT_TYPES: tuple[str, ...] = (
    "device_busy",
    "position_occupied",
    "device_offline",
    "request_lost",
    "receipt_lost",
    "response_delay",
    "duplicate_request",
    "uncertain_state",
)

TransportKind = Literal["python", "http"]
IdempotencyMode = Literal["none", "client_request_id", "operation_token"]
RuleCategory = Literal[
    "world_invariant",
    "scheduler_behavior",
    "final_goal",
    "coverage_evidence",
    "timing_bound",
]


def canonical_json(data: Any) -> str:
    """Serialize any Validate payload deterministically."""
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def canonical_sha256(data: Any) -> str:
    """Compute SHA-256 hex digest of a JSON-serializable Validate structure."""
    return sha256(canonical_json(data).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class LifecycleFlags:
    """Explicit 6-stage lifecycle state for an operation or async job."""

    request_received: bool = False
    action_started: bool = False
    action_effective: bool = False
    action_completed: bool = False
    receipt_sent: bool = False
    client_confirmed: bool = False

    def highest_stage(self) -> str:
        if self.client_confirmed:
            return "client_confirmed"
        if self.receipt_sent:
            return "receipt_sent"
        if self.action_completed:
            return "action_completed"
        if self.action_effective:
            return "action_effective"
        if self.action_started:
            return "action_started"
        if self.request_received:
            return "request_received"
        return "none"

    def to_dict(self) -> dict[str, bool]:
        return {
            "request_received": self.request_received,
            "action_started": self.action_started,
            "action_effective": self.action_effective,
            "action_completed": self.action_completed,
            "receipt_sent": self.receipt_sent,
            "client_confirmed": self.client_confirmed,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> LifecycleFlags:
        if not raw:
            return cls()
        return cls(
            request_received=bool(raw.get("request_received", False)),
            action_started=bool(raw.get("action_started", False)),
            action_effective=bool(raw.get("action_effective", False)),
            action_completed=bool(raw.get("action_completed", False)),
            receipt_sent=bool(raw.get("receipt_sent", False)),
            client_confirmed=bool(raw.get("client_confirmed", False)),
        )


@dataclass(frozen=True)
class IdempotencyPolicy:
    """Explicit customer-interface deduplication policy.

    CRITICAL: Native CLI ``--request-id`` dedup MUST ONLY be enabled when the
    customer interface explicitly declares idempotency semantics (mode != "none").
    Adapters must never silently deduplicate requests on behalf of a non-idempotent
    customer interface, otherwise buggy scheduler retries would be masked.
    """

    mode: IdempotencyMode = "none"
    key_field: str = "client_request_id"
    use_native_cli_request_id: bool = False
    replay_cached_receipt: bool = False
    reject_conflicting_payload: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> IdempotencyPolicy:
        if not raw:
            return cls()
        return cls(
            mode=raw.get("mode", "none"),
            key_field=str(raw.get("key_field", "client_request_id")),
            use_native_cli_request_id=bool(raw.get("use_native_cli_request_id", False)),
            replay_cached_receipt=bool(raw.get("replay_cached_receipt", False)),
            reject_conflicting_payload=bool(raw.get("reject_conflicting_payload", True)),
        )


@dataclass(frozen=True)
class UnitConversion:
    """Linear unit conversion between customer units and LabDojo SI/canonical units."""

    customer_unit: str
    canonical_unit: str
    scale: float = 1.0
    offset: float = 0.0

    def to_canonical(self, value: float) -> float:
        return (float(value) * self.scale) + self.offset

    def to_customer(self, value: float) -> float:
        if self.scale == 0.0:
            raise ValueError("UnitConversion scale cannot be zero")
        return (float(value) - self.offset) / self.scale

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> UnitConversion:
        return cls(
            customer_unit=str(raw["customer_unit"]),
            canonical_unit=str(raw["canonical_unit"]),
            scale=float(raw.get("scale", 1.0)),
            offset=float(raw.get("offset", 0.0)),
        )


@dataclass(frozen=True)
class ParamMapping:
    """Mapping for one parameter between customer interface and canonical contract."""

    customer_name: str
    canonical_name: str
    value_kind: Literal["raw", "device_id", "slot_id", "carrier_id", "number", "bool"] = "raw"
    unit: UnitConversion | None = None
    required: bool = False
    default: Any = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["unit"] = self.unit.to_dict() if self.unit is not None else None
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ParamMapping:
        unit_raw = raw.get("unit")
        return cls(
            customer_name=str(raw["customer_name"]),
            canonical_name=str(raw["canonical_name"]),
            value_kind=raw.get("value_kind", "raw"),
            unit=UnitConversion.from_dict(unit_raw) if isinstance(unit_raw, dict) else None,
            required=bool(raw.get("required", False)),
            default=raw.get("default"),
        )


@dataclass(frozen=True)
class OperationMapping:
    """Mapping from a customer operation name/endpoint to a UnifiedOp."""

    customer_op: str
    unified_op: str
    http_method: str = "POST"
    http_path: str = ""
    params: tuple[ParamMapping, ...] = ()
    default_async: bool = False
    supported: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "customer_op": self.customer_op,
            "unified_op": self.unified_op,
            "http_method": self.http_method,
            "http_path": self.http_path,
            "params": [p.to_dict() for p in self.params],
            "default_async": self.default_async,
            "supported": self.supported,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> OperationMapping:
        return cls(
            customer_op=str(raw["customer_op"]),
            unified_op=str(raw["unified_op"]),
            http_method=str(raw.get("http_method", "POST")),
            http_path=str(raw.get("http_path", "")),
            params=tuple(ParamMapping.from_dict(p) for p in raw.get("params", ())),
            default_async=bool(raw.get("default_async", False)),
            supported=bool(raw.get("supported", True)),
        )


@dataclass(frozen=True)
class CustomerAdapterConfig:
    """Declarative configuration for a customer-side Validate interface adapter.

    Adding a new enterprise customer should require only a new adapter config and
    thin adapter class without modifying core Validate or simulator modules.
    """

    customer_id: str
    adapter_name: str
    adapter_version: str = "1.0.0"
    device_map: dict[str, str] = field(default_factory=dict)
    slot_map: dict[str, str] = field(default_factory=dict)
    carrier_map: dict[str, str] = field(default_factory=dict)
    status_code_map: dict[str, str] = field(default_factory=dict)
    http_status_map: dict[str, int] = field(default_factory=dict)
    operations: tuple[OperationMapping, ...] = ()
    idempotency: IdempotencyPolicy = field(default_factory=IdempotencyPolicy)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "customer_id": self.customer_id,
            "adapter_name": self.adapter_name,
            "adapter_version": self.adapter_version,
            "device_map": dict(self.device_map),
            "slot_map": dict(self.slot_map),
            "carrier_map": dict(self.carrier_map),
            "status_code_map": dict(self.status_code_map),
            "http_status_map": dict(self.http_status_map),
            "operations": [op.to_dict() for op in self.operations],
            "idempotency": self.idempotency.to_dict(),
            "metadata": dict(self.metadata),
        }

    def digest(self) -> str:
        return canonical_sha256(self.to_dict())

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CustomerAdapterConfig:
        return cls(
            customer_id=str(raw["customer_id"]),
            adapter_name=str(raw["adapter_name"]),
            adapter_version=str(raw.get("adapter_version", "1.0.0")),
            device_map=dict(raw.get("device_map", {})),
            slot_map=dict(raw.get("slot_map", {})),
            carrier_map=dict(raw.get("carrier_map", {})),
            status_code_map=dict(raw.get("status_code_map", {})),
            http_status_map={str(k): int(v) for k, v in raw.get("http_status_map", {}).items()},
            operations=tuple(OperationMapping.from_dict(op) for op in raw.get("operations", ())),
            idempotency=IdempotencyPolicy.from_dict(raw.get("idempotency")),
            metadata=dict(raw.get("metadata", {})),
        )


@dataclass(frozen=True)
class OperationRequest:
    """Unified device operation request shared identically by Python and HTTP."""

    operation: str
    target_device: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    client_request_id: str | None = None
    operation_id: str | None = None
    attempt_id: str | None = None
    caller: str = "scheduler"
    async_mode: bool = False
    timeout_s: float | None = None
    callback_url: str | None = None
    session_id: str | None = None
    transport: TransportKind = "python"
    raw_customer_payload: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> OperationRequest:
        return cls(
            operation=str(raw["operation"]),
            target_device=raw.get("target_device"),
            params=dict(raw.get("params", {})),
            client_request_id=raw.get("client_request_id"),
            operation_id=raw.get("operation_id"),
            attempt_id=raw.get("attempt_id"),
            caller=str(raw.get("caller", "scheduler")),
            async_mode=bool(raw.get("async_mode", False)),
            timeout_s=float(raw["timeout_s"]) if raw.get("timeout_s") is not None else None,
            callback_url=raw.get("callback_url"),
            session_id=raw.get("session_id"),
            transport=raw.get("transport", "python"),
            raw_customer_payload=(
                dict(raw["raw_customer_payload"])
                if isinstance(raw.get("raw_customer_payload"), dict)
                else None
            ),
        )


@dataclass(frozen=True)
class OperationError:
    """Structured error returned across Python and HTTP interfaces."""

    code: str
    message: str
    customer_code: str | None = None
    http_status: int = 400
    retryable: bool = False
    fix: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> OperationError:
        return cls(
            code=str(raw["code"]),
            message=str(raw["message"]),
            customer_code=raw.get("customer_code"),
            http_status=int(raw.get("http_status", 400)),
            retryable=bool(raw.get("retryable", False)),
            fix=raw.get("fix"),
            details=dict(raw.get("details", {})),
        )


@dataclass(frozen=True)
class OperationResponse:
    """Unified response carrying explicit 6-stage lifecycle and transport evidence."""

    ok: bool
    operation: str
    operation_id: str
    attempt_id: str
    session_id: str
    client_request_id: str | None = None
    job_id: str | None = None
    result: dict[str, Any] = field(default_factory=dict)
    error: OperationError | None = None
    lifecycle: LifecycleFlags = field(default_factory=LifecycleFlags)
    sim_time_s: float = 0.0
    wall_time_ms: float = 0.0
    transport_delivered: bool = True
    duplicate_of: str | None = None
    customer_status: str | int | None = None
    customer_payload: dict[str, Any] | None = None

    @property
    def lifecycle_stage(self) -> str:
        return self.lifecycle.highest_stage()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "operation": self.operation,
            "operation_id": self.operation_id,
            "attempt_id": self.attempt_id,
            "session_id": self.session_id,
            "client_request_id": self.client_request_id,
            "job_id": self.job_id,
            "result": dict(self.result),
            "error": self.error.to_dict() if self.error is not None else None,
            "lifecycle": self.lifecycle.to_dict(),
            "lifecycle_stage": self.lifecycle_stage,
            "sim_time_s": self.sim_time_s,
            "wall_time_ms": self.wall_time_ms,
            "transport_delivered": self.transport_delivered,
            "duplicate_of": self.duplicate_of,
            "customer_status": self.customer_status,
            "customer_payload": dict(self.customer_payload) if self.customer_payload is not None else None,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> OperationResponse:
        err_raw = raw.get("error")
        return cls(
            ok=bool(raw["ok"]),
            operation=str(raw["operation"]),
            operation_id=str(raw["operation_id"]),
            attempt_id=str(raw["attempt_id"]),
            session_id=str(raw["session_id"]),
            client_request_id=raw.get("client_request_id"),
            job_id=raw.get("job_id"),
            result=dict(raw.get("result", {})),
            error=OperationError.from_dict(err_raw) if isinstance(err_raw, dict) else None,
            lifecycle=LifecycleFlags.from_dict(raw.get("lifecycle")),
            sim_time_s=float(raw.get("sim_time_s", 0.0)),
            wall_time_ms=float(raw.get("wall_time_ms", 0.0)),
            transport_delivered=bool(raw.get("transport_delivered", True)),
            duplicate_of=raw.get("duplicate_of"),
            customer_status=raw.get("customer_status"),
            customer_payload=(
                dict(raw["customer_payload"])
                if isinstance(raw.get("customer_payload"), dict)
                else None
            ),
        )


@dataclass(frozen=True)
class JobRecord:
    """Async job state with explicit 6-stage flags and restart-recovery metadata."""

    job_id: str
    session_id: str
    operation: str
    operation_id: str
    attempt_id: str
    client_request_id: str | None
    target_device: str | None
    params: dict[str, Any]
    status: JobStatus
    lifecycle: LifecycleFlags
    created_sim_time_s: float
    started_sim_time_s: float | None = None
    deadline_sim_time_s: float | None = None
    completed_sim_time_s: float | None = None
    timeout_s: float | None = None
    callback_url: str | None = None
    callback_attempts: int = 0
    callback_delivered: bool = False
    result: dict[str, Any] = field(default_factory=dict)
    error: OperationError | None = None
    recovered_from_restart: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "session_id": self.session_id,
            "operation": self.operation,
            "operation_id": self.operation_id,
            "attempt_id": self.attempt_id,
            "client_request_id": self.client_request_id,
            "target_device": self.target_device,
            "params": dict(self.params),
            "status": self.status,
            "lifecycle": self.lifecycle.to_dict(),
            "lifecycle_stage": self.lifecycle.highest_stage(),
            "created_sim_time_s": self.created_sim_time_s,
            "started_sim_time_s": self.started_sim_time_s,
            "deadline_sim_time_s": self.deadline_sim_time_s,
            "completed_sim_time_s": self.completed_sim_time_s,
            "timeout_s": self.timeout_s,
            "callback_url": self.callback_url,
            "callback_attempts": self.callback_attempts,
            "callback_delivered": self.callback_delivered,
            "result": dict(self.result),
            "error": self.error.to_dict() if self.error is not None else None,
            "recovered_from_restart": self.recovered_from_restart,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> JobRecord:
        err_raw = raw.get("error")
        return cls(
            job_id=str(raw["job_id"]),
            session_id=str(raw["session_id"]),
            operation=str(raw["operation"]),
            operation_id=str(raw["operation_id"]),
            attempt_id=str(raw["attempt_id"]),
            client_request_id=raw.get("client_request_id"),
            target_device=raw.get("target_device"),
            params=dict(raw.get("params", {})),
            status=raw["status"],
            lifecycle=LifecycleFlags.from_dict(raw.get("lifecycle")),
            created_sim_time_s=float(raw.get("created_sim_time_s", 0.0)),
            started_sim_time_s=float(raw["started_sim_time_s"]) if raw.get("started_sim_time_s") is not None else None,
            deadline_sim_time_s=float(raw["deadline_sim_time_s"]) if raw.get("deadline_sim_time_s") is not None else None,
            completed_sim_time_s=float(raw["completed_sim_time_s"]) if raw.get("completed_sim_time_s") is not None else None,
            timeout_s=float(raw["timeout_s"]) if raw.get("timeout_s") is not None else None,
            callback_url=raw.get("callback_url"),
            callback_attempts=int(raw.get("callback_attempts", 0)),
            callback_delivered=bool(raw.get("callback_delivered", False)),
            result=dict(raw.get("result", {})),
            error=OperationError.from_dict(err_raw) if isinstance(err_raw, dict) else None,
            recovered_from_restart=bool(raw.get("recovered_from_restart", False)),
        )


@dataclass(frozen=True)
class ValidationEvent:
    """Append-only structured validation event recorded to JSONL."""

    run_id: str
    case_id: str
    session_id: str
    event_seq: int
    sim_time_s: float
    wall_time_s: float
    caller: str
    transport: TransportKind
    event_type: str
    schema_version: int = 1
    operation: str | None = None
    operation_id: str | None = None
    attempt_id: str | None = None
    client_request_id: str | None = None
    job_id: str | None = None
    device_id: str | None = None
    carrier_id: str | None = None
    accepted: bool | None = None
    effective: bool | None = None
    delivered: bool | None = None
    client_confirmed: bool | None = None
    fault_id: str | None = None
    fault_type: str | None = None
    error_code: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ValidationEvent:
        return cls(
            schema_version=int(raw.get("schema_version", 1)),
            run_id=str(raw["run_id"]),
            case_id=str(raw["case_id"]),
            session_id=str(raw["session_id"]),
            event_seq=int(raw["event_seq"]),
            sim_time_s=float(raw["sim_time_s"]),
            wall_time_s=float(raw["wall_time_s"]),
            caller=str(raw["caller"]),
            transport=raw.get("transport", "python"),
            event_type=str(raw["event_type"]),
            operation=raw.get("operation"),
            operation_id=raw.get("operation_id"),
            attempt_id=raw.get("attempt_id"),
            client_request_id=raw.get("client_request_id"),
            job_id=raw.get("job_id"),
            device_id=raw.get("device_id"),
            carrier_id=raw.get("carrier_id"),
            accepted=raw.get("accepted"),
            effective=raw.get("effective"),
            delivered=raw.get("delivered"),
            client_confirmed=raw.get("client_confirmed"),
            fault_id=raw.get("fault_id"),
            fault_type=raw.get("fault_type"),
            error_code=raw.get("error_code"),
            payload=dict(raw.get("payload", {})),
        )


@dataclass(frozen=True)
class FaultRule:
    """Deterministic, event-triggered or seeded fault injection rule."""

    fault_id: str
    fault_type: FaultType
    target_op: str | None = None
    target_device: str | None = None
    target_slot: str | None = None
    target_carrier: str | None = None
    trigger_on_call: int | None = 1
    trigger_at_sim_time_s: float | None = None
    probability: float | None = None
    max_triggers: int = 1
    required: bool = True
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> FaultRule:
        return cls(
            fault_id=str(raw["fault_id"]),
            fault_type=raw["fault_type"],
            target_op=raw.get("target_op"),
            target_device=raw.get("target_device"),
            target_slot=raw.get("target_slot"),
            target_carrier=raw.get("target_carrier"),
            trigger_on_call=int(raw["trigger_on_call"]) if raw.get("trigger_on_call") is not None else None,
            trigger_at_sim_time_s=(
                float(raw["trigger_at_sim_time_s"]) if raw.get("trigger_at_sim_time_s") is not None else None
            ),
            probability=float(raw["probability"]) if raw.get("probability") is not None else None,
            max_triggers=int(raw.get("max_triggers", 1)),
            required=bool(raw.get("required", True)),
            params=dict(raw.get("params", {})),
        )


@dataclass(frozen=True)
class FaultTriggerEvidence:
    """Observed trigger evidence for a FaultRule during a scenario run."""

    fault_id: str
    fault_type: FaultType
    required: bool
    triggered_count: int = 0
    trigger_event_seqs: tuple[int, ...] = ()
    trigger_sim_times_s: tuple[float, ...] = ()

    @property
    def satisfied(self) -> bool:
        return (not self.required) or self.triggered_count > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "fault_id": self.fault_id,
            "fault_type": self.fault_type,
            "required": self.required,
            "triggered_count": self.triggered_count,
            "trigger_event_seqs": list(self.trigger_event_seqs),
            "trigger_sim_times_s": list(self.trigger_sim_times_s),
            "satisfied": self.satisfied,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> FaultTriggerEvidence:
        return cls(
            fault_id=str(raw["fault_id"]),
            fault_type=raw["fault_type"],
            required=bool(raw.get("required", True)),
            triggered_count=int(raw.get("triggered_count", 0)),
            trigger_event_seqs=tuple(int(x) for x in raw.get("trigger_event_seqs", ())),
            trigger_sim_times_s=tuple(float(x) for x in raw.get("trigger_sim_times_s", ())),
        )


@dataclass(frozen=True)
class WorkcellSpec:
    """Standalone declarative workcell specification (empty-carrier synthetic lab)."""

    workcell_id: str
    layout_toml: str
    scenario_toml: str
    handoff_duration_s: float = 2.0
    parameter_lab: str = "validate_synthetic_cell"
    parameter_revision: str = "v1"
    device_parameters: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def digest(self) -> str:
        return canonical_sha256(self.to_dict())

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> WorkcellSpec:
        handoff = raw.get("handoff_duration_s", 2.0)
        if type(handoff) not in (int, float):
            raise ValueError("handoff_duration_s must be numeric")
        return cls(
            workcell_id=str(raw["workcell_id"]),
            layout_toml=str(raw["layout_toml"]),
            scenario_toml=str(raw["scenario_toml"]),
            handoff_duration_s=float(handoff),
            parameter_lab=str(raw.get("parameter_lab", "validate_synthetic_cell")),
            parameter_revision=str(raw.get("parameter_revision", "v1")),
            device_parameters=dict(raw.get("device_parameters", {})),
        )


@dataclass(frozen=True)
class ScenarioExpectation:
    """Declarative acceptance contract for a single validation scenario."""

    expected_final_slots: dict[str, str] = field(default_factory=dict)
    require_all_faults_triggered: bool = True
    forbid_blind_retry_after_receipt_loss: bool = True
    forbid_duplicate_effective_actions: bool = True
    forbid_acting_on_uncertain_carrier: bool = True
    require_restart_no_reexecution: bool = False
    require_session_isolation: bool = False
    allow_unknown_operation_error: bool = False
    max_sim_time_s: float | None = None
    max_attempts: int | None = None
    required_event_types: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["required_event_types"] = list(self.required_event_types)
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> ScenarioExpectation:
        if not raw:
            return cls()
        return cls(
            expected_final_slots=dict(raw.get("expected_final_slots", {})),
            require_all_faults_triggered=bool(raw.get("require_all_faults_triggered", True)),
            forbid_blind_retry_after_receipt_loss=bool(raw.get("forbid_blind_retry_after_receipt_loss", True)),
            forbid_duplicate_effective_actions=bool(raw.get("forbid_duplicate_effective_actions", True)),
            forbid_acting_on_uncertain_carrier=bool(raw.get("forbid_acting_on_uncertain_carrier", True)),
            require_restart_no_reexecution=bool(raw.get("require_restart_no_reexecution", False)),
            require_session_isolation=bool(raw.get("require_session_isolation", False)),
            allow_unknown_operation_error=bool(raw.get("allow_unknown_operation_error", False)),
            max_sim_time_s=float(raw["max_sim_time_s"]) if raw.get("max_sim_time_s") is not None else None,
            max_attempts=int(raw["max_attempts"]) if raw.get("max_attempts") is not None else None,
            required_event_types=tuple(str(x) for x in raw.get("required_event_types", ())),
        )


@dataclass(frozen=True)
class ScenarioSpec:
    """Declarative scenario specification for virtual commissioning."""

    case_id: str
    title: str
    description: str
    category: str
    seed: int = 20261226
    workcell_id: str = "empty_three_device_cell"
    initial_slots: dict[str, str] = field(default_factory=dict)
    faults: tuple[FaultRule, ...] = ()
    expectation: ScenarioExpectation = field(default_factory=ScenarioExpectation)
    required: bool = True
    use_timed_transport: bool = True
    transport_duration_s: float = 2.0
    async_job_duration_s: float = 4.0
    client_timeout_s: float = 1.5
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "title": self.title,
            "description": self.description,
            "category": self.category,
            "seed": self.seed,
            "workcell_id": self.workcell_id,
            "initial_slots": dict(self.initial_slots),
            "faults": [f.to_dict() for f in self.faults],
            "expectation": self.expectation.to_dict(),
            "required": self.required,
            "use_timed_transport": self.use_timed_transport,
            "transport_duration_s": self.transport_duration_s,
            "async_job_duration_s": self.async_job_duration_s,
            "client_timeout_s": self.client_timeout_s,
            "metadata": dict(self.metadata),
        }

    def digest(self) -> str:
        return canonical_sha256(self.to_dict())

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ScenarioSpec:
        return cls(
            case_id=str(raw["case_id"]),
            title=str(raw["title"]),
            description=str(raw.get("description", "")),
            category=str(raw.get("category", "general")),
            seed=int(raw.get("seed", 20261226)),
            workcell_id=str(raw.get("workcell_id", "empty_three_device_cell")),
            initial_slots=dict(raw.get("initial_slots", {})),
            faults=tuple(FaultRule.from_dict(f) for f in raw.get("faults", ())),
            expectation=ScenarioExpectation.from_dict(raw.get("expectation")),
            required=bool(raw.get("required", True)),
            use_timed_transport=bool(raw.get("use_timed_transport", True)),
            transport_duration_s=float(raw.get("transport_duration_s", 2.0)),
            async_job_duration_s=float(raw.get("async_job_duration_s", 4.0)),
            client_timeout_s=float(raw.get("client_timeout_s", 1.5)),
            metadata=dict(raw.get("metadata", {})),
        )


@dataclass(frozen=True)
class SuiteSpec:
    """Ordered collection of scenarios executed as one validation suite."""

    suite_id: str
    title: str
    workcell: WorkcellSpec
    scenarios: tuple[ScenarioSpec, ...]
    adapter_config_name: str = "synthetic_enterprise"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite_id": self.suite_id,
            "title": self.title,
            "workcell": self.workcell.to_dict(),
            "scenarios": [s.to_dict() for s in self.scenarios],
            "adapter_config_name": self.adapter_config_name,
            "metadata": dict(self.metadata),
        }

    def digest(self) -> str:
        return canonical_sha256(self.to_dict())


@dataclass(frozen=True)
class RuleViolation:
    """Single rule evaluation finding."""

    rule_id: str
    category: RuleCategory
    severity: Literal["blocking", "inconclusive", "warning"]
    message: str
    event_seq: int | None = None
    sim_time_s: float | None = None
    operation_id: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RuleViolation:
        return cls(
            rule_id=str(raw["rule_id"]),
            category=raw["category"],
            severity=raw["severity"],
            message=str(raw["message"]),
            event_seq=int(raw["event_seq"]) if raw.get("event_seq") is not None else None,
            sim_time_s=float(raw["sim_time_s"]) if raw.get("sim_time_s") is not None else None,
            operation_id=raw.get("operation_id"),
            details=dict(raw.get("details", {})),
        )


@dataclass(frozen=True)
class CaseVerdict:
    """Complete structured outcome for one scenario run."""

    case_id: str
    title: str
    category: str
    transport: TransportKind
    verdict: VerdictStatus
    exit_code: int
    required: bool
    seed: int
    scenario_digest: str
    sim_time_s: float
    wall_time_ms: float
    event_count: int
    event_digest: str
    final_carrier_slots: dict[str, str | None]
    fault_evidence: tuple[FaultTriggerEvidence, ...] = ()
    violations: tuple[RuleViolation, ...] = ()
    events: tuple[ValidationEvent, ...] = ()
    first_wrong_decision: dict[str, Any] | None = None
    native_action_log_path: str | None = None
    event_log_path: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, *, include_events: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "case_id": self.case_id,
            "title": self.title,
            "category": self.category,
            "transport": self.transport,
            "verdict": self.verdict,
            "exit_code": self.exit_code,
            "required": self.required,
            "seed": self.seed,
            "scenario_digest": self.scenario_digest,
            "sim_time_s": self.sim_time_s,
            "wall_time_ms": self.wall_time_ms,
            "event_count": self.event_count,
            "event_digest": self.event_digest,
            "final_carrier_slots": dict(self.final_carrier_slots),
            "fault_evidence": [fe.to_dict() for fe in self.fault_evidence],
            "violations": [v.to_dict() for v in self.violations],
            "first_wrong_decision": dict(self.first_wrong_decision) if self.first_wrong_decision else None,
            "native_action_log_path": self.native_action_log_path,
            "event_log_path": self.event_log_path,
            "metadata": dict(self.metadata),
        }
        if include_events:
            data["events"] = [ev.to_dict() for ev in self.events]
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CaseVerdict:
        return cls(
            case_id=str(raw["case_id"]),
            title=str(raw["title"]),
            category=str(raw.get("category", "general")),
            transport=raw["transport"],
            verdict=raw["verdict"],
            exit_code=int(raw["exit_code"]),
            required=bool(raw.get("required", True)),
            seed=int(raw["seed"]),
            scenario_digest=str(raw["scenario_digest"]),
            sim_time_s=float(raw.get("sim_time_s", 0.0)),
            wall_time_ms=float(raw.get("wall_time_ms", 0.0)),
            event_count=int(raw.get("event_count", 0)),
            event_digest=str(raw.get("event_digest", "")),
            final_carrier_slots=dict(raw.get("final_carrier_slots", {})),
            fault_evidence=tuple(FaultTriggerEvidence.from_dict(x) for x in raw.get("fault_evidence", ())),
            violations=tuple(RuleViolation.from_dict(x) for x in raw.get("violations", ())),
            events=tuple(ValidationEvent.from_dict(x) for x in raw.get("events", ())),
            first_wrong_decision=(
                dict(raw["first_wrong_decision"]) if isinstance(raw.get("first_wrong_decision"), dict) else None
            ),
            native_action_log_path=raw.get("native_action_log_path"),
            event_log_path=raw.get("event_log_path"),
            metadata=dict(raw.get("metadata", {})),
        )


@dataclass(frozen=True)
class RunMetadata:
    """Reproducibility and comparability provenance for a Validate run."""

    run_id: str
    suite_id: str
    suite_digest: str
    scheduler_name: str
    scheduler_version: str
    transport: TransportKind
    adapter_name: str
    adapter_digest: str
    sim_evaluation_version: str
    source_commit: str
    parameter_snapshot_digest: str
    parameter_snapshot: dict[str, Any]
    seed: int
    validate_engine_version: str = VALIDATE_ENGINE_VERSION
    schema_version: str = VALIDATE_SCHEMA_VERSION
    created_utc: str = ""
    uncovered_boundaries: tuple[str, ...] = (
        "Synthetic empty-carrier industrial control cell only (zero reagents or biological samples)",
        "No real laboratory hardware drivers or production enterprise credentials",
        "Built-in device mappings use a synthetic control protocol",
        "Parameter evidence covers the public simulator only",
    )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["uncovered_boundaries"] = list(self.uncovered_boundaries)
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RunMetadata:
        return cls(
            run_id=str(raw["run_id"]),
            suite_id=str(raw["suite_id"]),
            suite_digest=str(raw["suite_digest"]),
            scheduler_name=str(raw["scheduler_name"]),
            scheduler_version=str(raw["scheduler_version"]),
            transport=raw["transport"],
            adapter_name=str(raw["adapter_name"]),
            adapter_digest=str(raw["adapter_digest"]),
            sim_evaluation_version=str(raw["sim_evaluation_version"]),
            source_commit=str(raw["source_commit"]),
            parameter_snapshot_digest=str(raw["parameter_snapshot_digest"]),
            parameter_snapshot=dict(raw.get("parameter_snapshot", {})),
            seed=int(raw["seed"]),
            validate_engine_version=str(raw.get("validate_engine_version") or ""),
            schema_version=str(raw.get("schema_version", VALIDATE_SCHEMA_VERSION)),
            created_utc=str(raw.get("created_utc", "")),
            uncovered_boundaries=tuple(str(x) for x in raw.get("uncovered_boundaries", ())),
        )


@dataclass(frozen=True)
class RunReport:
    """Top-level machine-readable validation run report."""

    metadata: RunMetadata
    verdict: VerdictStatus
    exit_code: int
    total_cases: int
    passed_cases: int
    failed_cases: int
    inconclusive_cases: int
    expected_case_ids: tuple[str, ...]
    fault_coverage: dict[str, dict[str, int]]
    cases: tuple[CaseVerdict, ...]
    replay_command: str = ""
    # Host-only evidence for the Python API. Do not export task definitions in reports.
    verification_inputs: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def to_dict(self, *, include_events: bool = True) -> dict[str, Any]:
        return {
            "report_kind": "run",
            "schema_version": VALIDATE_SCHEMA_VERSION,
            "metadata": self.metadata.to_dict(),
            "verdict": self.verdict,
            "exit_code": self.exit_code,
            "summary": {
                "total_cases": self.total_cases,
                "passed_cases": self.passed_cases,
                "failed_cases": self.failed_cases,
                "inconclusive_cases": self.inconclusive_cases,
                "pass_rate": (self.passed_cases / self.total_cases) if self.total_cases else 0.0,
            },
            "expected_case_ids": list(self.expected_case_ids),
            "fault_coverage": {k: dict(v) for k, v in self.fault_coverage.items()},
            "cases": [c.to_dict(include_events=include_events) for c in self.cases],
            "replay_command": self.replay_command,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RunReport:
        summary = raw.get("summary", {})
        return cls(
            metadata=RunMetadata.from_dict(raw["metadata"]),
            verdict=raw["verdict"],
            exit_code=int(raw["exit_code"]),
            total_cases=int(summary.get("total_cases", len(raw.get("cases", ())))),
            passed_cases=int(summary.get("passed_cases", 0)),
            failed_cases=int(summary.get("failed_cases", 0)),
            inconclusive_cases=int(summary.get("inconclusive_cases", 0)),
            expected_case_ids=tuple(str(x) for x in raw.get("expected_case_ids", ())),
            fault_coverage={str(k): dict(v) for k, v in raw.get("fault_coverage", {}).items()},
            cases=tuple(CaseVerdict.from_dict(c) for c in raw.get("cases", ())),
            replay_command=str(raw.get("replay_command", "")),
        )


@dataclass(frozen=True)
class DivergencePoint:
    """First behavioral divergence between baseline and candidate schedulers."""

    case_id: str
    step_index: int
    sim_time_s: float
    divergence_kind: str
    reason: str
    baseline_event: dict[str, Any] | None = None
    candidate_event: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DivergencePoint:
        return cls(
            case_id=str(raw["case_id"]),
            step_index=int(raw["step_index"]),
            sim_time_s=float(raw.get("sim_time_s", 0.0)),
            divergence_kind=str(raw["divergence_kind"]),
            reason=str(raw["reason"]),
            baseline_event=dict(raw["baseline_event"]) if isinstance(raw.get("baseline_event"), dict) else None,
            candidate_event=dict(raw["candidate_event"]) if isinstance(raw.get("candidate_event"), dict) else None,
        )


@dataclass(frozen=True)
class ComparabilityCheck:
    """Pre-comparison comparability verification result."""

    comparable: bool
    mismatches: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"comparable": self.comparable, "mismatches": list(self.mismatches)}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ComparabilityCheck:
        return cls(
            comparable=bool(raw["comparable"]),
            mismatches=tuple(str(x) for x in raw.get("mismatches", ())),
        )


@dataclass(frozen=True)
class ComparisonCaseDiff:
    """Per-case A/B comparison result."""

    case_id: str
    title: str
    category: str
    transport: TransportKind
    baseline_verdict: VerdictStatus | None
    candidate_verdict: VerdictStatus | None
    diff_category: DiffCategory
    first_divergence: DivergencePoint | None = None
    baseline_violations: tuple[RuleViolation, ...] = ()
    candidate_violations: tuple[RuleViolation, ...] = ()
    notes: str = ""
    new_blocking_rule_ids: tuple[str, ...] = ()
    existing_blocking_rule_ids: tuple[str, ...] = ()
    fixed_blocking_rule_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "title": self.title,
            "category": self.category,
            "transport": self.transport,
            "baseline_verdict": self.baseline_verdict,
            "candidate_verdict": self.candidate_verdict,
            "diff_category": self.diff_category,
            "first_divergence": self.first_divergence.to_dict() if self.first_divergence else None,
            "baseline_violations": [v.to_dict() for v in self.baseline_violations],
            "candidate_violations": [v.to_dict() for v in self.candidate_violations],
            "new_blocking_rule_ids": list(self.new_blocking_rule_ids),
            "existing_blocking_rule_ids": list(self.existing_blocking_rule_ids),
            "fixed_blocking_rule_ids": list(self.fixed_blocking_rule_ids),
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ComparisonCaseDiff:
        div_raw = raw.get("first_divergence")
        return cls(
            case_id=str(raw["case_id"]),
            title=str(raw["title"]),
            category=str(raw.get("category", "general")),
            transport=raw["transport"],
            baseline_verdict=raw.get("baseline_verdict"),
            candidate_verdict=raw.get("candidate_verdict"),
            diff_category=raw["diff_category"],
            first_divergence=DivergencePoint.from_dict(div_raw) if isinstance(div_raw, dict) else None,
            baseline_violations=tuple(RuleViolation.from_dict(x) for x in raw.get("baseline_violations", ())),
            candidate_violations=tuple(RuleViolation.from_dict(x) for x in raw.get("candidate_violations", ())),
            notes=str(raw.get("notes", "")),
            new_blocking_rule_ids=tuple(str(x) for x in (raw.get("new_blocking_rule_ids") or ())),
            existing_blocking_rule_ids=tuple(str(x) for x in (raw.get("existing_blocking_rule_ids") or ())),
            fixed_blocking_rule_ids=tuple(str(x) for x in (raw.get("fixed_blocking_rule_ids") or ())),
        )


@dataclass(frozen=True)
class ComparisonReport:
    """Top-level A/B regression comparison report."""

    baseline: RunReport
    candidate: RunReport
    comparability: ComparabilityCheck
    verdict: VerdictStatus
    exit_code: int
    case_diffs: tuple[ComparisonCaseDiff, ...]
    counts: dict[str, int]
    replay_command: str = ""

    def to_dict(self, *, include_events: bool = True) -> dict[str, Any]:
        return {
            "report_kind": "comparison",
            "schema_version": VALIDATE_SCHEMA_VERSION,
            "comparability": self.comparability.to_dict(),
            "verdict": self.verdict,
            "exit_code": self.exit_code,
            "counts": dict(self.counts),
            "baseline": self.baseline.to_dict(include_events=include_events),
            "candidate": self.candidate.to_dict(include_events=include_events),
            "case_diffs": [d.to_dict() for d in self.case_diffs],
            "replay_command": self.replay_command,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ComparisonReport:
        return cls(
            baseline=RunReport.from_dict(raw["baseline"]),
            candidate=RunReport.from_dict(raw["candidate"]),
            comparability=ComparabilityCheck.from_dict(raw["comparability"]),
            verdict=raw["verdict"],
            exit_code=int(raw["exit_code"]),
            case_diffs=tuple(ComparisonCaseDiff.from_dict(d) for d in raw.get("case_diffs", ())),
            counts={str(k): int(v) for k, v in raw.get("counts", {}).items()},
            replay_command=str(raw.get("replay_command", "")),
        )


@dataclass(frozen=True)
class ReplayVerificationResult:
    """Verification result. An offline replay never creates a new run ID."""

    ok: bool
    exit_code: int
    original_run_id: str
    replayed_run_id: str
    matched_cases: int
    total_cases: int
    mismatches: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "original_run_id": self.original_run_id,
            "replayed_run_id": self.replayed_run_id,
            "matched_cases": self.matched_cases,
            "total_cases": self.total_cases,
            "mismatches": list(self.mismatches),
        }
