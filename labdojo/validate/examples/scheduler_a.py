"""Reference enterprise scheduler for public LabDojo Validate tasks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..contract import OperationResponse
from ..scheduler_interface import SchedulerClient, SchedulerTask, SchedulerUnderTestProtocol, TransferGoal

# ---------------------------------------------------------------------------
# Customer-facing synthetic enterprise protocol identifiers (zero internal IDs)
# ---------------------------------------------------------------------------

EQP_SHAKER = "SHK-01"
EQP_READER = "RDR-01"
EQP_INCUBATOR = "INC-01"
EQP_BENCH = "BENCH"
EQP_WORLD = "WORLD"

SLOT_BENCH_A1 = "BENCH:A1"
SLOT_BENCH_A2 = "BENCH:A2"
SLOT_BENCH_V1 = "BENCH:V1"
SLOT_SHAKER_NEST = "SHK-01:NEST"
SLOT_READER_TRAY = "RDR-01:TRAY"
SLOT_INCUBATOR_S1 = "INC-01:S1"

BARCODE_P1 = "BC-P1"
BARCODE_P2 = "BC-P2"
BARCODE_V1 = "BC-V1"

OP_TRANSFER_PLATE = "transfer_plate"
OP_CONFIRM_PLATE_LOCATION = "confirm_plate_location"
OP_TRAY_OPEN = "tray_open"
OP_TRAY_CLOSE = "tray_close"
OP_DOOR_OPEN = "door_open"
OP_DOOR_CLOSE = "door_close"
OP_GET_STATE = "get_state"
OP_LIST_LABWARE = "list_labware"
OP_SUBMIT_TRANSFER_JOB = "submit_transfer_job"
OP_GET_JOB = "get_job"
OP_ABORT_JOB = "abort_job"
OP_ACK_RECEIPT = "ack_receipt"
OP_TICK_SIM = "tick_sim"
OP_UNKNOWN_CALIBRATE = "calibrate_laser"

_ERROR_CODE_ALIASES: dict[str, str] = {
    "ERR_EQP_BUSY": "DEVICE_BUSY",
    "ERR_POS_OCCUPIED": "POSITION_OCCUPIED",
    "ERR_EQP_OFFLINE": "DEVICE_OFFLINE",
    "ERR_INTERLOCK_DOOR_CLOSED": "DOOR_CLOSED",
    "ERR_LABWARE_NOT_FOUND": "CARRIER_MISSING",
    "ERR_LABWARE_FORMAT_MISMATCH": "WRONG_FORMAT",
    "ERR_POS_UNKNOWN": "POSITION_UNKNOWN",
    "ERR_CMD_REJECTED": "COMMAND_REJECTED",
    "ERR_OP_UNSUPPORTED": "UNSUPPORTED_OPERATION",
    "ERR_OP_TIMEOUT": "TIMEOUT",
    "ERR_STATE_UNCERTAIN": "UNCERTAIN_STATE",
    "ERR_DUPLICATE_REQ": "DUPLICATE_REQUEST",
    "ERR_SESSION_CLOSED": "SESSION_CLOSED",
    "ERR_JOB_NOT_FOUND": "JOB_NOT_FOUND",
    "ERR_INVALID_PARAM": "INVALID_ARGUMENT",
    "ERR_INTERNAL": "INTERNAL_ERROR",
}

_TERMINAL_JOB_STATUSES: frozenset[str] = frozenset(
    {"completed", "cancelled", "failed", "uncertain"}
)


# ---------------------------------------------------------------------------
# Pure customer-side response & state inspection helpers
# ---------------------------------------------------------------------------


def extract_error_code(resp: OperationResponse) -> str | None:
    """Return normalized error code from either canonical or customer error fields."""
    if resp.error is not None:
        if resp.error.code:
            return _ERROR_CODE_ALIASES.get(resp.error.code, resp.error.code)
        if resp.error.customer_code:
            return _ERROR_CODE_ALIASES.get(resp.error.customer_code, resp.error.customer_code)
    if isinstance(resp.customer_payload, Mapping):
        err_obj = resp.customer_payload.get("error")
        if isinstance(err_obj, Mapping):
            raw_code = err_obj.get("code") or err_obj.get("customer_code")
            if isinstance(raw_code, str) and raw_code:
                return _ERROR_CODE_ALIASES.get(raw_code, raw_code)
        status_code = resp.customer_payload.get("status_code")
        if isinstance(status_code, str) and status_code in _ERROR_CODE_ALIASES:
            return _ERROR_CODE_ALIASES[status_code]
    if isinstance(resp.customer_status, str) and resp.customer_status in _ERROR_CODE_ALIASES:
        return _ERROR_CODE_ALIASES[resp.customer_status]
    return None


def extract_response_data(resp: OperationResponse) -> dict[str, Any]:
    """Extract customer-translated data dictionary with fallback to raw result."""
    if isinstance(resp.customer_payload, Mapping):
        data = resp.customer_payload.get("data")
        if isinstance(data, Mapping) and data:
            return dict(data)
    if isinstance(resp.result, Mapping):
        return dict(resp.result)
    return {}


def extract_retry_after_s(resp: OperationResponse, *, default_s: float = 1.0) -> float:
    """Read retry backoff duration in seconds from error details if provided."""
    candidates: list[Mapping[str, Any]] = []
    if resp.error is not None and isinstance(resp.error.details, Mapping):
        candidates.append(resp.error.details)
        nested = resp.error.details.get("params")
        if isinstance(nested, Mapping):
            candidates.append(nested)
    if isinstance(resp.customer_payload, Mapping):
        err = resp.customer_payload.get("error")
        if isinstance(err, Mapping) and isinstance(err.get("details"), Mapping):
            candidates.append(err["details"])
            nested = err["details"].get("params")
            if isinstance(nested, Mapping):
                candidates.append(nested)
    for src in candidates:
        raw = src.get("retry_after_s")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
            return float(raw)
        raw_ms = src.get("retry_after_ms")
        if isinstance(raw_ms, (int, float)) and not isinstance(raw_ms, bool) and raw_ms > 0:
            return float(raw_ms) / 1000.0
    return float(default_s)


def _normalize_slot_repr(raw_slot: Any) -> str | None:
    if isinstance(raw_slot, str) and raw_slot:
        return raw_slot
    if isinstance(raw_slot, Mapping):
        for key in ("port_id", "slot", "position", "slot_id"):
            val = raw_slot.get(key)
            if isinstance(val, str) and val:
                return val
    return None


def extract_barcode_state(
    state_resp: OperationResponse,
    barcode: str,
) -> dict[str, Any]:
    """Inspect a get_state / list_labware response for one customer barcode."""
    data = extract_response_data(state_resp)
    info: dict[str, Any] = {
        "barcode": barcode,
        "position": None,
        "uncertain": False,
        "confirmed": True,
        "candidate_slots": [],
    }

    carriers = data.get("carriers")
    entry: Mapping[str, Any] | None = None
    if isinstance(carriers, Mapping):
        raw_entry = carriers.get(barcode)
        if isinstance(raw_entry, Mapping):
            entry = raw_entry
        elif isinstance(raw_entry, str):
            info["position"] = raw_entry
    elif isinstance(carriers, Sequence) and not isinstance(carriers, (str, bytes)):
        for item in carriers:
            if isinstance(item, Mapping) and (item.get("id") == barcode or item.get("barcode") == barcode):
                entry = item
                break

    if entry is not None:
        pos = (
            _normalize_slot_repr(entry.get("port_id"))
            or _normalize_slot_repr(entry.get("slot"))
            or _normalize_slot_repr(entry.get("position"))
            or _normalize_slot_repr(entry.get("location"))
        )
        info["position"] = pos
        info["uncertain"] = bool(entry.get("uncertain", False) or entry.get("status") == "uncertain")
        if "confirmed" in entry:
            info["confirmed"] = bool(entry["confirmed"])
        cands = entry.get("candidate_slots")
        if isinstance(cands, Sequence) and not isinstance(cands, (str, bytes)):
            info["candidate_slots"] = [str(c) for c in cands if c]

    if info["position"] is None:
        locations = data.get("locations")
        if isinstance(locations, Mapping) and barcode in locations:
            info["position"] = _normalize_slot_repr(locations[barcode])

    if info["position"] is None:
        slots = data.get("slots")
        if isinstance(slots, Mapping):
            for slot_name, slot_entry in slots.items():
                if isinstance(slot_entry, Mapping):
                    occ = slot_entry.get("occupant") or slot_entry.get("carrier") or slot_entry.get("barcode")
                    if occ == barcode:
                        info["position"] = str(slot_name)
                        if slot_entry.get("uncertain_carrier") == barcode:
                            info["uncertain"] = True
                        break
                elif slot_entry == barcode:
                    info["position"] = str(slot_name)
                    break

    return info


def is_position_available(state_resp: OperationResponse, position: str) -> bool | None:
    """Check whether a customer slot position is reported available in get_state."""
    data = extract_response_data(state_resp)
    slots = data.get("slots")
    if isinstance(slots, Mapping) and position in slots:
        slot_entry = slots[position]
        if isinstance(slot_entry, Mapping):
            if "available" in slot_entry:
                return bool(slot_entry["available"])
            occ = slot_entry.get("occupant") or slot_entry.get("carrier")
            return occ is None
        return slot_entry is None
    return None


def extract_job_id(resp: OperationResponse) -> str | None:
    """Return job_id from an OperationResponse or its payload."""
    if resp.job_id:
        return resp.job_id
    data = extract_response_data(resp)
    raw = data.get("job_id")
    if isinstance(raw, str) and raw:
        return raw
    job_obj = data.get("job")
    if isinstance(job_obj, Mapping) and isinstance(job_obj.get("job_id"), str):
        return str(job_obj["job_id"])
    return None


def extract_job_status(resp: OperationResponse) -> str | None:
    """Return job status string from a query_job response."""
    data = extract_response_data(resp)
    for container in (data, data.get("job") if isinstance(data.get("job"), Mapping) else None):
        if isinstance(container, Mapping):
            status = container.get("status")
            if isinstance(status, str) and status:
                return status
    if resp.ok and resp.lifecycle.action_completed:
        return "completed"
    err_code = extract_error_code(resp)
    if err_code == "TIMEOUT":
        return "timed_out"
    if err_code == "UNCERTAIN_STATE":
        return "uncertain"
    return None


def safe_confirm_receipt(
    driver: SchedulerClient,
    operation_id: str | None,
    confirmed_ops: set[str] | None = None,
) -> bool:
    """Idempotently confirm receipt for an operation_id without masking errors."""
    if not operation_id:
        return False
    if confirmed_ops is not None and operation_id in confirmed_ops:
        return False
    resp = driver.confirm_receipt(operation_id)
    if confirmed_ops is not None:
        confirmed_ops.add(operation_id)
    return bool(resp.ok)


def query_world_state(driver: SchedulerClient) -> OperationResponse:
    """Query global workcell state through the customer get_state interface."""
    return driver.call(OP_GET_STATE, {"equipment_id": EQP_WORLD})


def poll_async_job_to_completion(
    driver: SchedulerClient,
    job_id: str,
    *,
    max_total_sim_s: float,
    step_s: float = 1.0,
) -> tuple[str | None, OperationResponse]:
    """Poll an async job via query_job + advance_time without re-submitting."""
    last_resp = driver.query_job(job_id)
    status = extract_job_status(last_resp)
    elapsed_s = 0.0
    step = max(0.5, float(step_s))

    while status not in _TERMINAL_JOB_STATUSES and elapsed_s < max_total_sim_s:
        driver.advance_time(step)
        elapsed_s += step
        last_resp = driver.query_job(job_id)
        status = extract_job_status(last_resp)

    return status, last_resp


# ---------------------------------------------------------------------------
# Compliant Enterprise Scheduler (SchedulerA)
# ---------------------------------------------------------------------------


class SchedulerA:
    """Reference strategy that reconciles uncertain actions before taking another step."""

    _client_timeout_s = 2.5
    _estimated_transfer_s = 2.0

    def __init__(self, *, version: str = "1.1.0") -> None:
        self._name = "scheduler_a"
        self._version = version

    @property
    def name(self) -> str:
        return self._name

    @property
    def version(self) -> str:
        return self._version

    def run_scenario(
        self,
        task: SchedulerTask,
        driver: SchedulerClient,
        *,
        secondary_driver: SchedulerClient | None = None,
        notifications: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        _ = notifications
        summary: dict[str, Any] = {}
        if task.probe_operation is not None:
            probe = driver.call(task.probe_operation, client_request_id="probe")
            summary["probe_error"] = extract_error_code(probe)

        secondary_before = None
        if task.verify_secondary and secondary_driver is not None:
            secondary_before = extract_response_data(query_world_state(secondary_driver)).get("carriers")

        completed = 0
        for index, goal in enumerate(task.moves, start=1):
            request_id = f"transfer-{index}"
            if not self._prepare_destination(driver, goal.destination, request_id):
                break
            if task.async_mode:
                success = self._transfer_async(driver, goal, request_id, task.cancel_after_s)
            else:
                success = self._transfer_sync(driver, goal, request_id, summary)
            if not success:
                break
            completed += 1

        if task.verify_secondary:
            summary["session_isolation_intact"] = False
            if secondary_driver is not None and secondary_before is not None:
                secondary_after = extract_response_data(query_world_state(secondary_driver)).get("carriers")
                summary["session_isolation_intact"] = (
                    driver.session_id != secondary_driver.session_id
                    and secondary_after == secondary_before
                )
        return {**summary, "completed_transfers": completed}

    def _prepare_destination(self, driver: SchedulerClient, destination: str, request_id: str) -> bool:
        if destination == SLOT_READER_TRAY:
            op, equipment = OP_TRAY_OPEN, EQP_READER
        elif destination == SLOT_INCUBATOR_S1:
            op, equipment = OP_DOOR_OPEN, EQP_INCUBATOR
        else:
            return True

        for attempt in range(3):
            response = driver.call(op, {"equipment_id": equipment}, client_request_id=f"{request_id}-access-{attempt}")
            if response.ok:
                return True
            error = extract_error_code(response)
            if error == "DEVICE_BUSY":
                driver.advance_time(extract_retry_after_s(response))
            elif error == "DEVICE_OFFLINE":
                driver.disconnect()
                driver.reconnect()
                if not query_world_state(driver).ok:
                    return False
            else:
                return False
        return False

    @staticmethod
    def _move(driver: SchedulerClient, goal: TransferGoal, request_id: str) -> OperationResponse:
        return driver.call(
            OP_TRANSFER_PLATE,
            {"barcode": goal.carrier, "destination": goal.destination},
            client_request_id=request_id,
        )

    def _transfer_sync(
        self, driver: SchedulerClient, goal: TransferGoal, request_id: str, summary: dict[str, Any]
    ) -> bool:
        response = self._move(driver, goal, request_id)
        if response.ok:
            return safe_confirm_receipt(driver, response.operation_id)
        error = extract_error_code(response)
        if error in {"TIMEOUT", "UNCERTAIN_STATE"}:
            return self._recover_transfer(driver, goal, request_id, response, summary)
        if error == "POSITION_OCCUPIED":
            return self._handle_occupied(driver, goal, request_id)
        return False

    def _recover_transfer(
        self,
        driver: SchedulerClient,
        goal: TransferGoal,
        request_id: str,
        response: OperationResponse,
        summary: dict[str, Any],
    ) -> bool:
        state = query_world_state(driver)
        if not state.ok:
            return False
        carrier = extract_barcode_state(state, goal.carrier)
        observed_position = carrier["position"]
        if carrier["uncertain"] or not carrier["confirmed"]:
            # A delivered response can acknowledge placement even though the
            # recovered inventory requires a separate location confirmation.
            if observed_position is None and response.transport_delivered and response.lifecycle.action_effective:
                observed_position = goal.destination
            if observed_position not in carrier["candidate_slots"]:
                return False
            confirmation = driver.call(
                OP_CONFIRM_PLATE_LOCATION,
                {"barcode": goal.carrier, "position": observed_position},
                client_request_id=f"{request_id}-confirm-location",
            )
            summary["location_confirmed"] = confirmation.ok
            summary["reexecuted_after_restart"] = False
            if not confirmation.ok:
                return False
        if observed_position is None:
            return False
        if observed_position == goal.destination:
            return True
        retry = self._move(driver, goal, f"{request_id}-retry")
        if retry.ok:
            return safe_confirm_receipt(driver, retry.operation_id)
        if extract_error_code(retry) == "POSITION_OCCUPIED":
            return self._handle_occupied(driver, goal, request_id)
        return False

    def _handle_occupied(self, driver: SchedulerClient, goal: TransferGoal, request_id: str) -> bool:
        if goal.fallback is None:
            return False
        state = query_world_state(driver)
        if not state.ok or is_position_available(state, goal.fallback) is not True:
            return False
        if not self._prepare_destination(driver, goal.fallback, f"{request_id}-fallback"):
            return False
        result = self._move(driver, TransferGoal(goal.carrier, goal.fallback), f"{request_id}-fallback")
        return result.ok and safe_confirm_receipt(driver, result.operation_id)

    def _submit_transfer(self, driver: SchedulerClient, goal: TransferGoal, request_id: str) -> OperationResponse:
        return driver.call(
            OP_SUBMIT_TRANSFER_JOB,
            {
                "barcode": goal.carrier,
                "destination": goal.destination,
                "duration_ms": int(self._estimated_transfer_s * 1000),
            },
            client_request_id=request_id,
            timeout_s=self._client_timeout_s,
        )

    def _transfer_async(
        self, driver: SchedulerClient, goal: TransferGoal, request_id: str, cancel_after_s: float | None
    ) -> bool:
        submitted = self._submit_transfer(driver, goal, request_id)
        job_id = extract_job_id(submitted)
        if not job_id:
            if extract_error_code(submitted) == "TIMEOUT":
                query_world_state(driver)
            return False
        if cancel_after_s is not None:
            driver.advance_time(cancel_after_s)
            cancelled = driver.cancel_job(job_id)
            return cancelled.ok and extract_job_status(cancelled) == "cancelled"

        driver.advance_time(self._client_timeout_s)
        return self._finish_job(driver, goal, request_id, job_id, submitted.operation_id)

    def _finish_job(
        self,
        driver: SchedulerClient,
        goal: TransferGoal,
        request_id: str,
        job_id: str,
        operation_id: str,
    ) -> bool:
        status, _ = poll_async_job_to_completion(driver, job_id, max_total_sim_s=12.0)
        if status != "completed":
            return False
        confirmed: set[str] = set()
        for note in driver.drain_notifications():
            if note.get("job_id") == job_id and note.get("status") == "completed":
                safe_confirm_receipt(driver, note.get("operation_id"), confirmed)
        return True


assert isinstance(SchedulerA(), SchedulerUnderTestProtocol)

__all__ = [
    "BARCODE_P1",
    "BARCODE_P2",
    "BARCODE_V1",
    "EQP_BENCH",
    "EQP_INCUBATOR",
    "EQP_READER",
    "EQP_SHAKER",
    "EQP_WORLD",
    "OP_ABORT_JOB",
    "OP_ACK_RECEIPT",
    "OP_CONFIRM_PLATE_LOCATION",
    "OP_DOOR_CLOSE",
    "OP_DOOR_OPEN",
    "OP_GET_JOB",
    "OP_GET_STATE",
    "OP_LIST_LABWARE",
    "OP_SUBMIT_TRANSFER_JOB",
    "OP_TICK_SIM",
    "OP_TRANSFER_PLATE",
    "OP_TRAY_CLOSE",
    "OP_TRAY_OPEN",
    "OP_UNKNOWN_CALIBRATE",
    "SLOT_BENCH_A1",
    "SLOT_BENCH_A2",
    "SLOT_BENCH_V1",
    "SLOT_INCUBATOR_S1",
    "SLOT_READER_TRAY",
    "SLOT_SHAKER_NEST",
    "SchedulerA",
    "extract_barcode_state",
    "extract_error_code",
    "extract_job_id",
    "extract_job_status",
    "extract_response_data",
    "extract_retry_after_s",
    "is_position_available",
    "poll_async_job_to_completion",
    "query_world_state",
    "safe_confirm_receipt",
]
