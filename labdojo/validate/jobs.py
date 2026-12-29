"""Async job manager with 6-stage lifecycle, callbacks, disconnect, and multi-session isolation.

Implements ``AsyncJobManagerProtocol`` with:
- Strict 6-stage lifecycle tracking (``request_received``, ``action_started``,
  ``action_effective``, ``action_completed``, ``receipt_sent``, ``client_confirmed``)
  never collapsed into binary success/failure.
- Async submission, polling (``query_job`` / ``list_jobs``), deterministic time
  advancement and due settlement (``advance_and_settle`` / ``wait_job``).
- Client timeout (``timed_out``) and cancellation (``cancel_job``), strictly
  refusing silent rollback or duplicate execution once ``action_effective`` is True.
- Completion notifications via Python callbacks and local HTTP webhooks, including
  explicit ``late_receipt`` and ``duplicate_notification`` dispatch.
- Explicit client receipt confirmation (``confirm_receipt``).
- Client disconnect/reconnect handling with durable undelivered notification queueing.
- Per-session locking (``session_id`` level) ensuring zero crosstalk under concurrent access.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
import json
import math
import threading
from typing import Any
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit
import uuid

from .contract import (
    IdempotencyPolicy,
    JobRecord,
    LifecycleFlags,
    OperationError,
    OperationRequest,
    OperationResponse,
    ScenarioSpec,
    WorkcellSpec,
    canonical_sha256,
)
from .persistence import SQLiteValidateStore
from .protocols import (
    AsyncJobManagerProtocol,
    EventRecorderProtocol,
    FaultInjectorProtocol,
    ValidateSessionProtocol,
)
from .recovery import ServiceRecoveryManager
from .time_manager import TimeManager


_EPSILON_S = 1e-12
_TERMINAL_STATUSES = frozenset({"completed", "cancelled", "failed", "uncertain"})


WebhookSender = Callable[[str, dict[str, Any], float], tuple[bool, str | None]]


def default_http_webhook_sender(
    url: str,
    payload: dict[str, Any],
    timeout_s: float,
) -> tuple[bool, str | None]:
    """Post directly to the local hook, bypassing proxies and never following redirects."""
    try:
        target = urlsplit(url)
        if (target.scheme != "http" or target.hostname not in ("127.0.0.1", "localhost")
                or target.username is not None or target.fragment):
            return False, "Validate callbacks require a loopback HTTP URL without credentials"
        path = target.path or "/"
        if target.query:
            path += "?" + target.query
        body = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        conn = HTTPConnection("127.0.0.1", target.port, timeout=timeout_s)
        try:
            conn.request("POST", path, body, {"Content-Type": "application/json; charset=utf-8"})
            with conn.getresponse() as resp:
                return (True, None) if 200 <= resp.status < 300 else (False, f"HTTP {resp.status}")
        finally:
            conn.close()
    except (HTTPException, OSError, ValueError, TypeError) as exc:
        return False, type(exc).__name__


def _extract_idempotency_key(request: OperationRequest, policy: IdempotencyPolicy | None) -> str | None:
    if policy is None or policy.mode == "none":
        return None
    if policy.mode == "client_request_id":
        return request.client_request_id
    if policy.mode == "operation_token":
        token = request.params.get(policy.key_field)
        if isinstance(token, str) and token:
            return token
        return request.operation_id or request.client_request_id
    return None


def _request_fingerprint(request: OperationRequest) -> str:
    return canonical_sha256(
        {
            "operation": request.operation,
            "target_device": request.target_device,
            "params": request.params,
        }
    )


@dataclass
class _SessionRuntime:
    """Isolated per-session async state guarded exclusively by its own RLock."""

    lock: threading.RLock = field(default_factory=threading.RLock)
    jobs: dict[str, JobRecord] = field(default_factory=dict)
    requests: dict[str, OperationRequest] = field(default_factory=dict)
    effective_at_sim_s: dict[str, float] = field(default_factory=dict)
    was_timed_out: dict[str, bool] = field(default_factory=dict)
    callbacks: dict[str, Callable[[dict[str, Any]], None]] = field(default_factory=dict)
    effective_operation_ids: set[str] = field(default_factory=set)
    effective_job_ids: set[str] = field(default_factory=set)
    suppress_receipt_jobs: set[str] = field(default_factory=set)
    disconnected: bool = False
    pending_notifications: list[dict[str, Any]] = field(default_factory=list)
    delivered_notifications: list[dict[str, Any]] = field(default_factory=list)
    job_counter: int = 0
    time_manager: TimeManager | None = None
    event_recorder: EventRecorderProtocol | None = None
    fault_injector: FaultInjectorProtocol | None = None
    suppress_completion: Callable[[JobRecord, OperationRequest, float], bool] | None = None


class AsyncJobManager(AsyncJobManagerProtocol):
    """Async job lifecycle, callbacks, disconnect/reconnect, and recovery manager."""

    def __init__(
        self,
        *,
        store: SQLiteValidateStore | None = None,
        time_manager: TimeManager | None = None,
        event_recorder: EventRecorderProtocol | None = None,
        fault_injector: FaultInjectorProtocol | None = None,
        webhook_timeout_s: float = 2.0,
        webhook_sender: WebhookSender | None = None,
    ) -> None:
        self._store = store
        self._default_time_manager = time_manager or TimeManager(mode="fast_sim")
        self._default_event_recorder = event_recorder
        self._default_fault_injector = fault_injector
        self._webhook_timeout_s = float(webhook_timeout_s)
        self._webhook_sender = webhook_sender or default_http_webhook_sender
        self._meta_lock = threading.RLock()
        self._sessions: dict[str, _SessionRuntime] = {}

    @property
    def store(self) -> SQLiteValidateStore | None:
        return self._store

    @property
    def time_manager(self) -> TimeManager:
        return self._default_time_manager

    def _get_runtime(self, session_id: str) -> _SessionRuntime:
        with self._meta_lock:
            rt = self._sessions.get(session_id)
            if rt is None:
                rt = _SessionRuntime()
                self._sessions[session_id] = rt
            return rt

    def _session_time_manager(self, rt: _SessionRuntime) -> TimeManager:
        return rt.time_manager if rt.time_manager is not None else self._default_time_manager

    def _session_event_recorder(self, rt: _SessionRuntime) -> EventRecorderProtocol | None:
        return rt.event_recorder if rt.event_recorder is not None else self._default_event_recorder

    def _session_fault_injector(self, rt: _SessionRuntime) -> FaultInjectorProtocol | None:
        return rt.fault_injector if rt.fault_injector is not None else self._default_fault_injector

    def register_session(
        self,
        session_id: str,
        *,
        scenario: ScenarioSpec | Mapping[str, Any] | None = None,
        workcell: WorkcellSpec | Mapping[str, Any] | None = None,
        seed: int | None = None,
        parameter_snapshot: Mapping[str, Any] | None = None,
        parameter_snapshot_digest: str | None = None,
        time_manager: TimeManager | None = None,
        event_recorder: EventRecorderProtocol | None = None,
        fault_injector: FaultInjectorProtocol | None = None,
        suppress_completion: Callable[[JobRecord, OperationRequest, float], bool] | None = None,
    ) -> None:
        """Configure optional per-session dependencies and persist session metadata."""
        rt = self._get_runtime(session_id)
        with rt.lock:
            if time_manager is not None:
                rt.time_manager = time_manager
            if event_recorder is not None:
                rt.event_recorder = event_recorder
            if fault_injector is not None:
                rt.fault_injector = fault_injector
            if suppress_completion is not None:
                rt.suppress_completion = suppress_completion
            if self._store is not None:
                fault_state = fault_injector.export_state() if fault_injector is not None else None
                self._store.upsert_session(
                    session_id,
                    scenario=scenario,
                    workcell=workcell,
                    seed=seed,
                    parameter_snapshot=parameter_snapshot,
                    parameter_snapshot_digest=parameter_snapshot_digest,
                    fault_state=fault_state,
                    sim_time_s=self._session_time_manager(rt).sim_time_s,
                    disconnected=rt.disconnected,
                )

    def persist_session_state(
        self,
        session: ValidateSessionProtocol,
        *,
        scenario: ScenarioSpec | Mapping[str, Any] | None = None,
        workcell: WorkcellSpec | Mapping[str, Any] | None = None,
        fault_injector: FaultInjectorProtocol | None = None,
    ) -> None:
        """Flush current session snapshot and fault injector state to SQLite."""
        if self._store is None:
            return
        rt = self._get_runtime(session.session_id)
        with rt.lock:
            fi = fault_injector if fault_injector is not None else self._session_fault_injector(rt)
            fault_state = fi.export_state() if fi is not None else None
            self._store.upsert_session(
                session.session_id,
                scenario=scenario,
                workcell=workcell,
                parameter_snapshot=session.parameter_snapshot,
                parameter_snapshot_digest=session.parameter_snapshot_digest,
                fault_state=fault_state,
                sim_time_s=session.sim_time_s,
                disconnected=rt.disconnected,
            )

    def has_effective_operation(
        self,
        session_id: str,
        *,
        operation_id: str | None = None,
        job_id: str | None = None,
    ) -> bool:
        """Check memory and durable SQLite to prevent executing an effective action twice."""
        if operation_id is None and job_id is None:
            raise ValueError("Provide at least one of operation_id or job_id")
        rt = self._get_runtime(session_id)
        with rt.lock:
            return self._has_effective_locked(rt, session_id, operation_id=operation_id, job_id=job_id)

    def _has_effective_locked(
        self,
        rt: _SessionRuntime,
        session_id: str,
        *,
        operation_id: str | None = None,
        job_id: str | None = None,
    ) -> bool:
        if operation_id is not None and operation_id in rt.effective_operation_ids:
            return True
        if job_id is not None and job_id in rt.effective_job_ids:
            return True
        if job_id is not None:
            existing_job = rt.jobs.get(job_id)
            if existing_job is not None and existing_job.lifecycle.action_effective:
                return True
        if operation_id is not None:
            for existing_job in rt.jobs.values():
                if existing_job.operation_id == operation_id and existing_job.lifecycle.action_effective:
                    return True
        if self._store is not None:
            return self._store.has_effective_operation(
                session_id,
                operation_id=operation_id,
                job_id=job_id,
            )
        return False

    def _record_event(
        self,
        rt: _SessionRuntime,
        *,
        session_id: str,
        sim_time_s: float,
        event_type: str,
        job: JobRecord | None = None,
        request: OperationRequest | None = None,
        caller: str = "async_job_manager",
        accepted: bool | None = None,
        effective: bool | None = None,
        delivered: bool | None = None,
        client_confirmed: bool | None = None,
        fault_id: str | None = None,
        fault_type: str | None = None,
        error_code: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> int:
        recorder = self._session_event_recorder(rt)
        if recorder is None:
            return 0
        transport = request.transport if request is not None else "python"
        ev = recorder.record(
            session_id=session_id,
            sim_time_s=sim_time_s,
            caller=caller,
            transport=transport,
            event_type=event_type,
            operation=(job.operation if job is not None else (request.operation if request is not None else None)),
            operation_id=(
                job.operation_id if job is not None else (request.operation_id if request is not None else None)
            ),
            attempt_id=(job.attempt_id if job is not None else (request.attempt_id if request is not None else None)),
            client_request_id=(
                job.client_request_id
                if job is not None
                else (request.client_request_id if request is not None else None)
            ),
            job_id=job.job_id if job is not None else None,
            device_id=(
                job.target_device if job is not None else (request.target_device if request is not None else None)
            ),
            carrier_id=(
                job.params.get("carrier_id")
                if job is not None and isinstance(job.params.get("carrier_id"), str)
                else (
                    request.params.get("carrier_id")
                    if request is not None and isinstance(request.params.get("carrier_id"), str)
                    else None
                )
            ),
            accepted=accepted,
            effective=effective,
            delivered=delivered,
            client_confirmed=client_confirmed,
            fault_id=fault_id,
            fault_type=fault_type,
            error_code=error_code,
            payload=dict(payload or {}),
        )
        return ev.event_seq

    def _persist_job_and_operation(
        self,
        rt: _SessionRuntime,
        job: JobRecord,
        *,
        request: OperationRequest | None = None,
        ok: bool | None = None,
        sim_time_s: float | None = None,
        transport_delivered: bool | None = None,
        duplicate_of: str | None = None,
    ) -> None:
        if job.lifecycle.action_effective:
            rt.effective_operation_ids.add(job.operation_id)
            rt.effective_job_ids.add(job.job_id)
        rt.jobs[job.job_id] = job
        if self._store is None:
            return
        tm = self._session_time_manager(rt)
        effective_sim_time = sim_time_s if sim_time_s is not None else tm.sim_time_s
        delivered_flag = (
            transport_delivered if transport_delivered is not None else job.lifecycle.receipt_sent
        )
        with self._store.transaction():
            self._store.save_job(job)
            self._store.upsert_operation(
                session_id=job.session_id,
                operation_id=job.operation_id,
                attempt_id=job.attempt_id,
                client_request_id=job.client_request_id,
                job_id=job.job_id,
                operation=job.operation,
                target_device=job.target_device,
                params=job.params,
                lifecycle=job.lifecycle,
                ok=ok,
                result=job.result,
                error=job.error,
                sim_time_s=effective_sim_time,
                wall_time_ms=tm.wall_time_ms,
                transport=request.transport if request is not None else "python",
                caller=request.caller if request is not None else "scheduler",
                transport_delivered=delivered_flag,
                duplicate_of=duplicate_of,
            )
            fi = self._session_fault_injector(rt)
            self._store.upsert_session(
                job.session_id,
                sim_time_s=effective_sim_time,
                fault_state=(fi.export_state() if fi is not None else None),
                disconnected=rt.disconnected,
            )

    def _next_job_id(self, rt: _SessionRuntime, session_id: str) -> str:
        rt.job_counter += 1
        candidate = f"job-{session_id}-{rt.job_counter:04d}"
        while candidate in rt.jobs or (self._store is not None and self._store.get_job(session_id, candidate) is not None):
            rt.job_counter += 1
            candidate = f"job-{session_id}-{rt.job_counter:04d}"
        return candidate

    def _build_notification_payload(
        self,
        job: JobRecord,
        *,
        notification_kind: str,
        sim_time_s: float,
        wall_time_ms: float,
        is_late: bool,
        is_duplicate: bool,
        attempt_number: int,
        extra_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "notification_kind": notification_kind,
            "session_id": job.session_id,
            "job_id": job.job_id,
            "operation_id": job.operation_id,
            "attempt_id": job.attempt_id,
            "client_request_id": job.client_request_id,
            "operation": job.operation,
            "target_device": job.target_device,
            "status": job.status,
            "lifecycle": job.lifecycle.to_dict(),
            "lifecycle_stage": job.lifecycle.highest_stage(),
            "sim_time_s": sim_time_s,
            "wall_time_ms": wall_time_ms,
            "result": dict(job.result),
            "error": job.error.to_dict() if job.error is not None else None,
            "is_late": is_late,
            "is_duplicate": is_duplicate,
            "attempt_number": attempt_number,
        }
        if extra_payload:
            payload["extra"] = dict(extra_payload)
        return payload

    def _dispatch_notification_locked(
        self,
        rt: _SessionRuntime,
        job: JobRecord,
        *,
        notification_kind: str,
        sim_time_s: float,
        is_late: bool = False,
        is_duplicate: bool = False,
        suppress_delivery: bool = False,
        update_receipt_flag: bool = True,
        extra_payload: Mapping[str, Any] | None = None,
    ) -> tuple[JobRecord, dict[str, Any]]:
        """Attempt or queue notification delivery while respecting disconnect and fault state."""
        if (
            notification_kind in {"job_completed", "late_receipt"}
            and rt.suppress_completion is not None
            and job.job_id in rt.requests
        ):
            suppress_delivery = (
                rt.suppress_completion(job, rt.requests[job.job_id], sim_time_s)
                or suppress_delivery
            )
        tm = self._session_time_manager(rt)
        wall_ms = tm.wall_time_ms
        attempt_number = job.callback_attempts + 1
        payload = self._build_notification_payload(
            job,
            notification_kind=notification_kind,
            sim_time_s=sim_time_s,
            wall_time_ms=wall_ms,
            is_late=is_late,
            is_duplicate=is_duplicate,
            attempt_number=attempt_number,
            extra_payload=extra_payload,
        )

        py_callback = rt.callbacks.get(job.job_id)
        target_url = job.callback_url
        delivered = False
        pending_for_reconnect = False
        error_msg: str | None = None

        if suppress_delivery:
            delivered = False
            pending_for_reconnect = False
            error_msg = "receipt_lost"
        elif rt.disconnected:
            delivered = False
            pending_for_reconnect = True
            error_msg = "client_disconnected"
        else:
            errors: list[str] = []
            any_channel_attempted = False

            if py_callback is not None:
                any_channel_attempted = True
                try:
                    py_callback(dict(payload))
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"python_callback:{type(exc).__name__}:{exc}")

            if target_url:
                any_channel_attempted = True
                ok_http, http_err = self._webhook_sender(target_url, payload, self._webhook_timeout_s)
                if not ok_http:
                    errors.append(f"webhook:{http_err or 'delivery_failed'}")

            if errors:
                delivered = False
                pending_for_reconnect = True
                error_msg = "; ".join(errors)
            else:
                delivered = True
                if not any_channel_attempted:
                    # In-band notification recorded as delivered while client is connected.
                    delivered = True

        cb_record_id: int | None = None
        if self._store is not None:
            cb_rec = self._store.record_callback(
                session_id=job.session_id,
                job_id=job.job_id,
                operation_id=job.operation_id,
                notification_kind=notification_kind,
                target_url=target_url,
                attempt_number=attempt_number,
                is_late=is_late,
                is_duplicate=is_duplicate,
                delivered=delivered,
                pending_for_reconnect=pending_for_reconnect,
                payload=payload,
                error_message=error_msg,
                sim_time_s=sim_time_s,
                wall_time_ms=wall_ms,
            )
            cb_record_id = cb_rec.callback_id

        envelope = dict(payload)
        envelope["callback_id"] = cb_record_id
        envelope["delivered"] = delivered
        envelope["pending_for_reconnect"] = pending_for_reconnect
        envelope["error_message"] = error_msg

        if pending_for_reconnect:
            rt.pending_notifications.append(envelope)
        elif delivered:
            rt.delivered_notifications.append(envelope)

        new_lifecycle = job.lifecycle
        if delivered and update_receipt_flag:
            new_lifecycle = replace(job.lifecycle, receipt_sent=True)

        updated_job = replace(
            job,
            lifecycle=new_lifecycle,
            callback_attempts=attempt_number,
            callback_delivered=(job.callback_delivered or delivered),
        )
        req = rt.requests.get(job.job_id)
        ok_val = True if updated_job.status == "completed" else (False if updated_job.status in ("failed", "timed_out") else None)
        self._persist_job_and_operation(
            rt,
            updated_job,
            request=req,
            ok=ok_val,
            sim_time_s=sim_time_s,
            transport_delivered=delivered,
        )
        self._record_event(
            rt,
            session_id=updated_job.session_id,
            sim_time_s=sim_time_s,
            event_type=notification_kind,
            job=updated_job,
            request=req,
            accepted=updated_job.lifecycle.request_received,
            effective=updated_job.lifecycle.action_effective,
            delivered=delivered,
            client_confirmed=updated_job.lifecycle.client_confirmed,
            payload={
                "is_late": is_late,
                "is_duplicate": is_duplicate,
                "attempt_number": attempt_number,
                "pending_for_reconnect": pending_for_reconnect,
                "error_message": error_msg,
            },
        )
        return updated_job, envelope

    def _execute_physical_action_locked(
        self,
        rt: _SessionRuntime,
        session: ValidateSessionProtocol,
        job: JobRecord,
        request: OperationRequest,
        *,
        mark_completed: bool,
        sim_time_s: float,
    ) -> JobRecord:
        """Execute underlying session operation at most once per effective operation."""
        fi = self._session_fault_injector(rt)

        # Strict anti-duplicate guard: NEVER re-execute an already-effective operation.
        if self._has_effective_locked(rt, job.session_id, operation_id=job.operation_id, job_id=job.job_id):
            updated_lifecycle = replace(
                job.lifecycle,
                action_effective=True,
                action_completed=(job.lifecycle.action_completed or mark_completed),
            )
            new_status = "completed" if mark_completed else job.status
            updated_job = replace(
                job,
                status=new_status,
                lifecycle=updated_lifecycle,
                completed_sim_time_s=(sim_time_s if mark_completed else job.completed_sim_time_s),
                error=(None if mark_completed and job.status == "effective" else job.error),
            )
            self._persist_job_and_operation(
                rt,
                updated_job,
                request=request,
                ok=(True if mark_completed else None),
                sim_time_s=sim_time_s,
            )
            if mark_completed:
                was_late = rt.was_timed_out.get(job.job_id, False)
                notif_kind = "late_receipt" if was_late else "job_completed"
                suppress_receipt = job.job_id in rt.suppress_receipt_jobs
                rt.suppress_receipt_jobs.discard(job.job_id)
                updated_job, _ = self._dispatch_notification_locked(
                    rt,
                    updated_job,
                    notification_kind=notif_kind,
                    sim_time_s=sim_time_s,
                    is_late=was_late,
                    suppress_delivery=suppress_receipt,
                )
            return updated_job

        resp: OperationResponse = session.execute_operation(request, use_native_cli_request_id=False)
        resp_flags = resp.lifecycle
        became_effective = bool(resp_flags.action_effective or resp.ok)
        became_completed = bool(mark_completed and (resp_flags.action_completed or resp.ok))

        if resp.ok and became_effective:
            new_lifecycle = LifecycleFlags(
                request_received=True,
                action_started=True,
                action_effective=True,
                action_completed=became_completed,
                receipt_sent=job.lifecycle.receipt_sent,
                client_confirmed=job.lifecycle.client_confirmed,
            )
            updated_job = replace(
                job,
                status=("completed" if became_completed else "effective"),
                lifecycle=new_lifecycle,
                completed_sim_time_s=(sim_time_s if became_completed else None),
                result=dict(resp.result),
                error=None,
            )
            self._persist_job_and_operation(
                rt,
                updated_job,
                request=request,
                ok=(True if became_completed else None),
                sim_time_s=sim_time_s,
                transport_delivered=False,
            )
            self._record_event(
                rt,
                session_id=updated_job.session_id,
                sim_time_s=sim_time_s,
                event_type="action_effective",
                job=updated_job,
                request=request,
                accepted=True,
                effective=True,
                delivered=False,
                client_confirmed=updated_job.lifecycle.client_confirmed,
            )

            # Optional post-execution fault check (e.g., receipt_lost, response_delay).
            suppress_receipt = False
            post_fault = fi.match_post_execution(request, sim_time_s=sim_time_s) if fi is not None else None
            if post_fault is not None:
                seq = self._record_event(
                    rt,
                    session_id=updated_job.session_id,
                    sim_time_s=sim_time_s,
                    event_type="fault_injected",
                    job=updated_job,
                    request=request,
                    accepted=True,
                    effective=True,
                    delivered=False,
                    fault_id=post_fault.fault_id,
                    fault_type=post_fault.fault_type,
                )
                fi.mark_triggered(post_fault.fault_id, event_seq=seq, sim_time_s=sim_time_s)
                if post_fault.fault_type == "receipt_lost":
                    suppress_receipt = True
                    if not became_completed:
                        rt.suppress_receipt_jobs.add(updated_job.job_id)
                elif post_fault.fault_type == "response_delay":
                    delay_s = float(post_fault.params.get("delay_s", 0.5))
                    self._session_time_manager(rt).apply_delay(delay_s, advance_sim=False)
                elif post_fault.fault_type == "uncertain_state":
                    updated_job = replace(
                        updated_job,
                        status="uncertain",
                        error=OperationError(
                            code="UNCERTAIN_STATE",
                            message="Injected uncertain state after physical execution",
                            retryable=False,
                        ),
                    )
                    self._persist_job_and_operation(
                        rt,
                        updated_job,
                        request=request,
                        ok=False,
                        sim_time_s=sim_time_s,
                        transport_delivered=False,
                    )
                    return updated_job

            if became_completed:
                was_late = rt.was_timed_out.get(job.job_id, False)
                notif_kind = "late_receipt" if was_late else "job_completed"
                updated_job, _ = self._dispatch_notification_locked(
                    rt,
                    updated_job,
                    notification_kind=notif_kind,
                    sim_time_s=sim_time_s,
                    is_late=was_late,
                    suppress_delivery=suppress_receipt,
                )
            return updated_job

        # Execution failed without becoming effective.
        fail_error = resp.error or OperationError(
            code="COMMAND_REJECTED",
            message=f"Operation {job.operation!r} failed during execution",
            retryable=False,
        )
        new_lifecycle = LifecycleFlags(
            request_received=True,
            action_started=True,
            action_effective=bool(resp_flags.action_effective),
            action_completed=False,
            receipt_sent=job.lifecycle.receipt_sent,
            client_confirmed=job.lifecycle.client_confirmed,
        )
        failed_job = replace(
            job,
            status="failed",
            lifecycle=new_lifecycle,
            completed_sim_time_s=sim_time_s,
            result=dict(resp.result),
            error=fail_error,
        )
        self._persist_job_and_operation(
            rt,
            failed_job,
            request=request,
            ok=False,
            sim_time_s=sim_time_s,
            transport_delivered=False,
        )
        failed_job, _ = self._dispatch_notification_locked(
            rt,
            failed_job,
            notification_kind="job_failed",
            sim_time_s=sim_time_s,
        )
        return failed_job

    # ------------------------------------------------------------------
    # AsyncJobManagerProtocol methods
    # ------------------------------------------------------------------

    def submit_job(
        self,
        session: ValidateSessionProtocol,
        request: OperationRequest,
        *,
        duration_s: float,
        callback: Callable[[dict[str, Any]], None] | None = None,
        effective_after_s: float | None = None,
        idempotency_policy: IdempotencyPolicy | None = None,
    ) -> JobRecord:
        dur = float(duration_s)
        if not math.isfinite(dur) or dur < 0.0:
            raise ValueError(f"duration_s must be finite and >= 0, got {duration_s!r}")
        if effective_after_s is not None:
            eff_after = float(effective_after_s)
            if not math.isfinite(eff_after) or eff_after < 0.0 or eff_after > dur + _EPSILON_S:
                raise ValueError(f"effective_after_s must satisfy 0 <= effective_after_s <= duration_s, got {effective_after_s!r}")
        else:
            eff_after = dur

        session_id = request.session_id or session.session_id
        rt = self._get_runtime(session_id)

        with rt.lock:
            tm = self._session_time_manager(rt)
            now_sim = float(session.sim_time_s)
            tm.sync_sim_time(now_sim)

            operation_id = request.operation_id or f"op-{uuid.uuid4().hex[:12]}"
            attempt_id = request.attempt_id or f"att-{uuid.uuid4().hex[:10]}"
            norm_request = replace(
                request,
                session_id=session_id,
                operation_id=operation_id,
                attempt_id=attempt_id,
            )

            # Explicit idempotency check ONLY when caller enables IdempotencyPolicy.mode != "none".
            idem_key = _extract_idempotency_key(norm_request, idempotency_policy)
            req_digest = _request_fingerprint(norm_request)
            if self._store is not None and idempotency_policy is not None and idempotency_policy.mode != "none" and idem_key:
                cached = self._store.get_idempotency_record(session_id, idem_key, policy=idempotency_policy)
                if cached is not None:
                    if idempotency_policy.reject_conflicting_payload and cached.request_digest != req_digest:
                        conflict_job = JobRecord(
                            job_id=self._next_job_id(rt, session_id),
                            session_id=session_id,
                            operation=norm_request.operation,
                            operation_id=operation_id,
                            attempt_id=attempt_id,
                            client_request_id=norm_request.client_request_id,
                            target_device=norm_request.target_device,
                            params=dict(norm_request.params),
                            status="failed",
                            lifecycle=LifecycleFlags(request_received=True, receipt_sent=True),
                            created_sim_time_s=now_sim,
                            completed_sim_time_s=now_sim,
                            timeout_s=norm_request.timeout_s,
                            callback_url=norm_request.callback_url,
                            error=OperationError(
                                code="DUPLICATE_REQUEST",
                                message="Idempotency key reused with conflicting payload",
                                retryable=False,
                                details={"idempotency_key": idem_key, "original_operation_id": cached.operation_id},
                            ),
                        )
                        self._persist_job_and_operation(rt, conflict_job, request=norm_request, ok=False, sim_time_s=now_sim)
                        return conflict_job
                    if idempotency_policy.replay_cached_receipt and cached.job_id:
                        existing = rt.jobs.get(cached.job_id) or self._store.get_job(session_id, cached.job_id)
                        if existing is not None:
                            return existing

            # Prevent duplicate execution of the exact same already-effective operation_id (e.g. post-restart).
            if self._has_effective_locked(rt, session_id, operation_id=operation_id):
                existing = None
                for j in rt.jobs.values():
                    if j.operation_id == operation_id:
                        existing = j
                        break
                if existing is None and self._store is not None:
                    existing = self._store.get_job_by_operation_id(session_id, operation_id)
                if existing is not None:
                    self._record_event(
                        rt,
                        session_id=session_id,
                        sim_time_s=now_sim,
                        event_type="duplicate_execution_prevented",
                        job=existing,
                        request=norm_request,
                        accepted=True,
                        effective=True,
                        delivered=existing.lifecycle.receipt_sent,
                        client_confirmed=existing.lifecycle.client_confirmed,
                    )
                    return existing

            # Optional pre-execution fault injection check.
            fi = self._session_fault_injector(rt)
            pre_fault = fi.match_pre_execution(norm_request, sim_time_s=now_sim) if fi is not None else None
            if pre_fault is not None:
                job_id = self._next_job_id(rt, session_id)
                is_req_lost = pre_fault.fault_type == "request_lost"
                code_map = {
                    "request_lost": "REQUEST_LOST",
                    "device_busy": "DEVICE_BUSY",
                    "position_occupied": "POSITION_OCCUPIED",
                    "device_offline": "DEVICE_OFFLINE",
                }
                err_code = code_map.get(pre_fault.fault_type, "COMMAND_REJECTED")
                flags = LifecycleFlags(
                    request_received=(not is_req_lost),
                    action_started=False,
                    action_effective=False,
                    action_completed=False,
                    receipt_sent=(not is_req_lost),
                    client_confirmed=False,
                )
                faulted_job = JobRecord(
                    job_id=job_id,
                    session_id=session_id,
                    operation=norm_request.operation,
                    operation_id=operation_id,
                    attempt_id=attempt_id,
                    client_request_id=norm_request.client_request_id,
                    target_device=norm_request.target_device,
                    params=dict(norm_request.params),
                    status="failed",
                    lifecycle=flags,
                    created_sim_time_s=now_sim,
                    completed_sim_time_s=now_sim,
                    timeout_s=norm_request.timeout_s,
                    callback_url=norm_request.callback_url,
                    error=OperationError(
                        code=err_code,
                        message=f"Pre-execution fault {pre_fault.fault_type} triggered",
                        retryable=(pre_fault.fault_type in ("device_busy", "request_lost")),
                        details={"fault_id": pre_fault.fault_id, "fault_type": pre_fault.fault_type},
                    ),
                )
                self._persist_job_and_operation(
                    rt,
                    faulted_job,
                    request=norm_request,
                    ok=False,
                    sim_time_s=now_sim,
                    transport_delivered=(not is_req_lost),
                )
                seq = self._record_event(
                    rt,
                    session_id=session_id,
                    sim_time_s=now_sim,
                    event_type="fault_injected",
                    job=faulted_job,
                    request=norm_request,
                    accepted=(not is_req_lost),
                    effective=False,
                    delivered=(not is_req_lost),
                    fault_id=pre_fault.fault_id,
                    fault_type=pre_fault.fault_type,
                    error_code=err_code,
                )
                fi.mark_triggered(pre_fault.fault_id, event_seq=seq, sim_time_s=now_sim)
                return faulted_job

            job_id = self._next_job_id(rt, session_id)
            deadline_sim = now_sim + dur
            effective_sim = now_sim + eff_after

            # Stage 1 (request_received) -> Stage 2 (action_started).
            job = JobRecord(
                job_id=job_id,
                session_id=session_id,
                operation=norm_request.operation,
                operation_id=operation_id,
                attempt_id=attempt_id,
                client_request_id=norm_request.client_request_id,
                target_device=norm_request.target_device,
                params=dict(norm_request.params),
                status="running",
                lifecycle=LifecycleFlags(
                    request_received=True,
                    action_started=True,
                    action_effective=False,
                    action_completed=False,
                    receipt_sent=False,
                    client_confirmed=False,
                ),
                created_sim_time_s=now_sim,
                started_sim_time_s=now_sim,
                deadline_sim_time_s=deadline_sim,
                completed_sim_time_s=None,
                timeout_s=norm_request.timeout_s,
                callback_url=norm_request.callback_url,
            )

            rt.requests[job_id] = norm_request
            rt.effective_at_sim_s[job_id] = effective_sim
            rt.was_timed_out[job_id] = False
            if callback is not None:
                rt.callbacks[job_id] = callback

            self._persist_job_and_operation(rt, job, request=norm_request, ok=None, sim_time_s=now_sim, transport_delivered=False)
            self._record_event(
                rt,
                session_id=session_id,
                sim_time_s=now_sim,
                event_type="job_submitted",
                job=job,
                request=norm_request,
                accepted=True,
                effective=False,
                delivered=False,
                payload={"duration_s": dur, "effective_after_s": eff_after, "deadline_sim_time_s": deadline_sim},
            )

            # If effective_after_s == 0.0 (or duration_s == 0.0), execute immediately.
            if eff_after <= _EPSILON_S:
                job = self._execute_physical_action_locked(
                    rt,
                    session,
                    job,
                    norm_request,
                    mark_completed=(dur <= _EPSILON_S),
                    sim_time_s=now_sim,
                )

            if self._store is not None and idempotency_policy is not None and idempotency_policy.mode != "none" and idem_key:
                self._store.put_idempotency_record(
                    session_id,
                    idem_key,
                    policy=idempotency_policy,
                    operation=norm_request.operation,
                    operation_id=operation_id,
                    job_id=job.job_id,
                    request_digest=req_digest,
                    response_payload=job.to_dict(),
                    sim_time_s=now_sim,
                )

            return job

    def query_job(self, session_id: str, job_id: str) -> JobRecord | None:
        rt = self._get_runtime(session_id)
        with rt.lock:
            job = rt.jobs.get(job_id)
            if job is not None:
                return job
            if self._store is not None:
                stored = self._store.get_job(session_id, job_id)
                if stored is not None:
                    rt.jobs[job_id] = stored
                    if stored.lifecycle.action_effective:
                        rt.effective_operation_ids.add(stored.operation_id)
                        rt.effective_job_ids.add(stored.job_id)
                    return stored
            return None

    def list_jobs(self, session_id: str) -> tuple[JobRecord, ...]:
        rt = self._get_runtime(session_id)
        with rt.lock:
            if self._store is not None:
                stored_jobs = self._store.list_jobs(session_id)
                for job in stored_jobs:
                    rt.jobs.setdefault(job.job_id, job)
                    if job.lifecycle.action_effective:
                        rt.effective_operation_ids.add(job.operation_id)
                        rt.effective_job_ids.add(job.job_id)
            jobs = sorted(rt.jobs.values(), key=lambda j: (j.created_sim_time_s, j.job_id))
            return tuple(jobs)

    def cancel_job(self, session: ValidateSessionProtocol, job_id: str) -> JobRecord:
        session_id = session.session_id
        rt = self._get_runtime(session_id)
        with rt.lock:
            job = self.query_job(session_id, job_id)
            if job is None:
                raise KeyError(f"Job {job_id!r} not found in session {session_id!r}")

            now_sim = float(session.sim_time_s)
            self._session_time_manager(rt).sync_sim_time(now_sim)
            req = rt.requests.get(job_id)

            # CRITICAL: Once action_effective is True, NEVER silently roll back or re-execute.
            if job.lifecycle.action_effective or self._has_effective_locked(
                rt,
                session_id,
                operation_id=job.operation_id,
                job_id=job.job_id,
            ):
                reject_err = OperationError(
                    code="COMMAND_REJECTED",
                    message=(
                        "Cannot cancel job after physical action has already taken effect; "
                        "no silent rollback or re-execution performed"
                    ),
                    retryable=False,
                    details={
                        "action_effective": True,
                        "rollback_performed": False,
                        "current_status": job.status,
                    },
                )
                updated_job = replace(
                    job,
                    lifecycle=replace(job.lifecycle, action_effective=True),
                    error=reject_err if job.status != "completed" else job.error,
                )
                self._persist_job_and_operation(
                    rt,
                    updated_job,
                    request=req,
                    ok=(True if updated_job.status == "completed" else None),
                    sim_time_s=now_sim,
                )
                self._record_event(
                    rt,
                    session_id=session_id,
                    sim_time_s=now_sim,
                    event_type="job_cancel_rejected",
                    job=updated_job,
                    request=req,
                    accepted=True,
                    effective=True,
                    delivered=updated_job.lifecycle.receipt_sent,
                    client_confirmed=updated_job.lifecycle.client_confirmed,
                    error_code="COMMAND_REJECTED",
                    payload={"rollback_performed": False},
                )
                return updated_job

            if job.status in ("cancelled", "failed", "uncertain"):
                return job

            cancelled_job = replace(
                job,
                status="cancelled",
                completed_sim_time_s=now_sim,
                error=OperationError(
                    code="COMMAND_REJECTED",
                    message="Job cancelled before physical action took effect",
                    retryable=False,
                    details={"cancelled": True, "action_effective": False},
                ),
            )
            self._persist_job_and_operation(
                rt,
                cancelled_job,
                request=req,
                ok=False,
                sim_time_s=now_sim,
                transport_delivered=False,
            )
            cancelled_job, _ = self._dispatch_notification_locked(
                rt,
                cancelled_job,
                notification_kind="job_cancelled",
                sim_time_s=now_sim,
            )
            return cancelled_job

    def _next_milestone_sim_time_locked(
        self,
        rt: _SessionRuntime,
        *,
        current_sim_time_s: float,
        target_sim_time_s: float,
    ) -> float | None:
        milestones: list[float] = []
        for job_id, job in rt.jobs.items():
            if job.status in _TERMINAL_STATUSES:
                continue
            if (
                job.status in ("running", "effective")
                and not rt.was_timed_out.get(job_id, False)
                and job.timeout_s is not None
                and job.started_sim_time_s is not None
            ):
                t_out = job.started_sim_time_s + job.timeout_s
                if current_sim_time_s - _EPSILON_S <= t_out <= target_sim_time_s + _EPSILON_S:
                    milestones.append(t_out)
            eff_t = rt.effective_at_sim_s.get(job_id, job.deadline_sim_time_s)
            if not job.lifecycle.action_effective and eff_t is not None:
                if current_sim_time_s - _EPSILON_S <= eff_t <= target_sim_time_s + _EPSILON_S:
                    milestones.append(eff_t)
            if job.deadline_sim_time_s is not None:
                if current_sim_time_s - _EPSILON_S <= job.deadline_sim_time_s <= target_sim_time_s + _EPSILON_S:
                    milestones.append(job.deadline_sim_time_s)
        if not milestones:
            return None
        return min(milestones)

    def _settle_due_at_current_time_locked(
        self,
        rt: _SessionRuntime,
        session: ValidateSessionProtocol,
        *,
        now_sim: float,
        settled_ids: list[str],
    ) -> None:
        tm = self._session_time_manager(rt)
        ordered_job_ids = [
            j.job_id for j in sorted(rt.jobs.values(), key=lambda x: (x.created_sim_time_s, x.job_id))
        ]
        for job_id in ordered_job_ids:
            job = rt.jobs[job_id]
            if job.status in _TERMINAL_STATUSES:
                continue

            req = rt.requests.get(job_id) or OperationRequest(
                operation=job.operation,
                target_device=job.target_device,
                params=dict(job.params),
                client_request_id=job.client_request_id,
                operation_id=job.operation_id,
                attempt_id=job.attempt_id,
                session_id=job.session_id,
            )

            eff_t = rt.effective_at_sim_s.get(job_id, job.deadline_sim_time_s)
            deadline_t = job.deadline_sim_time_s

            # 1. Check completion / effect milestones first so exact tie at deadline completes cleanly.
            if deadline_t is not None and now_sim >= deadline_t - _EPSILON_S:
                updated = self._execute_physical_action_locked(
                    rt,
                    session,
                    job,
                    req,
                    mark_completed=True,
                    sim_time_s=now_sim,
                )
                if updated.job_id not in settled_ids:
                    settled_ids.append(updated.job_id)
                continue

            if (
                not job.lifecycle.action_effective
                and eff_t is not None
                and now_sim >= eff_t - _EPSILON_S
            ):
                updated = self._execute_physical_action_locked(
                    rt,
                    session,
                    job,
                    req,
                    mark_completed=False,
                    sim_time_s=now_sim,
                )
                if updated.job_id not in settled_ids:
                    settled_ids.append(updated.job_id)
                job = updated
                if job.status in _TERMINAL_STATUSES:
                    continue

            # 2. Check client timeout when job is still in flight and not yet completed.
            if (
                job.status in ("running", "effective")
                and not rt.was_timed_out.get(job_id, False)
                and job.timeout_s is not None
                and job.started_sim_time_s is not None
                and tm.is_client_timed_out(
                    started_sim_time_s=job.started_sim_time_s,
                    timeout_s=job.timeout_s,
                    current_sim_time_s=now_sim,
                )
            ):
                rt.was_timed_out[job_id] = True
                timed_out_job = replace(
                    job,
                    status="timed_out",
                    error=OperationError(
                        code="TIMEOUT",
                        message=f"Client timeout of {job.timeout_s:.3f}s exceeded while job is still executing",
                        retryable=False,
                        details={
                            "timeout_s": job.timeout_s,
                            "sim_time_s": now_sim,
                            "deadline_sim_time_s": job.deadline_sim_time_s,
                        },
                    ),
                )
                self._persist_job_and_operation(
                    rt,
                    timed_out_job,
                    request=req,
                    ok=False,
                    sim_time_s=now_sim,
                    transport_delivered=False,
                )
                timed_out_job, _ = self._dispatch_notification_locked(
                    rt,
                    timed_out_job,
                    notification_kind="job_timed_out",
                    sim_time_s=now_sim,
                    update_receipt_flag=False,
                )
                if timed_out_job.job_id not in settled_ids:
                    settled_ids.append(timed_out_job.job_id)

    def advance_and_settle(self, session: ValidateSessionProtocol, duration_s: float) -> tuple[JobRecord, ...]:
        dur = float(duration_s)
        if not math.isfinite(dur) or dur < 0.0:
            raise ValueError(f"duration_s must be finite and >= 0, got {duration_s!r}")

        session_id = session.session_id
        rt = self._get_runtime(session_id)
        with rt.lock:
            tm = self._session_time_manager(rt)
            start_sim = float(session.sim_time_s)
            tm.sync_sim_time(start_sim)
            target_sim = start_sim + dur
            settled_ids: list[str] = []

            # Step chronologically through intermediate milestones so events order deterministically.
            cur_sim = start_sim
            while True:
                next_t = self._next_milestone_sim_time_locked(
                    rt,
                    current_sim_time_s=cur_sim,
                    target_sim_time_s=target_sim,
                )
                if next_t is None:
                    break
                step = max(0.0, next_t - cur_sim)
                if step > _EPSILON_S:
                    cur_sim = float(session.advance_time(step))
                    tm.advance(step)
                    tm.sync_sim_time(cur_sim)
                before_count = len(settled_ids)
                prev_snapshot = {jid: (j.status, j.lifecycle) for jid, j in rt.jobs.items()}
                self._settle_due_at_current_time_locked(rt, session, now_sim=cur_sim, settled_ids=settled_ids)
                after_snapshot = {jid: (j.status, j.lifecycle) for jid, j in rt.jobs.items()}
                if step <= _EPSILON_S and len(settled_ids) == before_count and prev_snapshot == after_snapshot:
                    break

            remaining = max(0.0, target_sim - cur_sim)
            if remaining > _EPSILON_S:
                cur_sim = float(session.advance_time(remaining))
                tm.advance(remaining)
                tm.sync_sim_time(cur_sim)
            self._settle_due_at_current_time_locked(rt, session, now_sim=cur_sim, settled_ids=settled_ids)

            if self._store is not None:
                self._store.update_session_sim_time(session_id, cur_sim)

            return tuple(rt.jobs[jid] for jid in settled_ids if jid in rt.jobs)

    def wait_job(
        self,
        session: ValidateSessionProtocol,
        job_id: str,
        *,
        timeout_s: float | None = None,
    ) -> JobRecord:
        session_id = session.session_id
        rt = self._get_runtime(session_id)
        with rt.lock:
            job = self.query_job(session_id, job_id)
            if job is None:
                raise KeyError(f"Job {job_id!r} not found in session {session_id!r}")
            if job.status in _TERMINAL_STATUSES:
                return job

            now_sim = float(session.sim_time_s)
            effective_timeout = timeout_s if timeout_s is not None else job.timeout_s
            if effective_timeout is not None:
                if not math.isfinite(float(effective_timeout)) or float(effective_timeout) < 0.0:
                    raise ValueError(f"timeout_s must be finite and >= 0, got {effective_timeout!r}")
                base_start = job.started_sim_time_s if job.started_sim_time_s is not None else now_sim
                timeout_at = base_start + float(effective_timeout)
            else:
                timeout_at = None

            deadline = job.deadline_sim_time_s
            if timeout_at is not None and (deadline is None or timeout_at < deadline - _EPSILON_S):
                # Apply caller override timeout temporarily if not already set on job.
                if job.timeout_s is None or timeout_s is not None:
                    job = replace(job, timeout_s=float(effective_timeout))
                    rt.jobs[job_id] = job
                delta = max(0.0, timeout_at - now_sim)
                self.advance_and_settle(session, delta)
                updated = rt.jobs[job_id]
                if updated.status in ("running", "effective"):
                    rt.was_timed_out[job_id] = True
                    req = rt.requests.get(job_id)
                    updated = replace(
                        updated,
                        status="timed_out",
                        error=OperationError(
                            code="TIMEOUT",
                            message=f"Client wait timed out after {effective_timeout}s",
                            retryable=False,
                            details={"timeout_s": effective_timeout, "sim_time_s": session.sim_time_s},
                        ),
                    )
                    self._persist_job_and_operation(rt, updated, request=req, ok=False, sim_time_s=session.sim_time_s)
                return rt.jobs[job_id]

            if deadline is not None:
                delta = max(0.0, deadline - now_sim)
                self.advance_and_settle(session, delta)
            return rt.jobs[job_id]

    def confirm_receipt(self, session_id: str, operation_id: str) -> dict[str, Any]:
        rt = self._get_runtime(session_id)
        with rt.lock:
            job: JobRecord | None = None
            for candidate in rt.jobs.values():
                if candidate.operation_id == operation_id:
                    job = candidate
                    break
            if job is None and self._store is not None:
                job = self._store.get_job_by_operation_id(session_id, operation_id)

            op_rec = self._store.get_operation(session_id, operation_id) if self._store is not None else None
            if job is None and op_rec is None:
                return {
                    "ok": False,
                    "confirmed": False,
                    "session_id": session_id,
                    "operation_id": operation_id,
                    "error": OperationError(
                        code="JOB_NOT_FOUND",
                        message=f"Operation {operation_id!r} not found in session {session_id!r}",
                    ).to_dict(),
                }

            tm = self._session_time_manager(rt)
            sim_time_s = tm.sim_time_s
            updated_lifecycle: LifecycleFlags
            job_id: str | None = None

            if job is not None:
                updated_lifecycle = replace(job.lifecycle, client_confirmed=True)
                updated_job = replace(job, lifecycle=updated_lifecycle)
                req = rt.requests.get(job.job_id)
                self._persist_job_and_operation(
                    rt,
                    updated_job,
                    request=req,
                    ok=(True if updated_job.status == "completed" else None),
                    sim_time_s=sim_time_s,
                    transport_delivered=updated_lifecycle.receipt_sent,
                )
                job = updated_job
                job_id = updated_job.job_id
            else:
                assert op_rec is not None and self._store is not None
                updated_op = self._store.update_operation_lifecycle(
                    session_id,
                    operation_id,
                    client_confirmed=True,
                )
                assert updated_op is not None
                updated_lifecycle = updated_op.lifecycle
                job_id = updated_op.job_id

            self._record_event(
                rt,
                session_id=session_id,
                sim_time_s=sim_time_s,
                event_type="receipt_confirmed",
                job=job,
                accepted=updated_lifecycle.request_received,
                effective=updated_lifecycle.action_effective,
                delivered=updated_lifecycle.receipt_sent,
                client_confirmed=True,
                payload={"operation_id": operation_id, "job_id": job_id},
            )
            return {
                "ok": True,
                "confirmed": True,
                "session_id": session_id,
                "operation_id": operation_id,
                "job_id": job_id,
                "lifecycle": updated_lifecycle.to_dict(),
                "lifecycle_stage": updated_lifecycle.highest_stage(),
            }

    # ------------------------------------------------------------------
    # Late Receipt & Duplicate Notification Dispatch
    # ------------------------------------------------------------------

    def dispatch_late_receipt(
        self,
        session_id: str,
        job_id: str,
        *,
        extra_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Explicitly emit a late_receipt notification for a job."""
        rt = self._get_runtime(session_id)
        with rt.lock:
            job = self.query_job(session_id, job_id)
            if job is None:
                raise KeyError(f"Job {job_id!r} not found in session {session_id!r}")
            sim_time_s = self._session_time_manager(rt).sim_time_s
            _, envelope = self._dispatch_notification_locked(
                rt,
                job,
                notification_kind="late_receipt",
                sim_time_s=sim_time_s,
                is_late=True,
                is_duplicate=False,
                extra_payload=extra_payload,
            )
            return envelope

    def dispatch_duplicate_notification(
        self,
        session_id: str,
        job_id: str,
        *,
        extra_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Explicitly emit a duplicate_notification for a job (e.g. at-least-once webhook replay)."""
        rt = self._get_runtime(session_id)
        with rt.lock:
            job = self.query_job(session_id, job_id)
            if job is None:
                raise KeyError(f"Job {job_id!r} not found in session {session_id!r}")
            sim_time_s = self._session_time_manager(rt).sim_time_s
            _, envelope = self._dispatch_notification_locked(
                rt,
                job,
                notification_kind="duplicate_notification",
                sim_time_s=sim_time_s,
                is_late=False,
                is_duplicate=True,
                extra_payload=extra_payload,
            )
            return envelope

    # ------------------------------------------------------------------
    # Client Disconnect / Reconnect & Pending Notification Retrieval
    # ------------------------------------------------------------------

    def mark_disconnected(self, session_id: str) -> dict[str, Any]:
        """Mark client transport as disconnected; notifications queue durably until reconnect."""
        rt = self._get_runtime(session_id)
        with rt.lock:
            rt.disconnected = True
            if self._store is not None:
                self._store.set_session_disconnected(session_id, True)
            sim_time_s = self._session_time_manager(rt).sim_time_s
            self._record_event(
                rt,
                session_id=session_id,
                sim_time_s=sim_time_s,
                event_type="client_disconnected",
                payload={"disconnected": True},
            )
            return {"session_id": session_id, "disconnected": True}

    def mark_reconnected(self, session_id: str, *, flush_pending: bool = True) -> dict[str, Any]:
        """Mark client reconnected and optionally redeliver/return queued undelivered notifications."""
        rt = self._get_runtime(session_id)
        with rt.lock:
            rt.disconnected = False
            if self._store is not None:
                self._store.set_session_disconnected(session_id, False)
            sim_time_s = self._session_time_manager(rt).sim_time_s

            undelivered: list[dict[str, Any]] = []
            delivered_count = 0

            if flush_pending:
                undelivered, delivered_count = self._flush_pending_locked(rt, session_id, sim_time_s=sim_time_s)
            else:
                undelivered = list(self._collect_pending_locked(rt, session_id))

            self._record_event(
                rt,
                session_id=session_id,
                sim_time_s=sim_time_s,
                event_type="client_reconnected",
                payload={
                    "disconnected": False,
                    "undelivered_count": len(undelivered),
                    "delivered_count": delivered_count,
                },
            )
            return {
                "session_id": session_id,
                "disconnected": False,
                "reconnected": True,
                "undelivered_notifications": undelivered,
                "delivered_count": delivered_count,
            }

    def fetch_undelivered_notifications(
        self,
        session_id: str,
        *,
        mark_delivered: bool = True,
    ) -> tuple[dict[str, Any], ...]:
        """Retrieve pending notifications queued during disconnect or failed delivery."""
        rt = self._get_runtime(session_id)
        with rt.lock:
            if not mark_delivered:
                return tuple(self._collect_pending_locked(rt, session_id))
            sim_time_s = self._session_time_manager(rt).sim_time_s
            items, _ = self._flush_pending_locked(rt, session_id, sim_time_s=sim_time_s)
            return tuple(items)

    def _collect_pending_locked(self, rt: _SessionRuntime, session_id: str) -> list[dict[str, Any]]:
        if self._store is not None:
            stored = self._store.list_callbacks(session_id, pending_only=True)
            items: list[dict[str, Any]] = []
            for cb in stored:
                item = dict(cb.payload)
                item["callback_id"] = cb.callback_id
                item["delivered"] = cb.delivered
                item["pending_for_reconnect"] = cb.pending_for_reconnect
                items.append(item)
            return items
        return [dict(item) for item in rt.pending_notifications]

    def _flush_pending_locked(
        self,
        rt: _SessionRuntime,
        session_id: str,
        *,
        sim_time_s: float,
    ) -> tuple[list[dict[str, Any]], int]:
        pending = self._collect_pending_locked(rt, session_id)
        still_pending: list[dict[str, Any]] = []
        delivered_items: list[dict[str, Any]] = []
        delivered_count = 0

        for item in pending:
            job_id = item.get("job_id")
            cb_id = item.get("callback_id")
            job = self.query_job(session_id, job_id) if isinstance(job_id, str) else None
            py_callback = rt.callbacks.get(job_id) if isinstance(job_id, str) else None
            target_url = job.callback_url if job is not None else None

            errors: list[str] = []
            if py_callback is not None:
                try:
                    py_callback(dict(item))
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"python_callback:{type(exc).__name__}:{exc}")
            if target_url:
                ok_http, http_err = self._webhook_sender(target_url, dict(item), self._webhook_timeout_s)
                if not ok_http:
                    errors.append(f"webhook:{http_err or 'delivery_failed'}")

            if errors:
                item["delivered"] = False
                item["pending_for_reconnect"] = True
                item["error_message"] = "; ".join(errors)
                still_pending.append(item)
                continue

            item["delivered"] = True
            item["pending_for_reconnect"] = False
            item["error_message"] = None
            delivered_count += 1
            delivered_items.append(item)
            rt.delivered_notifications.append(item)

            if self._store is not None and isinstance(cb_id, int):
                self._store.mark_callback_delivered(cb_id, delivered=True, pending_for_reconnect=False)

            if job is not None:
                should_set_receipt = item.get("notification_kind") != "job_timed_out"
                new_flags = replace(job.lifecycle, receipt_sent=(job.lifecycle.receipt_sent or should_set_receipt))
                updated_job = replace(
                    job,
                    lifecycle=new_flags,
                    callback_attempts=job.callback_attempts + 1,
                    callback_delivered=True,
                )
                self._persist_job_and_operation(
                    rt,
                    updated_job,
                    request=rt.requests.get(job.job_id),
                    ok=(True if updated_job.status == "completed" else None),
                    sim_time_s=sim_time_s,
                    transport_delivered=True,
                )

        rt.pending_notifications = still_pending
        return delivered_items, delivered_count

    # ------------------------------------------------------------------
    # Restart Recovery Integration
    # ------------------------------------------------------------------

    def load_recovered_jobs(
        self,
        session_id: str,
        jobs: Sequence[JobRecord],
        *,
        effective_operation_ids: set[str] | None = None,
        disconnected: bool = False,
    ) -> None:
        """Populate in-memory runtime from SQLite-recovered jobs after restart."""
        rt = self._get_runtime(session_id)
        with rt.lock:
            rt.jobs.clear()
            rt.requests.clear()
            rt.effective_at_sim_s.clear()
            rt.was_timed_out.clear()
            rt.disconnected = disconnected
            if effective_operation_ids:
                rt.effective_operation_ids.update(effective_operation_ids)
            for job in jobs:
                rt.jobs[job.job_id] = job
                rt.requests[job.job_id] = OperationRequest(
                    operation=job.operation,
                    target_device=job.target_device,
                    params=dict(job.params),
                    client_request_id=job.client_request_id,
                    operation_id=job.operation_id,
                    attempt_id=job.attempt_id,
                    session_id=job.session_id,
                    timeout_s=job.timeout_s,
                    callback_url=job.callback_url,
                )
                if job.deadline_sim_time_s is not None:
                    rt.effective_at_sim_s[job.job_id] = job.deadline_sim_time_s
                if job.lifecycle.action_effective:
                    rt.effective_operation_ids.add(job.operation_id)
                    rt.effective_job_ids.add(job.job_id)

    def recover_from_store(
        self,
        session: ValidateSessionProtocol,
        *,
        scenario: ScenarioSpec,
    ) -> dict[str, Any]:
        """Recover session operations, jobs, and fault state from SQLite into ``session``."""
        if self._store is None:
            raise RuntimeError("Cannot recover_from_store without a configured SQLiteValidateStore")
        rt = self._get_runtime(session.session_id)
        with rt.lock:
            recovery_mgr = ServiceRecoveryManager(self._store)
            result = recovery_mgr.recover_into_session(
                session,
                scenario=scenario,
                fault_injector=self._session_fault_injector(rt),
                event_recorder=self._session_event_recorder(rt),
                job_manager=self,
            )
            self._session_time_manager(rt).sync_sim_time(session.sim_time_s, allow_rewind=True)
            return result.to_dict()


__all__ = [
    "AsyncJobManager",
    "WebhookSender",
    "default_http_webhook_sender",
]
