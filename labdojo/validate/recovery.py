"""Real service restart recovery manager for LabDojo Validate.

Reconstructs a brand-new ``ValidateSessionProtocol`` instance strictly from
durable SQLite state on disk (never confusing in-process client reconnect with
a real service restart):

1. Replays ONLY operations with ``action_effective == True`` in original ``seq`` order.
2. Restores all ``JobRecord`` entries with ``recovered_from_restart = True`` while
   preserving their exact original 6-stage ``LifecycleFlags``.
3. Marks any job that crashed mid-flight (``action_started == True`` and
   ``action_effective == False``) as ``uncertain`` requiring reconciliation.
4. Restores fault injector state and records a ``"session_restarted"`` event.
5. Provides ``has_effective_operation(...)`` to prevent post-restart duplicate
   execution of already-effective physical actions.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
import inspect
from typing import Any

from .contract import (
    JobRecord,
    OperationError,
    OperationRequest,
    ScenarioSpec,
    WorkcellSpec,
)
from .persistence import PersistedOperationRecord, PersistedSessionRecord, SQLiteValidateStore
from .protocols import EventRecorderProtocol, FaultInjectorProtocol, ValidateSessionProtocol


_EPSILON_S = 1e-12


@dataclass(frozen=True)
class SessionRecoveryResult:
    """Structured result returned after real restart recovery from SQLite."""

    session: ValidateSessionProtocol
    session_id: str
    restart_count: int
    sim_time_s: float
    replayed_operation_ids: tuple[str, ...]
    skipped_operation_ids: tuple[str, ...]
    recovered_jobs: tuple[JobRecord, ...]
    uncertain_job_ids: tuple[str, ...]
    fault_state_restored: bool
    pending_notifications_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "restart_count": self.restart_count,
            "sim_time_s": self.sim_time_s,
            "replayed_operation_ids": list(self.replayed_operation_ids),
            "skipped_operation_ids": list(self.skipped_operation_ids),
            "recovered_job_ids": [job.job_id for job in self.recovered_jobs],
            "recovered_jobs": [job.to_dict() for job in self.recovered_jobs],
            "uncertain_job_ids": list(self.uncertain_job_ids),
            "fault_state_restored": self.fault_state_restored,
            "pending_notifications_count": self.pending_notifications_count,
        }


def _extract_uncertain_carrier_slots(params: Mapping[str, Any]) -> tuple[str | None, tuple[str, ...]]:
    carrier_id = params.get("carrier_id")
    if not isinstance(carrier_id, str) or not carrier_id:
        return None, ()
    slots: list[str] = []
    for key in ("from_slot", "source_slot", "to_slot", "target_slot", "slot_id", "destination_slot"):
        val = params.get(key)
        if isinstance(val, str) and val and val not in slots:
            slots.append(val)
    return carrier_id, tuple(slots)


def _invoke_session_factory(
    session_factory: Callable[..., ValidateSessionProtocol],
    persisted: PersistedSessionRecord,
) -> ValidateSessionProtocol:
    """Invoke caller-supplied session_factory flexibly with persisted metadata."""
    sig = inspect.signature(session_factory)
    params = list(sig.parameters.values())
    if not params:
        return session_factory()

    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    scenario_obj = ScenarioSpec.from_dict(persisted.scenario) if persisted.scenario and "case_id" in persisted.scenario else None
    workcell_obj = WorkcellSpec.from_dict(persisted.workcell) if persisted.workcell and "workcell_id" in persisted.workcell else None

    available_kwargs: dict[str, Any] = {
        "session_id": persisted.session_id,
        "persisted": persisted,
        "persisted_session": persisted,
        "scenario": scenario_obj if scenario_obj is not None else persisted.scenario,
        "workcell": workcell_obj if workcell_obj is not None else persisted.workcell,
        "seed": persisted.seed,
        "metadata": persisted.metadata,
    }

    if len(params) == 1 and params[0].kind in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ):
        name = params[0].name
        if name in available_kwargs:
            return session_factory(available_kwargs[name])
        return session_factory(persisted)

    call_kwargs: dict[str, Any] = {}
    for p in params:
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
            if p.name in available_kwargs:
                call_kwargs[p.name] = available_kwargs[p.name]
    if has_var_kw:
        for key, value in available_kwargs.items():
            call_kwargs.setdefault(key, value)
    return session_factory(**call_kwargs)


def _operation_to_replay_request(op: PersistedOperationRecord) -> OperationRequest:
    return OperationRequest(
        operation=op.operation,
        target_device=op.target_device,
        params=dict(op.params),
        client_request_id=op.client_request_id,
        operation_id=op.operation_id,
        attempt_id=op.attempt_id,
        caller="service_recovery_replay",
        async_mode=False,
        session_id=op.session_id,
        transport=op.transport,
    )


class ServiceRecoveryManager:
    """Rebuilds session, job, and fault state from SQLite after a real service restart."""

    def __init__(self, store: SQLiteValidateStore) -> None:
        self._store = store

    @property
    def store(self) -> SQLiteValidateStore:
        return self._store

    def has_effective_operation(
        self,
        session_id: str,
        *,
        operation_id: str | None = None,
        job_id: str | None = None,
    ) -> bool:
        """Return True if the operation or job already became effective before or after restart."""
        return self._store.has_effective_operation(
            session_id,
            operation_id=operation_id,
            job_id=job_id,
        )

    def recover_session(
        self,
        session_id: str,
        *,
        session_factory: Callable[..., ValidateSessionProtocol],
        fault_injector: FaultInjectorProtocol | None = None,
        event_recorder: EventRecorderProtocol | None = None,
        job_manager: Any | None = None,
    ) -> SessionRecoveryResult:
        """Rebuild a brand-new session from SQLite and replay only effective operations."""
        persisted = self._store.get_session(session_id)
        if persisted is None:
            raise KeyError(f"Persisted session {session_id!r} not found in SQLiteValidateStore")

        new_session = _invoke_session_factory(session_factory, persisted)
        if not isinstance(new_session, ValidateSessionProtocol):
            raise TypeError(
                f"session_factory must return ValidateSessionProtocol, got {type(new_session).__name__}"
            )

        return self.recover_into_session(
            new_session,
            persisted=persisted,
            fault_injector=fault_injector,
            event_recorder=event_recorder,
            job_manager=job_manager,
        )

    def recover_into_session(
        self,
        session: ValidateSessionProtocol,
        *,
        persisted: PersistedSessionRecord | None = None,
        scenario: ScenarioSpec | None = None,
        fault_injector: FaultInjectorProtocol | None = None,
        event_recorder: EventRecorderProtocol | None = None,
        job_manager: Any | None = None,
    ) -> SessionRecoveryResult:
        """Replay effective operations and recover job/fault state into a fresh session instance."""
        session_id = session.session_id
        record = persisted if persisted is not None else self._store.get_session(session_id)
        if record is None:
            record = self._store.upsert_session(
                session_id,
                scenario=scenario,
                parameter_snapshot=session.parameter_snapshot,
                parameter_snapshot_digest=session.parameter_snapshot_digest,
                sim_time_s=session.sim_time_s,
            )

        all_ops = self._store.list_operations(session_id, effective_only=False)
        effective_ops = self._store.list_operations(session_id, effective_only=True)
        replayed_ids: list[str] = []
        skipped_ids: list[str] = [op.operation_id for op in all_ops if not op.lifecycle.action_effective]

        for op in effective_ops:
            if op.sim_time_s > session.sim_time_s + _EPSILON_S:
                session.advance_time(op.sim_time_s - session.sim_time_s)
            replay_req = _operation_to_replay_request(op)
            session.execute_operation(replay_req, use_native_cli_request_id=False)
            replayed_ids.append(op.operation_id)

        if record.sim_time_s > session.sim_time_s + _EPSILON_S:
            session.advance_time(record.sim_time_s - session.sim_time_s)

        stored_jobs = self._store.list_jobs(session_id)
        recovered_jobs: list[JobRecord] = []
        uncertain_job_ids: list[str] = []

        for job in stored_jobs:
            is_midflight_crash = (
                job.lifecycle.action_started
                and not job.lifecycle.action_effective
                and job.status not in ("cancelled", "failed")
            )
            if is_midflight_crash:
                new_status = "uncertain"
                new_error = OperationError(
                    code="UNCERTAIN_STATE",
                    message=(
                        "Service restarted while action was started but not confirmed effective; "
                        "reconciliation required before retrying"
                    ),
                    retryable=False,
                    fix="Read device/carrier state and confirm physical location before issuing a new command",
                    details={
                        "previous_status": job.status,
                        "recovered_from_restart": True,
                        "requires_reconciliation": True,
                    },
                )
                uncertain_job_ids.append(job.job_id)
                carrier_id, candidate_slots = _extract_uncertain_carrier_slots(job.params)
                if carrier_id is not None and candidate_slots:
                    session.mark_carrier_uncertain(
                        carrier_id,
                        candidate_slots,
                        reason="service_restart_midflight",
                    )
            else:
                new_status = job.status
                new_error = job.error

            # Preserve exact original 6-stage LifecycleFlags without collapsing or clearing them.
            recovered_job = replace(
                job,
                status=new_status,
                error=new_error,
                recovered_from_restart=True,
            )
            self._store.save_job(recovered_job)
            recovered_jobs.append(recovered_job)

        fault_state_restored = False
        if fault_injector is not None and record.fault_state:
            fault_injector.restore_state(record.fault_state)
            fault_state_restored = True

        restart_count = self._store.increment_restart_count(session_id)
        self._store.upsert_session(
            session_id,
            sim_time_s=session.sim_time_s,
            parameter_snapshot=session.parameter_snapshot,
            parameter_snapshot_digest=session.parameter_snapshot_digest,
            status="active",
        )

        if job_manager is not None and hasattr(job_manager, "load_recovered_jobs"):
            job_manager.load_recovered_jobs(
                session_id,
                tuple(recovered_jobs),
                effective_operation_ids=set(replayed_ids),
                disconnected=record.disconnected,
            )

        pending_callbacks = self._store.list_callbacks(session_id, pending_only=True)

        if event_recorder is not None:
            event_recorder.record(
                session_id=session_id,
                sim_time_s=session.sim_time_s,
                caller="service_recovery",
                transport="python",
                event_type="session_restarted",
                payload={
                    "restart_count": restart_count,
                    "replayed_operation_ids": list(replayed_ids),
                    "skipped_operation_ids": list(skipped_ids),
                    "recovered_job_ids": [job.job_id for job in recovered_jobs],
                    "uncertain_job_ids": list(uncertain_job_ids),
                    "fault_state_restored": fault_state_restored,
                    "pending_notifications_count": len(pending_callbacks),
                },
            )

        return SessionRecoveryResult(
            session=session,
            session_id=session_id,
            restart_count=restart_count,
            sim_time_s=session.sim_time_s,
            replayed_operation_ids=tuple(replayed_ids),
            skipped_operation_ids=tuple(skipped_ids),
            recovered_jobs=tuple(recovered_jobs),
            uncertain_job_ids=tuple(uncertain_job_ids),
            fault_state_restored=fault_state_restored,
            pending_notifications_count=len(pending_callbacks),
        )


__all__ = [
    "ServiceRecoveryManager",
    "SessionRecoveryResult",
]
