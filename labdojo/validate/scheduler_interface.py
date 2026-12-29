"""Business goals and client operations available to a scheduler under test."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .contract import OperationResponse, TransportKind


@dataclass(frozen=True, slots=True)
class TransferGoal:
    """Move a named carrier, using an alternate destination if necessary."""

    carrier: str
    destination: str
    fallback: str | None = None


@dataclass(frozen=True, slots=True)
class SchedulerTask:
    """A business request in the customer adapter's carrier and slot vocabulary."""

    moves: tuple[TransferGoal, ...] = ()
    async_mode: bool = False
    cancel_after_s: float | None = None
    probe_operation: str | None = None
    verify_secondary: bool = False


class SchedulerClient(Protocol):
    """A client bound to one session, with operations and delivered feedback."""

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

    def drain_notifications(self) -> list[dict[str, Any]]: ...


@runtime_checkable
class SchedulerUnderTestProtocol(Protocol):
    """Entry point for commissioning a scheduler against a business request."""

    @property
    def name(self) -> str: ...

    @property
    def version(self) -> str: ...

    def run_scenario(
        self,
        task: SchedulerTask,
        driver: SchedulerClient,
        *,
        secondary_driver: SchedulerClient | None = None,
        notifications: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]: ...
