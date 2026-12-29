"""Interface contracts for scheduler validation and offline reports."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .contract import (
    CaseVerdict,
    ComparisonReport,
    CustomerAdapterConfig,
    DivergencePoint,
    FaultRule,
    FaultTriggerEvidence,
    JobRecord,
    OperationRequest,
    OperationResponse,
    ReplayVerificationResult,
    RunReport,
    ScenarioSpec,
    SuiteSpec,
    TransportKind,
    ValidationEvent,
    WorkcellSpec,
)
from .scheduler_interface import SchedulerUnderTestProtocol as SchedulerUnderTestProtocol


@runtime_checkable
class CustomerAdapterProtocol(Protocol):
    """Customer-side interface adapter translating customer <-> unified contract."""

    @property
    def config(self) -> CustomerAdapterConfig: ...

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
    ) -> OperationRequest: ...

    def translate_response(self, response: OperationResponse) -> dict[str, Any]: ...

    def to_canonical_device(self, customer_device: str) -> str: ...

    def to_customer_device(self, canonical_device: str) -> str: ...

    def to_canonical_slot(self, customer_slot: str) -> str: ...

    def to_customer_slot(self, canonical_slot: str) -> str: ...

    def to_canonical_carrier(self, customer_carrier: str) -> str: ...

    def to_customer_carrier(self, canonical_carrier: str) -> str: ...

    def map_error_code(self, canonical_code: str) -> tuple[str, int]: ...


@runtime_checkable
class EventRecorderProtocol(Protocol):
    """Append-only structured event recorder."""

    @property
    def run_id(self) -> str: ...

    @property
    def case_id(self) -> str: ...

    def record(
        self,
        *,
        session_id: str,
        sim_time_s: float,
        caller: str,
        transport: TransportKind,
        event_type: str,
        operation: str | None = None,
        operation_id: str | None = None,
        attempt_id: str | None = None,
        client_request_id: str | None = None,
        job_id: str | None = None,
        device_id: str | None = None,
        carrier_id: str | None = None,
        accepted: bool | None = None,
        effective: bool | None = None,
        delivered: bool | None = None,
        client_confirmed: bool | None = None,
        fault_id: str | None = None,
        fault_type: str | None = None,
        error_code: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> ValidationEvent: ...

    def events(self) -> tuple[ValidationEvent, ...]: ...

    def digest(self) -> str: ...

    def write_jsonl(self, path: Path) -> Path: ...


@runtime_checkable
class FaultInjectorProtocol(Protocol):
    """Deterministic, event-triggered + seeded fault injector."""

    def match_pre_execution(
        self,
        request: OperationRequest,
        *,
        sim_time_s: float,
    ) -> FaultRule | None: ...

    def match_post_execution(
        self,
        request: OperationRequest,
        *,
        sim_time_s: float,
    ) -> FaultRule | None: ...

    def mark_triggered(self, fault_id: str, *, event_seq: int, sim_time_s: float) -> None: ...

    def evidence(self) -> tuple[FaultTriggerEvidence, ...]: ...

    def export_state(self) -> dict[str, Any]: ...

    def restore_state(self, state: Mapping[str, Any]) -> None: ...


@runtime_checkable
class ValidateSessionProtocol(Protocol):
    """Independent simulation session wrapping LabWorld & CLI Session."""

    @property
    def session_id(self) -> str: ...

    @property
    def sim_time_s(self) -> float: ...

    @property
    def parameter_snapshot(self) -> dict[str, Any]: ...

    @property
    def parameter_snapshot_digest(self) -> str: ...

    def public_snapshot(self) -> dict[str, Any]: ...

    def execute_operation(
        self,
        request: OperationRequest,
        *,
        use_native_cli_request_id: bool = False,
    ) -> OperationResponse: ...

    def mark_carrier_uncertain(
        self,
        carrier_id: str,
        candidate_slots: Sequence[str],
        *,
        reason: str = "injected_uncertain_state",
    ) -> dict[str, Any]: ...

    def advance_time(self, duration_s: float) -> float: ...

    def export_native_action_log(self, path: Path) -> Path: ...

    def close(self) -> None: ...


@runtime_checkable
class AsyncJobManagerProtocol(Protocol):
    """Async job lifecycle, callbacks, cancellation, disconnect, and restart recovery."""

    def submit_job(
        self,
        session: ValidateSessionProtocol,
        request: OperationRequest,
        *,
        duration_s: float,
        callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> JobRecord: ...

    def query_job(self, session_id: str, job_id: str) -> JobRecord | None: ...

    def list_jobs(self, session_id: str) -> tuple[JobRecord, ...]: ...

    def cancel_job(self, session: ValidateSessionProtocol, job_id: str) -> JobRecord: ...

    def wait_job(self, session: ValidateSessionProtocol, job_id: str, *, timeout_s: float | None = None) -> JobRecord: ...

    def confirm_receipt(self, session_id: str, operation_id: str) -> dict[str, Any]: ...

    def advance_and_settle(self, session: ValidateSessionProtocol, duration_s: float) -> tuple[JobRecord, ...]: ...

    def recover_from_store(
        self,
        session: ValidateSessionProtocol,
        *,
        scenario: ScenarioSpec,
    ) -> dict[str, Any]: ...


@runtime_checkable
class ValidateDriverProtocol(Protocol):
    """Unified driver interface implemented identically by PythonValidateDriver and HTTPValidateClient."""

    @property
    def transport(self) -> TransportKind: ...

    @property
    def session_id(self) -> str: ...

    def call(
        self,
        customer_op: str,
        customer_payload: Mapping[str, Any] | None = None,
        *,
        client_request_id: str | None = None,
        async_mode: bool | None = None,
        timeout_s: float | None = None,
        callback_url: str | None = None,
    ) -> OperationResponse: ...

    def query_job(self, job_id: str) -> OperationResponse: ...

    def cancel_job(self, job_id: str) -> OperationResponse: ...

    def confirm_receipt(self, operation_id: str) -> OperationResponse: ...

    def read_state(self, customer_device: str | None = None) -> OperationResponse: ...

    def advance_time(self, duration_s: float) -> OperationResponse: ...

    def disconnect(self) -> None: ...

    def reconnect(self) -> None: ...

    def trigger_service_restart(self) -> dict[str, Any]: ...

    def close(self) -> None: ...


@runtime_checkable
class RuleEngineProtocol(Protocol):
    """Independent acceptance rule engine."""

    def evaluate_case(
        self,
        *,
        scenario: ScenarioSpec,
        transport: TransportKind,
        events: Sequence[ValidationEvent],
        fault_evidence: Sequence[FaultTriggerEvidence],
        final_snapshot: Mapping[str, Any],
        wall_time_ms: float,
        executed: bool = True,
        extra_metadata: Mapping[str, Any] | None = None,
    ) -> CaseVerdict: ...


@runtime_checkable
class BehaviorAnalyzerProtocol(Protocol):
    """First behavioral divergence locator."""

    def find_first_divergence(
        self,
        *,
        case_id: str,
        baseline_events: Sequence[ValidationEvent],
        candidate_events: Sequence[ValidationEvent],
    ) -> DivergencePoint | None: ...


@runtime_checkable
class HtmlReportRendererProtocol(Protocol):
    """Standalone offline HTML visualization report renderer."""

    def render_report_html(self, report: RunReport | ComparisonReport | Mapping[str, Any]) -> str: ...

    def write_report_html(self, report: RunReport | ComparisonReport | Mapping[str, Any], path: Path) -> Path: ...
