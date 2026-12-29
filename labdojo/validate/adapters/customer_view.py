"""Project transport feedback to fields an operating client can observe."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from ..contract import LifecycleFlags, OperationError, OperationResponse
from .base import BaseCustomerAdapter

_UNDELIVERED_CODES = {"REQUEST_LOST", "RECEIPT_LOST", "TIMEOUT"}
_FAULT_MESSAGES = {
    "DEVICE_BUSY": "Equipment is busy",
    "DEVICE_OFFLINE": "Equipment is unavailable",
    "POSITION_OCCUPIED": "Destination is occupied",
    "UNCERTAIN_STATE": "Carrier location requires confirmation",
    "TIMEOUT": "Operation timed out",
}
_INTERNAL_FIELDS = {
    "block_reason", "callback_attempts", "callback_delivered", "callback_url",
    "cancel_before_effective", "fault_id", "fault_ids", "fault_params",
    "fault_type", "pending_for_reconnect", "recovered_from_restart",
}


def _public_data(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _public_data(item)
            for key, item in value.items()
            if key not in _INTERNAL_FIELDS and not (key == "reason" and "candidate_slots" in value)
        }
    if isinstance(value, (list, tuple)):
        return [_public_data(item) for item in value]
    return value


def _public_error(error: OperationError | None) -> OperationError | None:
    if error is None:
        return None
    details = error.details
    injected = "fault_id" in details or "fault_type" in details
    if injected or "cancel_before_effective" in details:
        public_details = {
            key: details[key]
            for key in ("carrier_id", "candidate_slots", "job_id")
            if key in details
        }
        if error.code == "DEVICE_BUSY" and isinstance(details.get("params"), Mapping):
            retry_after_s = details["params"].get("retry_after_s")
            if type(retry_after_s) in (int, float) and retry_after_s > 0:
                public_details["retry_after_s"] = retry_after_s
        return replace(
            error,
            message=_FAULT_MESSAGES.get(error.code, "Operation could not be completed"),
            fix=None,
            details=public_details,
        )
    return replace(error, details=_public_data(details))


def customer_response(response: OperationResponse, adapter: BaseCustomerAdapter) -> OperationResponse:
    """Rebuild both response forms from the same customer-visible facts."""
    error_code = response.error.code if response.error is not None else None
    result = response.result
    if not response.transport_delivered and error_code in _UNDELIVERED_CODES:
        response = replace(
            response,
            operation_id="",
            attempt_id="",
            job_id=None,
            result={},
            error=OperationError(
                code="TIMEOUT",
                message="No response was received. Check state before retrying.",
                http_status=504,
            ),
            lifecycle=LifecycleFlags(),
            sim_time_s=0.0,
            duplicate_of=None,
        )
    else:
        if response.operation == "advance_time":
            result = {key: result[key] for key in ("time_s", "advanced_s") if key in result}
        elif response.operation in {"submit_job", "query_job", "wait_job", "cancel_job"}:
            # A job status query is an independent observation. Completion delivery
            # history and the fault affecting that delivery belong to the host.
            result = dict(result)
            if isinstance(result.get("error"), Mapping):
                job_error = OperationError.from_dict(result["error"])
                result["error"] = (
                    None if job_error.code == "RECEIPT_LOST" else _public_error(job_error).to_dict()
                )
            for field in ("deadline_sim_time_s", "lifecycle", "lifecycle_stage", "params", "timeout_s"):
                result.pop(field, None)
            if response.operation in {"query_job", "wait_job", "cancel_job"} and (
                response.ok or response.transport_delivered
            ):
                response = replace(
                    response,
                    lifecycle=replace(response.lifecycle, receipt_sent=True),
                    transport_delivered=True,
                )
        response = replace(response, error=_public_error(response.error), result=_public_data(result))

    response = replace(response, wall_time_ms=0.0, customer_status=None, customer_payload=None)
    if response.error is not None:
        code, status = adapter.map_error_code(response.error.code)
        response = replace(response, error=replace(response.error, customer_code=code, http_status=status))
    payload = adapter.translate_response(response)
    return replace(response, customer_status=payload.get("status_code"), customer_payload=payload)


def customer_notification(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a delivered notice without injector annotations or delivery telemetry."""
    public = {
        key: payload[key]
        for key in (
            "session_id", "job_id", "operation_id", "attempt_id", "client_request_id",
            "operation", "target_device", "status", "sim_time_s",
        )
        if key in payload
    }
    raw_kind = payload.get("notification_kind")
    public["notification_kind"] = (
        "job_completed" if payload.get("job_id") else "operation_completed"
    ) if raw_kind in {"duplicate_notification", "late_receipt"} else raw_kind
    if isinstance(payload.get("lifecycle"), Mapping):
        lifecycle = replace(LifecycleFlags.from_dict(dict(payload["lifecycle"])), receipt_sent=True)
        public["lifecycle"] = lifecycle.to_dict()
        public["lifecycle_stage"] = lifecycle.highest_stage()
    public["result"] = _public_data(payload.get("result", {}))
    error = payload.get("error")
    visible_error = _public_error(OperationError.from_dict(dict(error))) if isinstance(error, Mapping) else None
    public["error"] = visible_error.to_dict() if visible_error is not None else None
    return public
