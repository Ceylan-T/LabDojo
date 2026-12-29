"""Shared Validate runtime engine and in-process Python driver.

Both ``PythonValidateDriver`` and ``ValidateHTTPServer`` delegate to the exact
same ``ValidateRuntimeEngine`` backed by one ``ValidateSession``, one
``DeterministicFaultInjector``, one ``AsyncJobManager``, one
``SQLiteValidateStore``, one ``ServiceRecoveryManager``, and one
``EventRecorder`` per session. Zero duplicate device state is ever maintained.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from math import isfinite
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any
import uuid

from ..contract import (
    FaultRule,
    FaultTriggerEvidence,
    JobRecord,
    LifecycleFlags,
    OperationError,
    OperationRequest,
    OperationResponse,
    ScenarioSpec,
    TransportKind,
    ValidationEvent,
    WorkcellSpec,
    canonical_sha256,
)
from ..events import EventRecorder, read_events_jsonl
from ..faults import DeterministicFaultInjector, fault_rule_to_error
from ..jobs import AsyncJobManager, WebhookSender, default_http_webhook_sender
from ..persistence import SQLiteValidateStore
from ..protocols import ValidateDriverProtocol
from ..recovery import ServiceRecoveryManager
from ..scenario import default_empty_workcell_spec, load_scenario_spec
from ..session import ValidateSession
from ..time_manager import TimeManager
from .base import BaseCustomerAdapter
from .customer_view import customer_notification, customer_response
from .mapping import AdapterMappingError
from .server_config import ServerConfig, resolve_adapter_for_config

_MUTATING_UNIFIED_OPS: frozenset[str] = frozenset(
    {
        "move_carrier",
        "confirm_carrier_slot",
        "open_tray",
        "close_tray",
        "open_door",
        "close_door",
        "set_door_fractions",
    }
)

_ID_SUFFIX_RE = re.compile(r"(\d+)$")


class PersistedEventRecorder(EventRecorder):
    """EventRecorder that reloads prior JSONL events on restart without resetting event_seq."""

    def __init__(
        self,
        *,
        run_id: str,
        case_id: str,
        jsonl_path: Path | str | None = None,
        wall_clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(
            run_id=run_id,
            case_id=case_id,
            jsonl_path=jsonl_path,
            wall_clock=wall_clock,
        )
        if self._jsonl_path is not None and self._jsonl_path.is_file():
            existing = read_events_jsonl(self._jsonl_path)
            if existing:
                self._events = list(existing)
                self._next_seq = existing[-1].event_seq + 1
                self._flushed_count = len(existing)
                self._last_wall_s = max(ev.wall_time_s for ev in existing)


class _TransportEventRecorderProxy:
    """Thin proxy forwarding AsyncJobManager / Recovery events with active session transport."""

    def __init__(self, recorder: EventRecorder, get_transport: Callable[[], TransportKind]) -> None:
        self._recorder = recorder
        self._get_transport = get_transport

    @property
    def run_id(self) -> str:
        return self._recorder.run_id

    @property
    def case_id(self) -> str:
        return self._recorder.case_id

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
    ) -> ValidationEvent:
        active_transport = self._get_transport() if transport == "python" else transport
        return self._recorder.record(
            session_id=session_id,
            sim_time_s=sim_time_s,
            caller=caller,
            transport=active_transport,
            event_type=event_type,
            operation=operation,
            operation_id=operation_id,
            attempt_id=attempt_id,
            client_request_id=client_request_id,
            job_id=job_id,
            device_id=device_id,
            carrier_id=carrier_id,
            accepted=accepted,
            effective=effective,
            delivered=delivered,
            client_confirmed=client_confirmed,
            fault_id=fault_id,
            fault_type=fault_type,
            error_code=error_code,
            payload=payload,
        )

    def events(self) -> tuple[ValidationEvent, ...]:
        return self._recorder.events()

    def digest(self) -> str:
        return self._recorder.digest()

    def write_jsonl(self, path: Path) -> Path:
        return self._recorder.write_jsonl(path)


def _extract_carrier_id(params: Mapping[str, Any]) -> str | None:
    raw = params.get("carrier") if params.get("carrier") is not None else params.get("carrier_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _extract_target_slot(params: Mapping[str, Any]) -> str | None:
    for key in ("to", "target_slot", "slot", "to_slot"):
        val = params.get(key)
        if isinstance(val, (list, tuple)) and len(val) == 2:
            return f"{val[0]}.{val[1]}"
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_numeric_suffix(identifier: str) -> int:
    match = _ID_SUFFIX_RE.search(identifier)
    return int(match.group(1)) if match else 0


def _idempotency_digest(request: OperationRequest) -> str:
    stable_params = {
        k: v
        for k, v in (request.params or {}).items()
        if k not in ("from_slot",)
    }
    return canonical_sha256(
        {
            "operation": request.operation,
            "target_device": request.target_device,
            "params": stable_params,
            "async_mode": bool(request.async_mode),
        }
    )


def _peek_next_matching_post_fault(
    injector: DeterministicFaultInjector,
    request: OperationRequest,
    *,
    sim_time_s: float,
) -> FaultRule | None:
    """Inspect whether the next eligible post-execution rule matches without mutating injector state."""
    for rule in injector.rules:
        explicit_phase = rule.params.get("phase") if isinstance(rule.params, Mapping) else None
        if explicit_phase == "pre":
            continue
        if explicit_phase is None and rule.fault_type in (
            "device_busy",
            "position_occupied",
            "device_offline",
            "request_lost",
        ):
            continue
        fid = rule.fault_id
        state = injector.export_state()
        matched_count = int(state["matched_counts"].get(fid, 0))
        if rule.max_triggers <= 0 or matched_count >= rule.max_triggers:
            continue
        if not injector._matches_target(rule, request):
            continue
        if rule.trigger_at_sim_time_s is not None and (float(sim_time_s) + 1e-12) < rule.trigger_at_sim_time_s:
            continue
        return rule
    return None


@dataclass
class _ManagedSession:
    """Per-session isolated runtime state owned by ValidateRuntimeEngine."""

    session_id: str
    run_id: str
    case_id: str
    workcell: WorkcellSpec
    scenario: ScenarioSpec | None
    session: ValidateSession
    fault_injector: DeterministicFaultInjector
    event_recorder: PersistedEventRecorder
    event_proxy: _TransportEventRecorderProxy
    time_manager: TimeManager
    adapter: BaseCustomerAdapter
    active_transport: TransportKind = "python"
    lock: threading.RLock = field(default_factory=threading.RLock)
    disconnected: bool = False
    closed: bool = False
    op_counter: int = 0
    attempt_counter: int = 0
    notifications: list[dict[str, Any]] = field(default_factory=list)
    # Job-level fault hooks tracked across submission -> settlement
    job_phys_requests: dict[str, OperationRequest] = field(default_factory=dict)
    job_late_receipt_flag: set[str] = field(default_factory=set)
    job_completion_faults: dict[str, FaultRule | None] = field(default_factory=dict)
    job_post_fault_handled: set[str] = field(default_factory=set)
    job_from_slot: dict[str, str] = field(default_factory=dict)
    # Unconfirmed uncertain carriers persisted in SQLite metadata for real restart recovery
    uncertain_carriers: dict[str, dict[str, Any]] = field(default_factory=dict)


class ValidateRuntimeEngine:
    """Single authoritative Validate runtime core shared by Python and HTTP transports."""

    def __init__(
        self,
        config: ServerConfig | None = None,
        *,
        adapter: BaseCustomerAdapter | None = None,
        webhook_sender: WebhookSender | None = None,
        cleanup_temp_state: bool = True,
    ) -> None:
        self._config = config or ServerConfig()
        self._adapter = adapter if adapter is not None else resolve_adapter_for_config(self._config)
        self._cleanup_temp_state = bool(cleanup_temp_state)

        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        if self._config.state_dir is not None:
            self._state_dir = Path(self._config.state_dir)
            self._state_dir.mkdir(parents=True, exist_ok=True)
        else:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="labdojo_validate_engine_")
            self._state_dir = Path(self._temp_dir.name)

        self._events_dir = self._state_dir / "events"
        self._events_dir.mkdir(parents=True, exist_ok=True)

        self._store = SQLiteValidateStore(self._state_dir)
        self._default_time_manager = TimeManager(
            mode=self._config.time_mode,
            wall_scale=self._config.wall_scale,
            max_wall_delay_ms=self._config.max_wall_delay_ms,
        )
        sender = webhook_sender or default_http_webhook_sender

        def send_customer_webhook(url: str, payload: dict[str, Any], timeout_s: float) -> tuple[bool, str | None]:
            return sender(url, customer_notification(payload), timeout_s)

        self._job_manager = AsyncJobManager(
            store=self._store,
            time_manager=self._default_time_manager,
            webhook_timeout_s=self._config.webhook_timeout_s,
            webhook_sender=send_customer_webhook,
        )
        self._recovery_manager = ServiceRecoveryManager(self._store)

        self._lock = threading.RLock()
        self._sessions: dict[str, _ManagedSession] = {}
        self._closed = False

    # ------------------------------------------------------------------ properties

    @property
    def config(self) -> ServerConfig:
        return self._config

    @property
    def adapter(self) -> BaseCustomerAdapter:
        return self._adapter

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    @property
    def store(self) -> SQLiteValidateStore:
        return self._store

    @property
    def job_manager(self) -> AsyncJobManager:
        return self._job_manager

    @property
    def recovery_manager(self) -> ServiceRecoveryManager:
        return self._recovery_manager

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def __enter__(self) -> ValidateRuntimeEngine:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ session lifecycle

    def _events_path(self, session_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", session_id)
        return self._events_dir / f"{safe}.jsonl"

    def _get_managed(self, session_id: str) -> _ManagedSession:
        with self._lock:
            if self._closed:
                raise RuntimeError("ValidateRuntimeEngine is closed")
            managed = self._sessions.get(session_id)
            if managed is None:
                raise KeyError(f"Unknown session_id: {session_id!r}")
            return managed

    def list_session_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._sessions))

    def has_session(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._sessions

    def create_session(
        self,
        *,
        scenario: ScenarioSpec | Mapping[str, Any] | None = None,
        case_id: str | None = None,
        suite_path: Path | str | None = None,
        workcell: WorkcellSpec | Mapping[str, Any] | None = None,
        session_id: str | None = None,
        initial_slots: Mapping[str, str] | None = None,
        seed: int | None = None,
        run_id: str | None = None,
        transport: TransportKind = "python",
        adapter: BaseCustomerAdapter | None = None,
    ) -> dict[str, Any]:
        """Create and persist a new isolated Validate session."""
        with self._lock:
            if self._closed:
                raise RuntimeError("ValidateRuntimeEngine is closed")

        resolved_scenario: ScenarioSpec | None = None
        if isinstance(scenario, ScenarioSpec):
            resolved_scenario = scenario
        elif isinstance(scenario, Mapping) and scenario:
            resolved_scenario = ScenarioSpec.from_dict(dict(scenario))
        elif case_id is not None:
            resolved_scenario = load_scenario_spec(
                case_id,
                suite_path=suite_path,
                initial_slots=initial_slots,
            )

        if initial_slots and resolved_scenario is not None:
            merged_slots = {**resolved_scenario.initial_slots, **{str(k): str(v) for k, v in initial_slots.items()}}
            resolved_scenario = replace(resolved_scenario, initial_slots=merged_slots)

        if isinstance(workcell, WorkcellSpec):
            resolved_workcell = workcell
        elif isinstance(workcell, Mapping) and workcell:
            resolved_workcell = WorkcellSpec.from_dict(dict(workcell))
        else:
            resolved_workcell = default_empty_workcell_spec()

        eff_seed = seed if seed is not None else (resolved_scenario.seed if resolved_scenario is not None else 0)
        eff_case_id = (
            resolved_scenario.case_id
            if resolved_scenario is not None
            else (str(case_id) if case_id else "ad_hoc")
        )
        eff_run_id = run_id or f"run-{uuid.uuid4().hex[:12]}"
        eff_session_id = session_id or f"sess-{uuid.uuid4().hex[:12]}"
        eff_adapter = adapter if adapter is not None else self._adapter

        with self._lock:
            if eff_session_id in self._sessions:
                raise ValueError(f"Session {eff_session_id!r} already exists")

        val_session = ValidateSession(
            workcell=resolved_workcell,
            scenario=resolved_scenario,
            session_id=eff_session_id,
            initial_slots=initial_slots if resolved_scenario is None else None,
            seed=eff_seed,
        )
        fault_rules = resolved_scenario.faults if resolved_scenario is not None else ()
        fault_injector = DeterministicFaultInjector(fault_rules, seed=eff_seed)
        time_mgr = TimeManager(
            mode=self._config.time_mode,
            initial_sim_time_s=val_session.sim_time_s,
            wall_scale=self._config.wall_scale,
            max_wall_delay_ms=self._config.max_wall_delay_ms,
        )
        recorder = PersistedEventRecorder(
            run_id=eff_run_id,
            case_id=eff_case_id,
            jsonl_path=self._events_path(eff_session_id),
        )

        managed = _ManagedSession(
            session_id=eff_session_id,
            run_id=eff_run_id,
            case_id=eff_case_id,
            workcell=resolved_workcell,
            scenario=resolved_scenario,
            session=val_session,
            fault_injector=fault_injector,
            event_recorder=recorder,
            event_proxy=_TransportEventRecorderProxy(recorder, lambda: managed.active_transport),
            time_manager=time_mgr,
            adapter=eff_adapter,
            active_transport=transport,
        )

        # Register session with AsyncJobManager (fault_injector intentionally kept None
        # on AsyncJobManager so ValidateRuntimeEngine is the single fault controller).
        self._job_manager.register_session(
            eff_session_id,
            scenario=resolved_scenario,
            workcell=resolved_workcell,
            seed=eff_seed,
            parameter_snapshot=val_session.parameter_snapshot,
            parameter_snapshot_digest=val_session.parameter_snapshot_digest,
            time_manager=time_mgr,
            event_recorder=managed.event_proxy,
            fault_injector=None,
            suppress_completion=lambda job, request, now: self._suppress_job_completion(managed, job, request, now),
        )
        self._persist_session_metadata(managed)

        with self._lock:
            self._sessions[eff_session_id] = managed

        return self.session_metadata(eff_session_id)

    def recover_session(
        self,
        session_id: str,
        *,
        transport: TransportKind = "python",
        adapter: BaseCustomerAdapter | None = None,
    ) -> dict[str, Any]:
        """Recover a persisted session from SQLite into a brand-new ValidateSession."""
        with self._lock:
            if self._closed:
                raise RuntimeError("ValidateRuntimeEngine is closed")
            existing = self._sessions.pop(session_id, None)

        if existing is not None:
            with existing.lock:
                existing.closed = True
                existing.session.close()

        persisted = self._store.get_session(session_id)
        if persisted is None:
            raise KeyError(f"Persisted session {session_id!r} not found in SQLiteValidateStore")

        scenario_obj = (
            ScenarioSpec.from_dict(persisted.scenario)
            if persisted.scenario and "case_id" in persisted.scenario
            else None
        )
        workcell_obj = (
            WorkcellSpec.from_dict(persisted.workcell)
            if persisted.workcell and "workcell_id" in persisted.workcell
            else default_empty_workcell_spec()
        )
        eff_seed = persisted.seed
        eff_case_id = persisted.case_id or (scenario_obj.case_id if scenario_obj else "ad_hoc")
        eff_run_id = str(persisted.metadata.get("run_id") or f"run-{uuid.uuid4().hex[:12]}")
        eff_adapter = adapter if adapter is not None else self._adapter

        fault_rules = scenario_obj.faults if scenario_obj is not None else ()
        fault_injector = DeterministicFaultInjector(fault_rules, seed=eff_seed)
        time_mgr = TimeManager(
            mode=self._config.time_mode,
            initial_sim_time_s=persisted.sim_time_s,
            wall_scale=self._config.wall_scale,
            max_wall_delay_ms=self._config.max_wall_delay_ms,
        )
        recorder = PersistedEventRecorder(
            run_id=eff_run_id,
            case_id=eff_case_id,
            jsonl_path=self._events_path(session_id),
        )

        active_transport_holder: list[TransportKind] = [transport]
        event_proxy = _TransportEventRecorderProxy(recorder, lambda: active_transport_holder[0])

        def _session_factory(persisted_rec: Any) -> ValidateSession:
            _ = persisted_rec
            return ValidateSession(
                workcell=workcell_obj,
                scenario=scenario_obj,
                session_id=session_id,
                seed=eff_seed,
            )

        recovery_result = self._recovery_manager.recover_session(
            session_id,
            session_factory=_session_factory,
            fault_injector=fault_injector,
            event_recorder=event_proxy,
            job_manager=self._job_manager,
        )
        new_session = recovery_result.session
        assert isinstance(new_session, ValidateSession)

        # Re-apply unconfirmed uncertain_state carrier locks persisted before restart.
        stored_uncertain = dict(persisted.metadata.get("uncertain_carriers", {}))
        restored_uncertain: dict[str, dict[str, Any]] = {}
        for cid, info in stored_uncertain.items():
            if not isinstance(info, Mapping):
                continue
            cand_slots = list(info.get("candidate_slots", ()))
            reason = str(info.get("reason", "recovered_uncertain_state"))
            if cand_slots:
                new_session.mark_carrier_uncertain(str(cid), cand_slots, reason=reason)
                restored_uncertain[str(cid)] = {
                    "candidate_slots": cand_slots,
                    "reason": reason,
                }

        time_mgr.sync_sim_time(new_session.sim_time_s, allow_rewind=True)

        # Initialize op/attempt counters above all persisted operations so IDs never collide.
        existing_ops = self._store.list_operations(session_id, effective_only=False)
        max_op_num = len(existing_ops)
        max_att_num = len(existing_ops)
        for op_rec in existing_ops:
            max_op_num = max(max_op_num, _extract_numeric_suffix(op_rec.operation_id))
            max_att_num = max(max_att_num, _extract_numeric_suffix(op_rec.attempt_id))

        managed = _ManagedSession(
            session_id=session_id,
            run_id=eff_run_id,
            case_id=eff_case_id,
            workcell=workcell_obj,
            scenario=scenario_obj,
            session=new_session,
            fault_injector=fault_injector,
            event_recorder=recorder,
            event_proxy=event_proxy,
            time_manager=time_mgr,
            adapter=eff_adapter,
            active_transport=transport,
            disconnected=persisted.disconnected,
            op_counter=max_op_num,
            attempt_counter=max_att_num,
            uncertain_carriers=restored_uncertain,
        )
        active_transport_holder[0] = managed.active_transport
        managed.event_proxy = _TransportEventRecorderProxy(recorder, lambda: managed.active_transport)

        # Re-wire per-session runtime inside AsyncJobManager without clobbering recovered jobs.
        self._job_manager.register_session(
            session_id,
            time_manager=time_mgr,
            event_recorder=managed.event_proxy,
            fault_injector=None,
            suppress_completion=lambda job, request, now: self._suppress_job_completion(managed, job, request, now),
        )
        for job in recovery_result.recovered_jobs:
            managed.job_phys_requests[job.job_id] = OperationRequest(
                operation=job.operation,
                target_device=job.target_device,
                params=dict(job.params),
                client_request_id=job.client_request_id,
                operation_id=job.operation_id,
                attempt_id=job.attempt_id,
                session_id=job.session_id,
                timeout_s=job.timeout_s,
                callback_url=job.callback_url,
                transport=transport,
            )
            if job.lifecycle.action_effective or job.status in ("completed", "cancelled", "failed", "uncertain"):
                managed.job_post_fault_handled.add(job.job_id)

        self._persist_session_metadata(managed)

        with self._lock:
            self._sessions[session_id] = managed

        return recovery_result.to_dict()

    def restart_session(
        self,
        session_id: str,
        *,
        transport: TransportKind | None = None,
    ) -> dict[str, Any]:
        """Real session restart: destroy in-memory session & job runtime, rebuild from SQLite."""
        managed = self._get_managed(session_id)
        with managed.lock:
            eff_transport = transport if transport is not None else managed.active_transport
            eff_adapter = managed.adapter
            self._persist_session_metadata(managed)
            managed.closed = True
            managed.session.close()

        # Discard in-memory session and AsyncJobManager runtime for this session completely.
        with self._lock:
            self._sessions.pop(session_id, None)
        with self._job_manager._meta_lock:
            self._job_manager._sessions.pop(session_id, None)

        return self.recover_session(session_id, transport=eff_transport, adapter=eff_adapter)

    def close_session(self, session_id: str) -> None:
        with self._lock:
            managed = self._sessions.pop(session_id, None)
        if managed is None:
            return
        with managed.lock:
            if not managed.closed:
                self._persist_session_metadata(managed, status="closed")
                managed.closed = True
                managed.session.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            sessions = list(self._sessions.values())
            self._sessions.clear()

        for managed in sessions:
            with managed.lock:
                if not managed.closed:
                    try:
                        self._persist_session_metadata(managed)
                    except Exception:
                        pass
                    managed.closed = True
                    managed.session.close()

        self._store.close()
        if self._temp_dir is not None and self._cleanup_temp_state:
            self._temp_dir.cleanup()
            self._temp_dir = None

    # ------------------------------------------------------------------ helpers

    def _persist_session_metadata(
        self,
        managed: _ManagedSession,
        *,
        status: str | None = None,
    ) -> None:
        if self._store.closed:
            return
        read_op = managed.adapter.mapper.to_customer_operation("read_state")
        read_dev_param = "equipment_id"
        for op_map in managed.adapter.config.operations:
            if op_map.customer_op == read_op:
                for p in op_map.params:
                    if p.canonical_name == "device":
                        read_dev_param = p.customer_name
                        break
                break
        meta = {
            "run_id": managed.run_id,
            "adapter_name": managed.adapter.adapter_name,
            "adapter_config_digest": managed.adapter.config_digest,
            "idempotency_mode": managed.adapter.config.idempotency.mode,
            "read_state_customer_op": read_op,
            "read_state_device_param": read_dev_param,
            "uncertain_carriers": deepcopy(managed.uncertain_carriers),
        }
        self._store.upsert_session(
            managed.session_id,
            scenario=managed.scenario,
            workcell=managed.workcell,
            case_id=managed.case_id,
            seed=(managed.scenario.seed if managed.scenario is not None else 0),
            parameter_snapshot=managed.session.parameter_snapshot,
            parameter_snapshot_digest=managed.session.parameter_snapshot_digest,
            fault_state=managed.fault_injector.export_state(),
            sim_time_s=managed.session.sim_time_s,
            disconnected=managed.disconnected,
            status=status,
            metadata=meta,
        )

    def _next_op_and_attempt(self, managed: _ManagedSession, request: OperationRequest) -> tuple[str, str]:
        managed.op_counter += 1
        managed.attempt_counter += 1
        op_id = request.operation_id or f"op-{managed.op_counter:06d}"
        att_id = request.attempt_id or f"att-{managed.attempt_counter:06d}"
        return op_id, att_id

    def _finalize_response(
        self,
        managed: _ManagedSession,
        resp: OperationResponse,
    ) -> OperationResponse:
        """Attach adapter customer_status, mapped HTTP status, and customer_payload."""
        error = resp.error
        if error is not None:
            cust_code, http_status = managed.adapter.map_error_code(error.code)
            error = replace(error, customer_code=cust_code, http_status=http_status)
            resp = replace(resp, error=error, customer_status=cust_code)
        translated = managed.adapter.translate_response(resp)
        return replace(
            resp,
            customer_status=translated.get("status_code"),
            customer_payload=translated,
        )

    def customer_response(self, session_id: str, response: OperationResponse) -> OperationResponse:
        """Project a response at the Python or HTTP customer boundary."""
        return customer_response(response, self._get_managed(session_id).adapter)

    def _current_carrier_slot(self, managed: _ManagedSession, carrier_id: str | None) -> str | None:
        if not carrier_id:
            return None
        try:
            snap = managed.session.public_snapshot()
            c_info = snap.get("carriers", {}).get(carrier_id)
            if isinstance(c_info, Mapping):
                port_val = c_info.get("port")
                if isinstance(port_val, str) and port_val:
                    return port_val
                slot_val = c_info.get("slot") or c_info.get("location")
                if isinstance(slot_val, (list, tuple)) and len(slot_val) == 2:
                    return f"{slot_val[0]}.{slot_val[1]}"
                if isinstance(slot_val, str) and slot_val:
                    return slot_val
        except Exception:
            return None
        return None

    def _record_notification(
        self,
        managed: _ManagedSession,
        *,
        notification_kind: str,
        operation_id: str,
        attempt_id: str,
        operation: str,
        client_request_id: str | None,
        job_id: str | None,
        target_device: str | None,
        lifecycle: LifecycleFlags,
        result: Mapping[str, Any],
        error: OperationError | None,
        sim_time_s: float,
        is_late: bool = False,
        is_duplicate: bool = False,
        attempt_number: int = 1,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        wall_ms = managed.time_manager.wall_time_ms
        payload: dict[str, Any] = {
            "notification_kind": notification_kind,
            "session_id": managed.session_id,
            "job_id": job_id,
            "operation_id": operation_id,
            "attempt_id": attempt_id,
            "client_request_id": client_request_id,
            "operation": operation,
            "target_device": target_device,
            "status": "completed" if error is None else "failed",
            "lifecycle": lifecycle.to_dict(),
            "lifecycle_stage": lifecycle.highest_stage(),
            "sim_time_s": sim_time_s,
            "wall_time_ms": wall_ms,
            "result": dict(result),
            "error": error.to_dict() if error is not None else None,
            "is_late": is_late,
            "is_duplicate": is_duplicate,
            "attempt_number": attempt_number,
        }
        if extra:
            payload["extra"] = dict(extra)

        delivered = not managed.disconnected
        pending_for_reconnect = managed.disconnected
        cb_rec = self._store.record_callback(
            session_id=managed.session_id,
            job_id=job_id,
            operation_id=operation_id,
            notification_kind=notification_kind,
            attempt_number=attempt_number,
            is_late=is_late,
            is_duplicate=is_duplicate,
            delivered=delivered,
            pending_for_reconnect=pending_for_reconnect,
            payload=payload,
            error_message="client_disconnected" if pending_for_reconnect else None,
            sim_time_s=sim_time_s,
            wall_time_ms=wall_ms,
        )
        envelope = dict(payload)
        envelope["callback_id"] = cb_rec.callback_id
        envelope["delivered"] = delivered
        envelope["pending_for_reconnect"] = pending_for_reconnect
        if delivered:
            managed.notifications.append(envelope)
        return envelope

    def _build_job_response(
        self,
        managed: _ManagedSession,
        job: JobRecord,
        *,
        operation: str,
        operation_id: str,
        attempt_id: str,
        client_request_id: str | None,
        start_wall: float,
        ok: bool | None = None,
    ) -> OperationResponse:
        is_ok = (
            ok
            if ok is not None
            else (job.error is None and job.status not in ("failed", "timed_out", "uncertain"))
        )
        resp = OperationResponse(
            ok=is_ok,
            operation=operation,
            operation_id=operation_id,
            attempt_id=attempt_id,
            session_id=managed.session_id,
            client_request_id=client_request_id,
            job_id=job.job_id,
            result=job.to_dict(),
            error=job.error if not is_ok else None,
            lifecycle=job.lifecycle,
            sim_time_s=managed.session.sim_time_s,
            wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
            transport_delivered=(job.lifecycle.receipt_sent if job.status in ("completed", "failed") else True),
        )
        return self._finalize_response(managed, resp)

    # ------------------------------------------------------------------ post-settlement async fault hooks

    def _suppress_job_completion(
        self,
        managed: _ManagedSession,
        job: JobRecord,
        request: OperationRequest,
        sim_time_s: float,
    ) -> bool:
        if job.job_id in managed.job_post_fault_handled:
            return False
        original_request = managed.job_phys_requests.get(job.job_id, request)
        fault = managed.fault_injector.match_post_execution(original_request, sim_time_s=sim_time_s)
        managed.job_completion_faults[job.job_id] = fault
        return fault is not None and fault.fault_type == "receipt_lost"

    def _apply_post_settlement_faults(
        self,
        managed: _ManagedSession,
        settled_jobs: Sequence[JobRecord],
    ) -> tuple[JobRecord, ...]:
        """Apply post-execution fault rules when async jobs finish executing physically."""
        updated_jobs: list[JobRecord] = []
        for job in settled_jobs:
            if job.job_id in managed.job_post_fault_handled:
                updated_jobs.append(job)
                continue
            if job.status != "completed" or not job.lifecycle.action_effective:
                updated_jobs.append(job)
                continue

            managed.job_post_fault_handled.add(job.job_id)
            phys_req = managed.job_phys_requests.get(job.job_id) or OperationRequest(
                operation=job.operation,
                target_device=job.target_device,
                params=dict(job.params),
                client_request_id=job.client_request_id,
                operation_id=job.operation_id,
                attempt_id=job.attempt_id,
                session_id=job.session_id,
                transport=managed.active_transport,
            )
            now_sim = managed.session.sim_time_s
            carrier_id = _extract_carrier_id(phys_req.params)
            target_slot = _extract_target_slot(phys_req.params)

            # If submission-time response_delay requested late_receipt and job completed without
            # going through timed_out first, emit late_receipt explicitly.
            post_fault = managed.job_completion_faults.pop(job.job_id, None)
            if job.job_id in managed.job_late_receipt_flag:
                managed.job_late_receipt_flag.discard(job.job_id)
                already_late = any(
                    ev.event_type == "late_receipt" and ev.job_id == job.job_id
                    for ev in managed.event_recorder.events()
                )
                if not already_late and (post_fault is None or post_fault.fault_type != "receipt_lost"):
                    self._job_manager.dispatch_late_receipt(managed.session_id, job.job_id)
                    job = self._job_manager.query_job(managed.session_id, job.job_id) or job

            if post_fault is None:
                self._persist_session_metadata(managed)
                updated_jobs.append(job)
                continue

            err = fault_rule_to_error(post_fault)
            cust_code, http_status = managed.adapter.map_error_code(err.code)
            err = replace(err, customer_code=cust_code, http_status=http_status)

            ev_fault = managed.event_recorder.record(
                session_id=managed.session_id,
                sim_time_s=now_sim,
                caller="fault_injector",
                transport=managed.active_transport,
                event_type="fault_injected",
                operation=phys_req.operation,
                operation_id=job.operation_id,
                attempt_id=job.attempt_id,
                client_request_id=job.client_request_id,
                job_id=job.job_id,
                device_id=phys_req.target_device,
                carrier_id=carrier_id,
                accepted=True,
                effective=True,
                delivered=(post_fault.fault_type != "receipt_lost"),
                fault_id=post_fault.fault_id,
                fault_type=post_fault.fault_type,
                error_code=err.code if post_fault.fault_type != "duplicate_request" else None,
                payload={
                    "to_slot": target_slot,
                    "carrier_id": carrier_id,
                    "fault_params": deepcopy(post_fault.params),
                },
            )
            managed.fault_injector.mark_triggered(
                post_fault.fault_id,
                event_seq=ev_fault.event_seq,
                sim_time_s=now_sim,
            )

            if post_fault.fault_type == "receipt_lost":
                lost_flags = LifecycleFlags(
                    request_received=True,
                    action_started=True,
                    action_effective=True,
                    action_completed=True,
                    receipt_sent=False,
                    client_confirmed=False,
                )
                job = replace(
                    job,
                    lifecycle=lost_flags,
                    callback_delivered=False,
                    error=err,
                )
                managed.notifications = [
                    n for n in managed.notifications if n.get("job_id") != job.job_id
                ]
                self._store.save_job(job)
                self._store.upsert_operation(
                    session_id=managed.session_id,
                    operation_id=job.operation_id,
                    attempt_id=job.attempt_id,
                    client_request_id=job.client_request_id,
                    job_id=job.job_id,
                    operation=job.operation,
                    target_device=job.target_device,
                    params=job.params,
                    lifecycle=lost_flags,
                    ok=False,
                    result=job.result,
                    error=err,
                    sim_time_s=now_sim,
                    transport=managed.active_transport,
                    transport_delivered=False,
                    monotonic_lifecycle=False,
                )
                rt = self._job_manager._get_runtime(managed.session_id)
                with rt.lock:
                    rt.jobs[job.job_id] = job
            elif post_fault.fault_type == "duplicate_request":
                dup_count = max(2, int(post_fault.params.get("duplicate_count", 2)))
                if post_fault.params.get("deliver_duplicate_notification", True):
                    for _ in range(dup_count - 1):
                        self._job_manager.dispatch_duplicate_notification(
                            managed.session_id,
                            job.job_id,
                            extra_payload={"fault_id": post_fault.fault_id},
                        )
                    job = self._job_manager.query_job(managed.session_id, job.job_id) or job
            elif post_fault.fault_type == "uncertain_state":
                cand_slots_raw = post_fault.params.get("candidate_slots")
                cand_slots: list[str] = []
                if isinstance(cand_slots_raw, (list, tuple)):
                    cand_slots = [str(s) for s in cand_slots_raw if s]
                if not cand_slots:
                    from_slot = managed.job_from_slot.get(job.job_id)
                    if from_slot:
                        cand_slots.append(from_slot)
                    if target_slot and target_slot not in cand_slots:
                        cand_slots.append(target_slot)
                if carrier_id and cand_slots:
                    managed.session.mark_carrier_uncertain(
                        carrier_id,
                        cand_slots,
                        reason=post_fault.fault_id,
                    )
                    managed.uncertain_carriers[carrier_id] = {
                        "candidate_slots": list(cand_slots),
                        "reason": post_fault.fault_id,
                    }
                    managed.event_recorder.record(
                        session_id=managed.session_id,
                        sim_time_s=now_sim,
                        caller="fault_injector",
                        transport=managed.active_transport,
                        event_type="carrier_uncertain",
                        operation=phys_req.operation,
                        operation_id=job.operation_id,
                        attempt_id=job.attempt_id,
                        job_id=job.job_id,
                        carrier_id=carrier_id,
                        accepted=True,
                        effective=True,
                        delivered=True,
                        fault_id=post_fault.fault_id,
                        fault_type="uncertain_state",
                        error_code="UNCERTAIN_STATE",
                        payload={
                            "carrier_id": carrier_id,
                            "candidate_slots": list(cand_slots),
                            "carrier_uncertain": True,
                        },
                    )
                unc_flags = LifecycleFlags(
                    request_received=True,
                    action_started=True,
                    action_effective=True,
                    action_completed=False,
                    receipt_sent=True,
                    client_confirmed=False,
                )
                job = replace(job, status="uncertain", lifecycle=unc_flags, error=err)
                self._store.save_job(job)
                rt = self._job_manager._get_runtime(managed.session_id)
                with rt.lock:
                    rt.jobs[job.job_id] = job
            elif post_fault.fault_type == "response_delay":
                delay_s = float(post_fault.params.get("delay_s", 0.5))
                managed.time_manager.apply_delay(delay_s, advance_sim=False)
                if post_fault.params.get("late_receipt", False):
                    self._job_manager.dispatch_late_receipt(managed.session_id, job.job_id)
                    job = self._job_manager.query_job(managed.session_id, job.job_id) or job

            self._persist_session_metadata(managed)
            updated_jobs.append(job)

        return tuple(updated_jobs)

    # ------------------------------------------------------------------ core operations

    def execute_customer_op(
        self,
        session_id: str,
        customer_op: str,
        customer_payload: Mapping[str, Any] | None = None,
        *,
        client_request_id: str | None = None,
        async_mode: bool | None = None,
        timeout_s: float | None = None,
        callback_url: str | None = None,
        transport: TransportKind = "python",
    ) -> OperationResponse:
        """Translate and execute one customer operation through the unified engine."""
        start_wall = time.perf_counter()
        managed = self._get_managed(session_id)
        raw_payload = dict(customer_payload or {})

        with managed.lock:
            managed.active_transport = transport

            # Closed session check.
            if managed.closed or managed.session.closed:
                op_id, att_id = self._next_op_and_attempt(
                    managed,
                    OperationRequest(operation=customer_op, session_id=session_id, transport=transport),
                )
                resp = OperationResponse(
                    ok=False,
                    operation=customer_op,
                    operation_id=op_id,
                    attempt_id=att_id,
                    session_id=session_id,
                    client_request_id=client_request_id,
                    error=OperationError(
                        code="SESSION_CLOSED",
                        message=f"Validation session {session_id!r} is closed",
                        http_status=410,
                        retryable=False,
                    ),
                    lifecycle=LifecycleFlags(request_received=True, receipt_sent=True),
                    sim_time_s=managed.time_manager.sim_time_s,
                    wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                    transport_delivered=True,
                )
                return self._finalize_response(managed, resp)

            # Translate customer request via CustomerAdapterProtocol.
            try:
                translated_req = managed.adapter.translate_request(
                    customer_op,
                    raw_payload,
                    client_request_id=client_request_id,
                    session_id=session_id,
                    transport=transport,
                    async_mode=async_mode,
                    timeout_s=timeout_s,
                    callback_url=callback_url,
                )
            except (AdapterMappingError, ValueError) as exc:
                op_id, att_id = self._next_op_and_attempt(
                    managed,
                    OperationRequest(operation=customer_op, session_id=session_id, transport=transport),
                )
                err = OperationError(
                    code="INVALID_ARGUMENT",
                    message=str(exc),
                    http_status=400,
                    retryable=False,
                    details={"customer_op": customer_op},
                )
                resp = OperationResponse(
                    ok=False,
                    operation=customer_op,
                    operation_id=op_id,
                    attempt_id=att_id,
                    session_id=session_id,
                    client_request_id=client_request_id,
                    error=err,
                    lifecycle=LifecycleFlags(request_received=True, receipt_sent=True),
                    sim_time_s=managed.session.sim_time_s,
                    wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                    transport_delivered=True,
                )
                return self._finalize_response(managed, resp)

            op_id, att_id = self._next_op_and_attempt(managed, translated_req)
            req = replace(
                translated_req,
                operation_id=op_id,
                attempt_id=att_id,
                session_id=session_id,
                transport=transport,
            )

            # 1. Explicit unsupported/unknown operation handling (HTTP 501, zero world mutation).
            if req.operation == "unknown_op":
                now_sim = managed.session.sim_time_s
                resp = managed.adapter.build_unsupported_operation_response(
                    req,
                    operation_id=op_id,
                    attempt_id=att_id,
                    session_id=session_id,
                    sim_time_s=now_sim,
                    wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                )
                managed.event_recorder.record(
                    session_id=session_id,
                    sim_time_s=now_sim,
                    caller=req.caller,
                    transport=transport,
                    event_type="operation_rejected",
                    operation="unknown_op",
                    operation_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    device_id=req.target_device,
                    accepted=True,
                    effective=False,
                    delivered=True,
                    error_code="UNSUPPORTED_OPERATION",
                    payload={"customer_op": customer_op, "http_status": 501},
                    lifecycle=resp.lifecycle,
                )
                return resp

            # 2. Control ops that bypass disconnect check: advance_time.
            if req.operation == "advance_time":
                dur = float(req.params.get("duration_s", req.params.get("duration", 0.0)))
                return self._advance_time_locked(
                    managed,
                    dur,
                    operation_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    transport=transport,
                    start_wall=start_wall,
                )

            # 3. Disconnected transport check for all device/job ops.
            if managed.disconnected:
                now_sim = managed.session.sim_time_s
                err = OperationError(
                    code="DEVICE_OFFLINE",
                    message="Transport channel is disconnected; call reconnect() before issuing operations",
                    http_status=503,
                    retryable=True,
                    fix="Call reconnect() and reconcile device state before retrying",
                    details={"disconnected": True, "customer_op": customer_op},
                )
                flags = LifecycleFlags(
                    request_received=False,
                    action_started=False,
                    action_effective=False,
                    action_completed=False,
                    receipt_sent=False,
                    client_confirmed=False,
                )
                managed.event_recorder.record(
                    session_id=session_id,
                    sim_time_s=now_sim,
                    caller=req.caller,
                    transport=transport,
                    event_type="operation_failed",
                    operation=req.operation,
                    operation_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    device_id=req.target_device,
                    accepted=False,
                    effective=False,
                    delivered=False,
                    error_code="DEVICE_OFFLINE",
                    payload={"disconnected": True, "customer_op": customer_op},
                    lifecycle=flags,
                )
                resp = OperationResponse(
                    ok=False,
                    operation=req.operation,
                    operation_id=op_id,
                    attempt_id=att_id,
                    session_id=session_id,
                    client_request_id=req.client_request_id,
                    error=err,
                    lifecycle=flags,
                    sim_time_s=now_sim,
                    wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                    transport_delivered=False,
                )
                return self._finalize_response(managed, resp)

            # 4. Async job control ops routed to AsyncJobManager.
            if req.operation == "query_job":
                return self._query_job_locked(
                    managed,
                    str(req.params.get("job_id", "")),
                    operation_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    caller=req.caller,
                    transport=transport,
                    start_wall=start_wall,
                )
            if req.operation == "cancel_job":
                return self._cancel_job_locked(
                    managed,
                    str(req.params.get("job_id", "")),
                    operation_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    caller=req.caller,
                    transport=transport,
                    start_wall=start_wall,
                )
            if req.operation == "wait_job":
                return self._wait_job_locked(
                    managed,
                    str(req.params.get("job_id", "")),
                    timeout_s=req.timeout_s,
                    operation_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    caller=req.caller,
                    transport=transport,
                    start_wall=start_wall,
                )
            if req.operation == "confirm_receipt":
                return self._confirm_receipt_locked(
                    managed,
                    str(req.params.get("operation_id", "")),
                    req_op_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    transport=transport,
                    start_wall=start_wall,
                )

            # 5. Build canonical physical request (mapping submit_job -> sub_operation e.g. move_carrier).
            is_async = req.operation == "submit_job" or bool(req.async_mode)
            if req.operation == "submit_job":
                sub_op = str(req.params.get("sub_operation") or "move_carrier")
                phys_params = {k: v for k, v in req.params.items() if k != "sub_operation"}
                phys_req = replace(req, operation=sub_op, params=phys_params, async_mode=True)
            else:
                phys_req = req

            carrier_id = _extract_carrier_id(phys_req.params)
            target_slot = _extract_target_slot(phys_req.params)

            # 6. Adapter-side idempotency deduplication (STRICTLY gated by adapter policy).
            idem_policy = managed.adapter.config.idempotency
            idem_key: str | None = None
            req_digest: str | None = None
            if managed.adapter.should_deduplicate_in_adapter():
                idem_key = managed.adapter.extract_idempotency_key(
                    raw_payload,
                    client_request_id=req.client_request_id,
                )
                if idem_key:
                    req_digest = _idempotency_digest(phys_req)
                    cached = self._store.get_idempotency_record(
                        session_id,
                        idem_key,
                        policy=idem_policy,
                    )
                    if cached is not None:
                        now_sim = managed.session.sim_time_s
                        if idem_policy.reject_conflicting_payload and cached.request_digest != req_digest:
                            err = OperationError(
                                code="DUPLICATE_REQUEST",
                                message="Idempotency key reused with conflicting payload",
                                http_status=409,
                                retryable=False,
                                details={
                                    "idempotency_key": idem_key,
                                    "original_operation_id": cached.operation_id,
                                },
                            )
                            flags = LifecycleFlags(request_received=True, receipt_sent=True)
                            managed.event_recorder.record(
                                session_id=session_id,
                                sim_time_s=now_sim,
                                caller=req.caller,
                                transport=transport,
                                event_type="operation_rejected",
                                operation=phys_req.operation,
                                operation_id=op_id,
                                attempt_id=att_id,
                                client_request_id=req.client_request_id,
                                device_id=phys_req.target_device,
                                carrier_id=carrier_id,
                                accepted=True,
                                effective=False,
                                delivered=True,
                                error_code="DUPLICATE_REQUEST",
                                payload={"idempotency_key": idem_key, "original_operation_id": cached.operation_id},
                                lifecycle=flags,
                            )
                            resp = OperationResponse(
                                ok=False,
                                operation=req.operation,
                                operation_id=op_id,
                                attempt_id=att_id,
                                session_id=session_id,
                                client_request_id=req.client_request_id,
                                error=err,
                                lifecycle=flags,
                                sim_time_s=now_sim,
                                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                                transport_delivered=True,
                            )
                            return self._finalize_response(managed, resp)

                        cached_resp = OperationResponse.from_dict(cached.response_payload)
                        replayed = replace(
                            cached_resp,
                            attempt_id=att_id,
                            sim_time_s=now_sim,
                            wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                            duplicate_of=cached.operation_id,
                        )
                        replayed = self._finalize_response(managed, replayed)
                        managed.event_recorder.record(
                            session_id=session_id,
                            sim_time_s=now_sim,
                            caller=req.caller,
                            transport=transport,
                            event_type="idempotency_replay",
                            operation=phys_req.operation,
                            operation_id=replayed.operation_id,
                            attempt_id=att_id,
                            client_request_id=req.client_request_id,
                            job_id=replayed.job_id,
                            device_id=phys_req.target_device,
                            carrier_id=carrier_id,
                            accepted=True,
                            effective=replayed.lifecycle.action_effective,
                            delivered=True,
                            payload={
                                "replayed_cached_receipt": True,
                                "duplicate_of": cached.operation_id,
                                "idempotency_key": idem_key,
                            },
                            lifecycle=replayed.lifecycle,
                        )
                        return replayed

            # 7. Pre-execution fault injection (unified across sync and async).
            now_sim = managed.session.sim_time_s
            pre_fault = managed.fault_injector.match_pre_execution(phys_req, sim_time_s=now_sim)
            if pre_fault is not None:
                return self._handle_pre_fault_locked(
                    managed,
                    req=req,
                    phys_req=phys_req,
                    pre_fault=pre_fault,
                    op_id=op_id,
                    att_id=att_id,
                    carrier_id=carrier_id,
                    target_slot=target_slot,
                    transport=transport,
                    start_wall=start_wall,
                )

            # Flush injector call_counts even when no pre-fault matched (e.g. trigger_on_call=2).
            self._persist_session_metadata(managed)

            # 8. Dispatch to async job path vs synchronous execution path.
            if is_async:
                resp = self._execute_async_locked(
                    managed,
                    req=req,
                    phys_req=phys_req,
                    op_id=op_id,
                    att_id=att_id,
                    carrier_id=carrier_id,
                    target_slot=target_slot,
                    transport=transport,
                    start_wall=start_wall,
                )
            else:
                resp = self._execute_sync_locked(
                    managed,
                    req=req,
                    phys_req=phys_req,
                    op_id=op_id,
                    att_id=att_id,
                    carrier_id=carrier_id,
                    target_slot=target_slot,
                    transport=transport,
                    start_wall=start_wall,
                )

            # 9. Persist idempotency cache ONLY when adapter explicitly enables adapter dedup.
            if (
                managed.adapter.should_deduplicate_in_adapter()
                and idem_key
                and req_digest
                and resp.lifecycle.request_received
            ):
                self._store.put_idempotency_record(
                    session_id,
                    idem_key,
                    policy=idem_policy,
                    operation=phys_req.operation,
                    operation_id=resp.operation_id,
                    job_id=resp.job_id,
                    request_digest=req_digest,
                    response_payload=resp.to_dict(),
                    sim_time_s=resp.sim_time_s,
                )

            return resp

    def _handle_pre_fault_locked(
        self,
        managed: _ManagedSession,
        *,
        req: OperationRequest,
        phys_req: OperationRequest,
        pre_fault: FaultRule,
        op_id: str,
        att_id: str,
        carrier_id: str | None,
        target_slot: str | None,
        transport: TransportKind,
        start_wall: float,
    ) -> OperationResponse:
        now_sim = managed.session.sim_time_s
        is_req_lost = pre_fault.fault_type == "request_lost"
        err = fault_rule_to_error(pre_fault)
        cust_code, http_status = managed.adapter.map_error_code(err.code)
        err = replace(err, customer_code=cust_code, http_status=http_status)

        flags = LifecycleFlags(
            request_received=(not is_req_lost),
            action_started=False,
            action_effective=False,
            action_completed=False,
            receipt_sent=(not is_req_lost),
            client_confirmed=False,
        )
        transport_delivered = not is_req_lost

        if phys_req.operation in _MUTATING_UNIFIED_OPS or is_req_lost:
            self._store.upsert_operation(
                session_id=managed.session_id,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=req.client_request_id,
                operation=phys_req.operation,
                target_device=phys_req.target_device,
                params=phys_req.params,
                lifecycle=flags,
                ok=False,
                result={},
                error=err,
                sim_time_s=now_sim,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport=transport,
                caller=req.caller,
                transport_delivered=transport_delivered,
            )

        ev_fault = managed.event_recorder.record(
            session_id=managed.session_id,
            sim_time_s=now_sim,
            caller="fault_injector",
            transport=transport,
            event_type="fault_injected",
            operation=phys_req.operation,
            operation_id=op_id,
            attempt_id=att_id,
            client_request_id=req.client_request_id,
            device_id=phys_req.target_device,
            carrier_id=carrier_id,
            accepted=(not is_req_lost),
            effective=False,
            delivered=transport_delivered,
            fault_id=pre_fault.fault_id,
            fault_type=pre_fault.fault_type,
            error_code=err.code,
            payload={
                "to_slot": target_slot,
                "carrier_id": carrier_id,
                "fault_params": deepcopy(pre_fault.params),
            },
            lifecycle=flags,
        )
        managed.fault_injector.mark_triggered(
            pre_fault.fault_id,
            event_seq=ev_fault.event_seq,
            sim_time_s=now_sim,
        )
        managed.event_recorder.record(
            session_id=managed.session_id,
            sim_time_s=now_sim,
            caller=req.caller,
            transport=transport,
            event_type="operation_failed",
            operation=phys_req.operation,
            operation_id=op_id,
            attempt_id=att_id,
            client_request_id=req.client_request_id,
            device_id=phys_req.target_device,
            carrier_id=carrier_id,
            accepted=(not is_req_lost),
            effective=False,
            delivered=transport_delivered,
            fault_id=pre_fault.fault_id,
            fault_type=pre_fault.fault_type,
            error_code=err.code,
            payload={
                "to_slot": target_slot,
                "carrier_id": carrier_id,
                "error_code": err.code,
            },
            lifecycle=flags,
        )
        self._persist_session_metadata(managed)

        resp = OperationResponse(
            ok=False,
            operation=req.operation,
            operation_id=op_id,
            attempt_id=att_id,
            session_id=managed.session_id,
            client_request_id=req.client_request_id,
            error=err,
            lifecycle=flags,
            sim_time_s=now_sim,
            wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
            transport_delivered=transport_delivered,
        )
        return self._finalize_response(managed, resp)

    def _execute_async_locked(
        self,
        managed: _ManagedSession,
        *,
        req: OperationRequest,
        phys_req: OperationRequest,
        op_id: str,
        att_id: str,
        carrier_id: str | None,
        target_slot: str | None,
        transport: TransportKind,
        start_wall: float,
    ) -> OperationResponse:
        now_sim = managed.session.sim_time_s
        raw_dur = phys_req.params.get("duration_s")
        if raw_dur is not None:
            job_duration_s = float(raw_dur)
        elif managed.scenario is not None:
            job_duration_s = float(managed.scenario.async_job_duration_s)
        else:
            job_duration_s = 1.0

        eff_timeout_s = (
            req.timeout_s
            if req.timeout_s is not None
            else (managed.scenario.client_timeout_s if managed.scenario is not None else None)
        )

        # Match submission-time response_delay fault (so async_job_timeout, late_receipt,
        # and job_cancellation with cancel_before_effective all record FaultTriggerEvidence
        # even if cancelled before physical execution).
        late_receipt_requested = False
        peeked = _peek_next_matching_post_fault(managed.fault_injector, phys_req, sim_time_s=now_sim)
        if peeked is not None and peeked.fault_type == "response_delay":
            delay_fault = managed.fault_injector.match_post_execution(phys_req, sim_time_s=now_sim)
            if delay_fault is not None:
                delay_s = float(delay_fault.params.get("delay_s", 0.5))
                job_duration_s = max(job_duration_s, delay_s)
                late_receipt_requested = bool(delay_fault.params.get("late_receipt", False))
                managed.time_manager.apply_delay(delay_s, advance_sim=False)
                ev_fault = managed.event_recorder.record(
                    session_id=managed.session_id,
                    sim_time_s=now_sim,
                    caller="fault_injector",
                    transport=transport,
                    event_type="fault_injected",
                    operation=phys_req.operation,
                    operation_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    device_id=phys_req.target_device,
                    carrier_id=carrier_id,
                    accepted=True,
                    effective=False,
                    delivered=True,
                    fault_id=delay_fault.fault_id,
                    fault_type=delay_fault.fault_type,
                    payload={
                        "delay_s": delay_s,
                        "to_slot": target_slot,
                        "carrier_id": carrier_id,
                        "fault_params": deepcopy(delay_fault.params),
                    },
                )
                managed.fault_injector.mark_triggered(
                    delay_fault.fault_id,
                    event_seq=ev_fault.event_seq,
                    sim_time_s=now_sim,
                )
                self._persist_session_metadata(managed)

        from_slot = self._current_carrier_slot(managed, carrier_id)
        exec_params = dict(phys_req.params)
        if carrier_id:
            exec_params.setdefault("carrier_id", carrier_id)
        if target_slot:
            exec_params.setdefault("target_slot", target_slot)
            exec_params.setdefault("to_slot", target_slot)
        if from_slot:
            exec_params.setdefault("from_slot", from_slot)
        # Deferred physical execution happens at settlement time; zero inner duration avoids double-advancing sim clock.
        if phys_req.operation == "move_carrier":
            exec_params["duration_s"] = 0.0

        job_request = replace(
            phys_req,
            operation_id=op_id,
            attempt_id=att_id,
            params=exec_params,
            timeout_s=eff_timeout_s,
            callback_url=req.callback_url,
            session_id=managed.session_id,
            transport=transport,
        )

        def _on_notification(envelope: dict[str, Any]) -> None:
            managed.notifications.append(dict(envelope))

        job = self._job_manager.submit_job(
            managed.session,
            job_request,
            duration_s=job_duration_s,
            callback=_on_notification,
            effective_after_s=job_duration_s,
            idempotency_policy=None,
        )
        managed.job_phys_requests[job.job_id] = phys_req
        if from_slot:
            managed.job_from_slot[job.job_id] = from_slot
        if late_receipt_requested:
            managed.job_late_receipt_flag.add(job.job_id)

        if job.status == "completed":
            settled = self._apply_post_settlement_faults(managed, (job,))
            job = settled[0]

        self._persist_session_metadata(managed)
        return self._build_job_response(
            managed,
            job,
            operation="submit_job",
            operation_id=op_id,
            attempt_id=att_id,
            client_request_id=req.client_request_id,
            start_wall=start_wall,
        )

    def _execute_sync_locked(
        self,
        managed: _ManagedSession,
        *,
        req: OperationRequest,
        phys_req: OperationRequest,
        op_id: str,
        att_id: str,
        carrier_id: str | None,
        target_slot: str | None,
        transport: TransportKind,
        start_wall: float,
    ) -> OperationResponse:
        start_sim = managed.session.sim_time_s
        from_slot = self._current_carrier_slot(managed, carrier_id)

        # Special case: response_delay with cancel_before_effective=True on a synchronous call.
        # Convert to a cancellable in-flight job and return TIMEOUT with job_id so client can cancel.
        peeked = _peek_next_matching_post_fault(managed.fault_injector, phys_req, sim_time_s=start_sim)
        if (
            peeked is not None
            and peeked.fault_type == "response_delay"
            and bool(peeked.params.get("cancel_before_effective", False))
        ):
            job_resp = self._execute_async_locked(
                managed,
                req=replace(req, async_mode=True),
                phys_req=phys_req,
                op_id=op_id,
                att_id=att_id,
                carrier_id=carrier_id,
                target_slot=target_slot,
                transport=transport,
                start_wall=start_wall,
            )
            err = OperationError(
                code="TIMEOUT",
                message="Operation exceeded client timeout before taking effect; job can be cancelled",
                http_status=504,
                retryable=False,
                details={"job_id": job_resp.job_id, "cancel_before_effective": True},
            )
            timeout_resp = OperationResponse(
                ok=False,
                operation=phys_req.operation,
                operation_id=op_id,
                attempt_id=att_id,
                session_id=managed.session_id,
                client_request_id=req.client_request_id,
                job_id=job_resp.job_id,
                result=dict(job_resp.result),
                error=err,
                lifecycle=job_resp.lifecycle,
                sim_time_s=managed.session.sim_time_s,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport_delivered=True,
            )
            return self._finalize_response(managed, timeout_resp)

        # Execute against the single authoritative ValidateSession.
        use_native_req_id = managed.adapter.should_use_native_cli_request_id()
        raw_resp = managed.session.execute_operation(
            phys_req,
            use_native_cli_request_id=use_native_req_id,
        )
        end_sim = managed.session.sim_time_s
        managed.time_manager.sync_sim_time(end_sim)

        is_mutating = phys_req.operation in _MUTATING_UNIFIED_OPS

        if not raw_resp.ok:
            err = raw_resp.error or OperationError(
                code="COMMAND_REJECTED",
                message=f"Operation {phys_req.operation!r} failed",
                http_status=409,
                retryable=False,
            )
            if is_mutating:
                self._store.upsert_operation(
                    session_id=managed.session_id,
                    operation_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    operation=phys_req.operation,
                    target_device=phys_req.target_device,
                    params=phys_req.params,
                    lifecycle=raw_resp.lifecycle,
                    ok=False,
                    result=raw_resp.result,
                    error=err,
                    sim_time_s=end_sim,
                    wall_time_ms=raw_resp.wall_time_ms,
                    transport=transport,
                    caller=req.caller,
                    transport_delivered=True,
                )
            managed.event_recorder.record(
                session_id=managed.session_id,
                sim_time_s=end_sim,
                caller=req.caller,
                transport=transport,
                event_type="operation_failed",
                operation=phys_req.operation,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=req.client_request_id,
                device_id=phys_req.target_device,
                carrier_id=carrier_id,
                accepted=raw_resp.lifecycle.request_received,
                effective=raw_resp.lifecycle.action_effective,
                delivered=raw_resp.lifecycle.receipt_sent,
                error_code=err.code,
                payload={
                    "to_slot": target_slot,
                    "from_slot": from_slot,
                    "carrier_id": carrier_id,
                    "error_code": err.code,
                },
                lifecycle=raw_resp.lifecycle,
            )
            self._persist_session_metadata(managed)
            return self._finalize_response(managed, replace(raw_resp, operation_id=op_id, attempt_id=att_id))

        # Clear tracked uncertain carrier lock if confirm_carrier_slot succeeded.
        if phys_req.operation == "confirm_carrier_slot" and carrier_id:
            managed.uncertain_carriers.pop(carrier_id, None)

        # Post-execution fault injection check.
        post_fault = managed.fault_injector.match_post_execution(phys_req, sim_time_s=end_sim)
        if post_fault is not None:
            return self._handle_sync_post_fault_locked(
                managed,
                req=req,
                phys_req=phys_req,
                raw_resp=raw_resp,
                post_fault=post_fault,
                op_id=op_id,
                att_id=att_id,
                carrier_id=carrier_id,
                from_slot=from_slot,
                target_slot=target_slot,
                start_sim=start_sim,
                end_sim=end_sim,
                transport=transport,
                start_wall=start_wall,
            )

        # Persist mutating effective operation for real restart recovery.
        if is_mutating:
            # Record start_sim for move_carrier so timed replay lands on exact end_sim.
            persisted_sim_t = start_sim if phys_req.operation == "move_carrier" else end_sim
            self._store.upsert_operation(
                session_id=managed.session_id,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=req.client_request_id,
                operation=phys_req.operation,
                target_device=phys_req.target_device,
                params=phys_req.params,
                lifecycle=raw_resp.lifecycle,
                ok=True,
                result=raw_resp.result,
                error=None,
                sim_time_s=persisted_sim_t,
                wall_time_ms=raw_resp.wall_time_ms,
                transport=transport,
                caller=req.caller,
                transport_delivered=True,
                duplicate_of=raw_resp.duplicate_of,
            )

        event_payload: dict[str, Any] = {
            "carrier_id": carrier_id,
            "from_slot": from_slot,
            "to_slot": target_slot,
        }
        if phys_req.operation == "set_door_fractions":
            event_payload["door_fractions"] = {
                "outer": phys_req.params.get("outer"),
                "glass": phys_req.params.get("glass"),
            }
        if raw_resp.duplicate_of is not None:
            event_payload["duplicate_of"] = raw_resp.duplicate_of
            event_payload["replayed_cached_receipt"] = True

        managed.event_recorder.record(
            session_id=managed.session_id,
            sim_time_s=end_sim,
            caller=req.caller,
            transport=transport,
            event_type="operation_completed",
            operation=phys_req.operation,
            operation_id=op_id,
            attempt_id=att_id,
            client_request_id=req.client_request_id,
            device_id=phys_req.target_device,
            carrier_id=carrier_id,
            accepted=raw_resp.lifecycle.request_received,
            effective=raw_resp.lifecycle.action_effective,
            delivered=raw_resp.lifecycle.receipt_sent,
            client_confirmed=raw_resp.lifecycle.client_confirmed,
            payload=event_payload,
            lifecycle=raw_resp.lifecycle,
        )
        self._persist_session_metadata(managed)
        return self._finalize_response(
            managed,
            replace(raw_resp, operation_id=op_id, attempt_id=att_id),
        )

    def _handle_sync_post_fault_locked(
        self,
        managed: _ManagedSession,
        *,
        req: OperationRequest,
        phys_req: OperationRequest,
        raw_resp: OperationResponse,
        post_fault: FaultRule,
        op_id: str,
        att_id: str,
        carrier_id: str | None,
        from_slot: str | None,
        target_slot: str | None,
        start_sim: float,
        end_sim: float,
        transport: TransportKind,
        start_wall: float,
    ) -> OperationResponse:
        err = fault_rule_to_error(post_fault)
        cust_code, http_status = managed.adapter.map_error_code(err.code)
        err = replace(err, customer_code=cust_code, http_status=http_status)
        is_mutating = phys_req.operation in _MUTATING_UNIFIED_OPS
        persisted_sim_t = start_sim if phys_req.operation == "move_carrier" else end_sim

        if post_fault.fault_type == "receipt_lost":
            flags = LifecycleFlags(
                request_received=True,
                action_started=True,
                action_effective=True,
                action_completed=True,
                receipt_sent=False,
                client_confirmed=False,
            )
            if is_mutating:
                self._store.upsert_operation(
                    session_id=managed.session_id,
                    operation_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    operation=phys_req.operation,
                    target_device=phys_req.target_device,
                    params=phys_req.params,
                    lifecycle=flags,
                    ok=False,
                    result=raw_resp.result,
                    error=err,
                    sim_time_s=persisted_sim_t,
                    wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                    transport=transport,
                    caller=req.caller,
                    transport_delivered=False,
                )
            ev_fault = managed.event_recorder.record(
                session_id=managed.session_id,
                sim_time_s=end_sim,
                caller="fault_injector",
                transport=transport,
                event_type="fault_injected",
                operation=phys_req.operation,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=req.client_request_id,
                device_id=phys_req.target_device,
                carrier_id=carrier_id,
                accepted=True,
                effective=True,
                delivered=False,
                fault_id=post_fault.fault_id,
                fault_type="receipt_lost",
                error_code="RECEIPT_LOST",
                payload={
                    "carrier_id": carrier_id,
                    "from_slot": from_slot,
                    "to_slot": target_slot,
                    "fault_params": deepcopy(post_fault.params),
                },
                lifecycle=flags,
            )
            managed.fault_injector.mark_triggered(
                post_fault.fault_id,
                event_seq=ev_fault.event_seq,
                sim_time_s=end_sim,
            )
            managed.event_recorder.record(
                session_id=managed.session_id,
                sim_time_s=end_sim,
                caller=req.caller,
                transport=transport,
                event_type="operation_receipt_lost",
                operation=phys_req.operation,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=req.client_request_id,
                device_id=phys_req.target_device,
                carrier_id=carrier_id,
                accepted=True,
                effective=True,
                delivered=False,
                fault_id=post_fault.fault_id,
                fault_type="receipt_lost",
                error_code="RECEIPT_LOST",
                payload={"carrier_id": carrier_id, "from_slot": from_slot, "to_slot": target_slot},
                lifecycle=flags,
            )
            self._persist_session_metadata(managed)
            resp = OperationResponse(
                ok=False,
                operation=phys_req.operation,
                operation_id=op_id,
                attempt_id=att_id,
                session_id=managed.session_id,
                client_request_id=req.client_request_id,
                result={},
                error=err,
                lifecycle=flags,
                sim_time_s=end_sim,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport_delivered=False,
            )
            return self._finalize_response(managed, resp)

        if post_fault.fault_type == "response_delay":
            delay_s = float(post_fault.params.get("delay_s", 0.5))
            is_late_receipt = bool(post_fault.params.get("late_receipt", False))
            managed.time_manager.apply_delay(delay_s, advance_sim=False)
            if delay_s > 0.0:
                end_sim = managed.session.advance_time(delay_s)
                managed.time_manager.sync_sim_time(end_sim)

            eff_timeout = (
                req.timeout_s
                if req.timeout_s is not None
                else (managed.scenario.client_timeout_s if managed.scenario is not None else None)
            )
            timed_out = eff_timeout is not None and delay_s > eff_timeout

            flags = LifecycleFlags(
                request_received=True,
                action_started=True,
                action_effective=True,
                action_completed=True,
                receipt_sent=(not timed_out),
                client_confirmed=False,
            )
            if is_mutating:
                self._store.upsert_operation(
                    session_id=managed.session_id,
                    operation_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    operation=phys_req.operation,
                    target_device=phys_req.target_device,
                    params=phys_req.params,
                    lifecycle=flags,
                    ok=(not timed_out),
                    result=raw_resp.result,
                    error=(err if timed_out else None),
                    sim_time_s=persisted_sim_t,
                    wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                    transport=transport,
                    caller=req.caller,
                    transport_delivered=(not timed_out),
                )
            ev_fault = managed.event_recorder.record(
                session_id=managed.session_id,
                sim_time_s=end_sim,
                caller="fault_injector",
                transport=transport,
                event_type="fault_injected",
                operation=phys_req.operation,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=req.client_request_id,
                device_id=phys_req.target_device,
                carrier_id=carrier_id,
                accepted=True,
                effective=True,
                delivered=(not timed_out),
                fault_id=post_fault.fault_id,
                fault_type="response_delay",
                error_code=("TIMEOUT" if timed_out else None),
                payload={
                    "delay_s": delay_s,
                    "timeout_s": eff_timeout,
                    "late_receipt": is_late_receipt,
                    "carrier_id": carrier_id,
                    "from_slot": from_slot,
                    "to_slot": target_slot,
                },
                lifecycle=flags,
            )
            managed.fault_injector.mark_triggered(
                post_fault.fault_id,
                event_seq=ev_fault.event_seq,
                sim_time_s=end_sim,
            )

            if timed_out:
                managed.event_recorder.record(
                    session_id=managed.session_id,
                    sim_time_s=end_sim,
                    caller=req.caller,
                    transport=transport,
                    event_type="client_timeout",
                    operation=phys_req.operation,
                    operation_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    device_id=phys_req.target_device,
                    carrier_id=carrier_id,
                    accepted=True,
                    effective=True,
                    delivered=False,
                    fault_id=post_fault.fault_id,
                    fault_type="response_delay",
                    error_code="TIMEOUT",
                    payload={"delay_s": delay_s, "timeout_s": eff_timeout, "carrier_id": carrier_id, "to_slot": target_slot},
                    lifecycle=flags,
                )
                if is_late_receipt:
                    self._record_notification(
                        managed,
                        notification_kind="late_receipt",
                        operation_id=op_id,
                        attempt_id=att_id,
                        operation=phys_req.operation,
                        client_request_id=req.client_request_id,
                        job_id=None,
                        target_device=phys_req.target_device,
                        lifecycle=replace(flags, receipt_sent=True),
                        result=raw_resp.result,
                        error=None,
                        sim_time_s=end_sim,
                        is_late=True,
                        is_duplicate=False,
                        attempt_number=1,
                        extra={"fault_id": post_fault.fault_id, "delay_s": delay_s},
                    )
                    managed.event_recorder.record(
                        session_id=managed.session_id,
                        sim_time_s=end_sim,
                        caller="callback_dispatcher",
                        transport=transport,
                        event_type="late_receipt",
                        operation=phys_req.operation,
                        operation_id=op_id,
                        attempt_id=att_id,
                        client_request_id=req.client_request_id,
                        device_id=phys_req.target_device,
                        carrier_id=carrier_id,
                        accepted=True,
                        effective=True,
                        delivered=True,
                        fault_id=post_fault.fault_id,
                        fault_type="response_delay",
                        payload={"late_receipt": True, "delay_s": delay_s, "carrier_id": carrier_id, "to_slot": target_slot},
                        lifecycle=replace(flags, receipt_sent=True),
                    )
                self._persist_session_metadata(managed)
                resp = OperationResponse(
                    ok=False,
                    operation=phys_req.operation,
                    operation_id=op_id,
                    attempt_id=att_id,
                    session_id=managed.session_id,
                    client_request_id=req.client_request_id,
                    result={},
                    error=err,
                    lifecycle=flags,
                    sim_time_s=end_sim,
                    wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                    transport_delivered=False,
                )
                return self._finalize_response(managed, resp)

            managed.event_recorder.record(
                session_id=managed.session_id,
                sim_time_s=end_sim,
                caller=req.caller,
                transport=transport,
                event_type="operation_completed",
                operation=phys_req.operation,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=req.client_request_id,
                device_id=phys_req.target_device,
                carrier_id=carrier_id,
                accepted=True,
                effective=True,
                delivered=True,
                payload={"delay_s": delay_s, "carrier_id": carrier_id, "from_slot": from_slot, "to_slot": target_slot},
                lifecycle=flags,
            )
            self._persist_session_metadata(managed)
            return self._finalize_response(
                managed,
                replace(raw_resp, operation_id=op_id, attempt_id=att_id, sim_time_s=end_sim, lifecycle=flags),
            )

        if post_fault.fault_type == "duplicate_request":
            flags = raw_resp.lifecycle
            if is_mutating:
                self._store.upsert_operation(
                    session_id=managed.session_id,
                    operation_id=op_id,
                    attempt_id=att_id,
                    client_request_id=req.client_request_id,
                    operation=phys_req.operation,
                    target_device=phys_req.target_device,
                    params=phys_req.params,
                    lifecycle=flags,
                    ok=True,
                    result=raw_resp.result,
                    error=None,
                    sim_time_s=persisted_sim_t,
                    wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                    transport=transport,
                    caller=req.caller,
                    transport_delivered=True,
                )
            ev_fault = managed.event_recorder.record(
                session_id=managed.session_id,
                sim_time_s=end_sim,
                caller="fault_injector",
                transport=transport,
                event_type="fault_injected",
                operation=phys_req.operation,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=req.client_request_id,
                device_id=phys_req.target_device,
                carrier_id=carrier_id,
                accepted=True,
                effective=True,
                delivered=True,
                fault_id=post_fault.fault_id,
                fault_type="duplicate_request",
                payload={
                    "carrier_id": carrier_id,
                    "from_slot": from_slot,
                    "to_slot": target_slot,
                    "fault_params": deepcopy(post_fault.params),
                },
                lifecycle=flags,
            )
            managed.fault_injector.mark_triggered(
                post_fault.fault_id,
                event_seq=ev_fault.event_seq,
                sim_time_s=end_sim,
            )
            managed.event_recorder.record(
                session_id=managed.session_id,
                sim_time_s=end_sim,
                caller=req.caller,
                transport=transport,
                event_type="operation_completed",
                operation=phys_req.operation,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=req.client_request_id,
                device_id=phys_req.target_device,
                carrier_id=carrier_id,
                accepted=True,
                effective=True,
                delivered=True,
                payload={"carrier_id": carrier_id, "from_slot": from_slot, "to_slot": target_slot},
                lifecycle=flags,
            )

            deliver_dup = bool(post_fault.params.get("deliver_duplicate_notification", True))
            dup_count = max(2, int(post_fault.params.get("duplicate_count", 2)))
            if deliver_dup:
                self._record_notification(
                    managed,
                    notification_kind="operation_completed",
                    operation_id=op_id,
                    attempt_id=att_id,
                    operation=phys_req.operation,
                    client_request_id=req.client_request_id,
                    job_id=None,
                    target_device=phys_req.target_device,
                    lifecycle=flags,
                    result=raw_resp.result,
                    error=None,
                    sim_time_s=end_sim,
                    is_late=False,
                    is_duplicate=False,
                    attempt_number=1,
                    extra={"fault_id": post_fault.fault_id},
                )
                for attempt_idx in range(2, dup_count + 1):
                    self._record_notification(
                        managed,
                        notification_kind="duplicate_notification",
                        operation_id=op_id,
                        attempt_id=att_id,
                        operation=phys_req.operation,
                        client_request_id=req.client_request_id,
                        job_id=None,
                        target_device=phys_req.target_device,
                        lifecycle=flags,
                        result=raw_resp.result,
                        error=None,
                        sim_time_s=end_sim,
                        is_late=False,
                        is_duplicate=True,
                        attempt_number=attempt_idx,
                        extra={"fault_id": post_fault.fault_id},
                    )
                    managed.event_recorder.record(
                        session_id=managed.session_id,
                        sim_time_s=end_sim,
                        caller="callback_dispatcher",
                        transport=transport,
                        event_type="duplicate_notification",
                        operation=phys_req.operation,
                        operation_id=op_id,
                        attempt_id=att_id,
                        client_request_id=req.client_request_id,
                        device_id=phys_req.target_device,
                        carrier_id=carrier_id,
                        accepted=True,
                        effective=True,
                        delivered=True,
                        fault_id=post_fault.fault_id,
                        fault_type="duplicate_request",
                        payload={
                            "duplicate_notification": True,
                            "attempt_number": attempt_idx,
                            "carrier_id": carrier_id,
                            "to_slot": target_slot,
                        },
                        lifecycle=flags,
                    )
            self._persist_session_metadata(managed)
            return self._finalize_response(
                managed,
                replace(raw_resp, operation_id=op_id, attempt_id=att_id),
            )

        # uncertain_state
        cand_slots_raw = post_fault.params.get("candidate_slots")
        cand_slots: list[str] = []
        if isinstance(cand_slots_raw, (list, tuple)):
            cand_slots = [str(s) for s in cand_slots_raw if s]
        if not cand_slots:
            if from_slot:
                cand_slots.append(from_slot)
            if target_slot and target_slot not in cand_slots:
                cand_slots.append(target_slot)

        uncertain_info: dict[str, Any] = {}
        if carrier_id and cand_slots:
            uncertain_info = managed.session.mark_carrier_uncertain(
                carrier_id,
                cand_slots,
                reason=post_fault.fault_id,
            )
            managed.uncertain_carriers[carrier_id] = {
                "candidate_slots": list(cand_slots),
                "reason": post_fault.fault_id,
            }

        flags = LifecycleFlags(
            request_received=True,
            action_started=True,
            action_effective=True,
            action_completed=False,
            receipt_sent=True,
            client_confirmed=False,
        )
        if is_mutating:
            self._store.upsert_operation(
                session_id=managed.session_id,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=req.client_request_id,
                operation=phys_req.operation,
                target_device=phys_req.target_device,
                params=phys_req.params,
                lifecycle=flags,
                ok=False,
                result=uncertain_info,
                error=err,
                sim_time_s=persisted_sim_t,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport=transport,
                caller=req.caller,
                transport_delivered=True,
            )

        ev_fault = managed.event_recorder.record(
            session_id=managed.session_id,
            sim_time_s=end_sim,
            caller="fault_injector",
            transport=transport,
            event_type="fault_injected",
            operation=phys_req.operation,
            operation_id=op_id,
            attempt_id=att_id,
            client_request_id=req.client_request_id,
            device_id=phys_req.target_device,
            carrier_id=carrier_id,
            accepted=True,
            effective=True,
            delivered=True,
            fault_id=post_fault.fault_id,
            fault_type="uncertain_state",
            error_code="UNCERTAIN_STATE",
            payload={
                "carrier_id": carrier_id,
                "candidate_slots": list(cand_slots),
                "carrier_uncertain": True,
                "fault_params": deepcopy(post_fault.params),
            },
            lifecycle=flags,
        )
        managed.fault_injector.mark_triggered(
            post_fault.fault_id,
            event_seq=ev_fault.event_seq,
            sim_time_s=end_sim,
        )
        managed.event_recorder.record(
            session_id=managed.session_id,
            sim_time_s=end_sim,
            caller=req.caller,
            transport=transport,
            event_type="carrier_uncertain",
            operation=phys_req.operation,
            operation_id=op_id,
            attempt_id=att_id,
            client_request_id=req.client_request_id,
            device_id=phys_req.target_device,
            carrier_id=carrier_id,
            accepted=True,
            effective=True,
            delivered=True,
            fault_id=post_fault.fault_id,
            fault_type="uncertain_state",
            error_code="UNCERTAIN_STATE",
            payload={
                "carrier_id": carrier_id,
                "candidate_slots": list(cand_slots),
                "carrier_uncertain": True,
            },
            lifecycle=flags,
        )
        self._persist_session_metadata(managed)

        resp = OperationResponse(
            ok=False,
            operation=phys_req.operation,
            operation_id=op_id,
            attempt_id=att_id,
            session_id=managed.session_id,
            client_request_id=req.client_request_id,
            result=uncertain_info,
            error=replace(
                err,
                details={**err.details, "carrier_id": carrier_id, "candidate_slots": list(cand_slots)},
            ),
            lifecycle=flags,
            sim_time_s=end_sim,
            wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
            transport_delivered=True,
        )
        return self._finalize_response(managed, resp)

    # ------------------------------------------------------------------ job / time / transport controls

    def _query_job_locked(
        self,
        managed: _ManagedSession,
        job_id: str,
        *,
        operation_id: str,
        attempt_id: str,
        client_request_id: str | None,
        caller: str,
        transport: TransportKind,
        start_wall: float,
    ) -> OperationResponse:
        now_sim = managed.session.sim_time_s
        job = self._job_manager.query_job(managed.session_id, job_id)
        if job is None:
            err = OperationError(
                code="JOB_NOT_FOUND",
                message=f"Job {job_id!r} not found in session {managed.session_id!r}",
                http_status=404,
                retryable=False,
            )
            flags = LifecycleFlags(request_received=True, receipt_sent=True)
            managed.event_recorder.record(
                session_id=managed.session_id,
                sim_time_s=now_sim,
                caller=caller,
                transport=transport,
                event_type="job_queried",
                operation="query_job",
                operation_id=operation_id,
                attempt_id=attempt_id,
                client_request_id=client_request_id,
                job_id=job_id,
                accepted=True,
                effective=False,
                delivered=True,
                error_code="JOB_NOT_FOUND",
                payload={"found": False},
                lifecycle=flags,
            )
            resp = OperationResponse(
                ok=False,
                operation="query_job",
                operation_id=operation_id,
                attempt_id=attempt_id,
                session_id=managed.session_id,
                client_request_id=client_request_id,
                job_id=job_id,
                error=err,
                lifecycle=flags,
                sim_time_s=now_sim,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport_delivered=True,
            )
            return self._finalize_response(managed, resp)

        managed.event_recorder.record(
            session_id=managed.session_id,
            sim_time_s=now_sim,
            caller=caller,
            transport=transport,
            event_type="job_queried",
            operation="query_job",
            operation_id=operation_id,
            attempt_id=attempt_id,
            client_request_id=client_request_id,
            job_id=job.job_id,
            device_id=job.target_device,
            carrier_id=_extract_carrier_id(job.params),
            accepted=True,
            effective=job.lifecycle.action_effective,
            delivered=True,
            client_confirmed=job.lifecycle.client_confirmed,
            payload={"status": job.status, "recovered_from_restart": job.recovered_from_restart},
            lifecycle=job.lifecycle,
        )
        return self._build_job_response(
            managed,
            job,
            operation="query_job",
            operation_id=operation_id,
            attempt_id=attempt_id,
            client_request_id=client_request_id,
            start_wall=start_wall,
            ok=True,
        )

    def _cancel_job_locked(
        self,
        managed: _ManagedSession,
        job_id: str,
        *,
        operation_id: str,
        attempt_id: str,
        client_request_id: str | None,
        caller: str,
        transport: TransportKind,
        start_wall: float,
    ) -> OperationResponse:
        now_sim = managed.session.sim_time_s
        try:
            job = self._job_manager.cancel_job(managed.session, job_id)
        except KeyError:
            err = OperationError(
                code="JOB_NOT_FOUND",
                message=f"Job {job_id!r} not found in session {managed.session_id!r}",
                http_status=404,
                retryable=False,
            )
            resp = OperationResponse(
                ok=False,
                operation="cancel_job",
                operation_id=operation_id,
                attempt_id=attempt_id,
                session_id=managed.session_id,
                client_request_id=client_request_id,
                job_id=job_id,
                error=err,
                lifecycle=LifecycleFlags(request_received=True, receipt_sent=True),
                sim_time_s=now_sim,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport_delivered=True,
            )
            return self._finalize_response(managed, resp)

        rejected = bool(job.lifecycle.action_effective and job.status != "cancelled")
        if rejected:
            # This is the response to the cancellation, not the earlier job's
            # completion receipt. Keep the original error on the host job.
            err = OperationError(
                code="COMMAND_REJECTED",
                message="Cannot cancel job after physical action has already taken effect",
                http_status=409,
                retryable=False,
                details={"action_effective": True, "rollback_performed": False},
            )
            resp = OperationResponse(
                ok=False,
                operation="cancel_job",
                operation_id=operation_id,
                attempt_id=attempt_id,
                session_id=managed.session_id,
                client_request_id=client_request_id,
                job_id=job.job_id,
                result=job.to_dict(),
                error=err,
                lifecycle=job.lifecycle,
                sim_time_s=managed.session.sim_time_s,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport_delivered=True,
            )
            return self._finalize_response(managed, resp)

        self._persist_session_metadata(managed)
        return self._build_job_response(
            managed,
            job,
            operation="cancel_job",
            operation_id=operation_id,
            attempt_id=attempt_id,
            client_request_id=client_request_id,
            start_wall=start_wall,
            ok=True,
        )

    def _wait_job_locked(
        self,
        managed: _ManagedSession,
        job_id: str,
        *,
        timeout_s: float | None,
        operation_id: str,
        attempt_id: str,
        client_request_id: str | None,
        caller: str,
        transport: TransportKind,
        start_wall: float,
    ) -> OperationResponse:
        now_sim = managed.session.sim_time_s
        try:
            # A new wait on an already completed job observes its state. If the
            # job settles during this wait, honor the original delivery outcome.
            previous = self._job_manager.query_job(managed.session_id, job_id)
            job = self._job_manager.wait_job(managed.session, job_id, timeout_s=timeout_s)
        except KeyError:
            err = OperationError(
                code="JOB_NOT_FOUND",
                message=f"Job {job_id!r} not found in session {managed.session_id!r}",
                http_status=404,
                retryable=False,
            )
            resp = OperationResponse(
                ok=False,
                operation="wait_job",
                operation_id=operation_id,
                attempt_id=attempt_id,
                session_id=managed.session_id,
                client_request_id=client_request_id,
                job_id=job_id,
                error=err,
                lifecycle=LifecycleFlags(request_received=True, receipt_sent=True),
                sim_time_s=now_sim,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport_delivered=True,
            )
            return self._finalize_response(managed, resp)

        # A wait can advance other jobs to completion as well as the job
        # requested by the client. Preserve fault evidence for every settlement.
        completed = self._job_manager.list_jobs(managed.session_id)
        pending_faults = managed.job_completion_faults
        settled = self._apply_post_settlement_faults(
            managed, tuple(candidate for candidate in completed if candidate.job_id in pending_faults)
        )
        job = next((candidate for candidate in settled if candidate.job_id == job_id), job)
        previously_completed = (
            previous is not None and previous.status == "completed"
            and job.error is not None and job.error.code == "RECEIPT_LOST"
        )
        self._persist_session_metadata(managed)
        return self._build_job_response(
            managed,
            job,
            operation="wait_job",
            operation_id=operation_id,
            attempt_id=attempt_id,
            client_request_id=client_request_id,
            start_wall=start_wall,
            ok=True if previously_completed else None,
        )

    def _confirm_receipt_locked(
        self,
        managed: _ManagedSession,
        target_operation_id: str,
        *,
        req_op_id: str,
        attempt_id: str,
        client_request_id: str | None,
        transport: TransportKind,
        start_wall: float,
    ) -> OperationResponse:
        operation = self._store.get_operation(managed.session_id, target_operation_id)
        if operation is not None and operation.lifecycle.receipt_sent:
            res = self._job_manager.confirm_receipt(managed.session_id, target_operation_id)
        else:
            # A guessed operation ID cannot confirm that a dropped request
            # reached the service or that a dropped receipt followed execution.
            res = {"ok": False}
        now_sim = managed.session.sim_time_s
        if not res.get("ok"):
            err_raw = res.get("error")
            err = (
                OperationError.from_dict(err_raw)
                if isinstance(err_raw, dict)
                else OperationError(code="JOB_NOT_FOUND", message=f"Operation {target_operation_id!r} not found", http_status=404)
            )
            resp = OperationResponse(
                ok=False,
                operation="confirm_receipt",
                operation_id=req_op_id,
                attempt_id=attempt_id,
                session_id=managed.session_id,
                client_request_id=client_request_id,
                error=err,
                lifecycle=LifecycleFlags(request_received=True, receipt_sent=True),
                sim_time_s=0.0,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport_delivered=True,
            )
            return self._finalize_response(managed, resp)

        flags = LifecycleFlags.from_dict(res.get("lifecycle"))
        resp = OperationResponse(
            ok=True,
            operation="confirm_receipt",
            operation_id=target_operation_id,
            attempt_id=attempt_id,
            session_id=managed.session_id,
            client_request_id=client_request_id,
            job_id=res.get("job_id"),
            result=dict(res),
            lifecycle=flags,
            sim_time_s=now_sim,
            wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
            transport_delivered=True,
        )
        return self._finalize_response(managed, resp)

    def _advance_time_locked(
        self,
        managed: _ManagedSession,
        duration_s: float,
        *,
        operation_id: str,
        attempt_id: str,
        client_request_id: str | None,
        transport: TransportKind,
        start_wall: float,
    ) -> OperationResponse:
        if isinstance(duration_s, bool) or not isinstance(duration_s, (int, float)) or not isfinite(duration_s) or duration_s < 0.0:
            err = OperationError(
                code="INVALID_ARGUMENT",
                message=f"duration_s must be finite and >= 0, got {duration_s!r}",
                http_status=400,
                retryable=False,
            )
            resp = OperationResponse(
                ok=False,
                operation="advance_time",
                operation_id=operation_id,
                attempt_id=attempt_id,
                session_id=managed.session_id,
                client_request_id=client_request_id,
                error=err,
                lifecycle=LifecycleFlags(request_received=True, receipt_sent=True),
                sim_time_s=managed.session.sim_time_s,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport_delivered=True,
            )
            return self._finalize_response(managed, resp)

        settled_raw = self._job_manager.advance_and_settle(managed.session, float(duration_s))
        settled = self._apply_post_settlement_faults(managed, settled_raw)
        now_sim = managed.session.sim_time_s
        managed.time_manager.sync_sim_time(now_sim)
        self._persist_session_metadata(managed)

        managed.event_recorder.record(
            session_id=managed.session_id,
            sim_time_s=now_sim,
            caller="system",
            transport=transport,
            event_type="time_advanced",
            operation="advance_time",
            operation_id=operation_id,
            attempt_id=attempt_id,
            client_request_id=client_request_id,
            accepted=True,
            effective=True,
            delivered=True,
            payload={
                "advanced_s": float(duration_s),
                "sim_time_s": now_sim,
                "settled_job_ids": [j.job_id for j in settled],
            },
        )
        flags = LifecycleFlags(
            request_received=True,
            action_started=True,
            action_effective=True,
            action_completed=True,
            receipt_sent=True,
        )
        resp = OperationResponse(
            ok=True,
            operation="advance_time",
            operation_id=operation_id,
            attempt_id=attempt_id,
            session_id=managed.session_id,
            client_request_id=client_request_id,
            result={
                "time_s": now_sim,
                "advanced_s": float(duration_s),
                "settled_jobs": [j.to_dict() for j in settled],
            },
            lifecycle=flags,
            sim_time_s=now_sim,
            wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
            transport_delivered=True,
        )
        return self._finalize_response(managed, resp)

    # ------------------------------------------------------------------ direct engine APIs

    def query_job(self, session_id: str, job_id: str, *, transport: TransportKind = "python") -> OperationResponse:
        start_wall = time.perf_counter()
        managed = self._get_managed(session_id)
        with managed.lock:
            managed.active_transport = transport
            op_id, att_id = self._next_op_and_attempt(
                managed,
                OperationRequest(operation="query_job", session_id=session_id, transport=transport),
            )
            return self._query_job_locked(
                managed,
                job_id,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=None,
                caller="scheduler",
                transport=transport,
                start_wall=start_wall,
            )

    def list_jobs(self, session_id: str) -> tuple[JobRecord, ...]:
        managed = self._get_managed(session_id)
        with managed.lock:
            return self._job_manager.list_jobs(session_id)

    def cancel_job(self, session_id: str, job_id: str, *, transport: TransportKind = "python") -> OperationResponse:
        start_wall = time.perf_counter()
        managed = self._get_managed(session_id)
        with managed.lock:
            managed.active_transport = transport
            op_id, att_id = self._next_op_and_attempt(
                managed,
                OperationRequest(operation="cancel_job", session_id=session_id, transport=transport),
            )
            return self._cancel_job_locked(
                managed,
                job_id,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=None,
                caller="scheduler",
                transport=transport,
                start_wall=start_wall,
            )

    def confirm_receipt(
        self,
        session_id: str,
        operation_id: str,
        *,
        transport: TransportKind = "python",
    ) -> OperationResponse:
        start_wall = time.perf_counter()
        managed = self._get_managed(session_id)
        with managed.lock:
            managed.active_transport = transport
            req_op_id, att_id = self._next_op_and_attempt(
                managed,
                OperationRequest(operation="confirm_receipt", session_id=session_id, transport=transport),
            )
            return self._confirm_receipt_locked(
                managed,
                operation_id,
                req_op_id=req_op_id,
                attempt_id=att_id,
                client_request_id=None,
                transport=transport,
                start_wall=start_wall,
            )

    def advance_time(
        self,
        session_id: str,
        duration_s: float,
        *,
        transport: TransportKind = "python",
    ) -> OperationResponse:
        start_wall = time.perf_counter()
        managed = self._get_managed(session_id)
        with managed.lock:
            managed.active_transport = transport
            op_id, att_id = self._next_op_and_attempt(
                managed,
                OperationRequest(operation="advance_time", session_id=session_id, transport=transport),
            )
            return self._advance_time_locked(
                managed,
                duration_s,
                operation_id=op_id,
                attempt_id=att_id,
                client_request_id=None,
                transport=transport,
                start_wall=start_wall,
            )

    def disconnect(self, session_id: str, *, transport: TransportKind = "python") -> dict[str, Any]:
        managed = self._get_managed(session_id)
        with managed.lock:
            managed.active_transport = transport
            managed.disconnected = True
            res = self._job_manager.mark_disconnected(session_id)
            self._persist_session_metadata(managed)
            return res

    def reconnect(self, session_id: str, *, transport: TransportKind = "python") -> dict[str, Any]:
        managed = self._get_managed(session_id)
        with managed.lock:
            managed.active_transport = transport
            managed.disconnected = False
            res = self._job_manager.mark_reconnected(session_id, flush_pending=True)
            # Also capture any flushed notifications into managed.notifications (deduplicated by callback_id).
            existing_cb_ids = {
                n.get("callback_id") for n in managed.notifications if n.get("callback_id") is not None
            }
            for item in res.get("undelivered_notifications", ()):
                cb_id = item.get("callback_id")
                if cb_id is None or cb_id not in existing_cb_ids:
                    managed.notifications.append(dict(item))
                    if cb_id is not None:
                        existing_cb_ids.add(cb_id)
            self._persist_session_metadata(managed)
            return res

    def drain_notifications(self, session_id: str, *, drain: bool = True) -> list[dict[str, Any]]:
        managed = self._get_managed(session_id)
        with managed.lock:
            items = [dict(n) for n in managed.notifications]
            if drain:
                managed.notifications.clear()
            return items

    def public_snapshot(self, session_id: str) -> dict[str, Any]:
        managed = self._get_managed(session_id)
        with managed.lock:
            snap = managed.session.public_snapshot()
            carrier_slots: dict[str, str | None] = {}
            uncertain_list: list[str] = []
            raw_carriers = snap.get("carriers")
            if isinstance(raw_carriers, Mapping):
                for cid, info in raw_carriers.items():
                    cid_str = str(cid)
                    if isinstance(info, Mapping):
                        port_val = info.get("port")
                        slot_val = info.get("slot")
                        if isinstance(port_val, str) and port_val:
                            carrier_slots[cid_str] = port_val
                        elif isinstance(slot_val, (list, tuple)) and len(slot_val) == 2:
                            carrier_slots[cid_str] = f"{slot_val[0]}.{slot_val[1]}"
                        elif isinstance(slot_val, str) and slot_val:
                            carrier_slots[cid_str] = slot_val
                        else:
                            carrier_slots[cid_str] = None
                        if info.get("confirmed") is False or cid_str in managed.uncertain_carriers:
                            uncertain_list.append(cid_str)
            snap["carrier_slots"] = carrier_slots
            snap["sim_time_s"] = float(snap.get("time_s", managed.session.sim_time_s))
            if uncertain_list:
                snap["uncertain_carriers"] = sorted(set(uncertain_list))
            return snap

    def fault_evidence(self, session_id: str) -> tuple[FaultTriggerEvidence, ...]:
        managed = self._get_managed(session_id)
        with managed.lock:
            return managed.fault_injector.evidence()

    def events(self, session_id: str) -> tuple[ValidationEvent, ...]:
        managed = self._get_managed(session_id)
        with managed.lock:
            return managed.event_recorder.events()

    def session_metadata(self, session_id: str) -> dict[str, Any]:
        managed = self._get_managed(session_id)
        with managed.lock:
            persisted = self._store.get_session(session_id)
            read_op = managed.adapter.mapper.to_customer_operation("read_state")
            read_dev_param = "equipment_id"
            for op_map in managed.adapter.config.operations:
                if op_map.customer_op == read_op:
                    for p in op_map.params:
                        if p.canonical_name == "device":
                            read_dev_param = p.customer_name
                            break
                    break
            return {
                "session_id": managed.session_id,
                "run_id": managed.run_id,
                "case_id": managed.case_id,
                "seed": managed.scenario.seed if managed.scenario is not None else (persisted.seed if persisted else 0),
                "parameter_snapshot_digest": managed.session.parameter_snapshot_digest,
                "sim_time_s": managed.session.sim_time_s,
                "restart_count": persisted.restart_count if persisted is not None else 0,
                "disconnected": managed.disconnected,
                "closed": managed.closed,
                "adapter_name": managed.adapter.adapter_name,
                "adapter_config_digest": managed.adapter.config_digest,
                "idempotency_mode": managed.adapter.config.idempotency.mode,
                "time_mode": self._config.time_mode,
                "transport": managed.active_transport,
                "read_state_customer_op": read_op,
                "read_state_device_param": read_dev_param,
            }

    def export_native_action_log(self, session_id: str, path: Path | str) -> Path:
        managed = self._get_managed(session_id)
        with managed.lock:
            return managed.session.export_native_action_log(path)


class PythonValidateDriver(ValidateDriverProtocol):
    """In-process Python Validate driver backed directly by ValidateRuntimeEngine."""

    def __init__(
        self,
        *,
        engine: ValidateRuntimeEngine | None = None,
        session_id: str | None = None,
        config: ServerConfig | None = None,
        adapter: BaseCustomerAdapter | None = None,
        scenario: ScenarioSpec | Mapping[str, Any] | None = None,
        case_id: str | None = None,
        suite_path: Path | str | None = None,
        workcell: WorkcellSpec | Mapping[str, Any] | None = None,
        initial_slots: Mapping[str, str] | None = None,
        seed: int | None = None,
        run_id: str | None = None,
        state_dir: Path | str | None = None,
        owns_engine: bool | None = None,
    ) -> None:
        if engine is None:
            eff_config = config or ServerConfig(state_dir=str(state_dir) if state_dir is not None else None)
            if state_dir is not None and config is not None and config.state_dir is None:
                eff_config = replace(config, state_dir=str(state_dir))
            self._engine = ValidateRuntimeEngine(eff_config, adapter=adapter)
            self._owns_engine = True if owns_engine is None else bool(owns_engine)
        else:
            self._engine = engine
            self._owns_engine = False if owns_engine is None else bool(owns_engine)

        if session_id is not None and self._engine.has_session(session_id):
            self._session_id = session_id
        else:
            meta = self._engine.create_session(
                scenario=scenario,
                case_id=case_id,
                suite_path=suite_path,
                workcell=workcell,
                session_id=session_id,
                initial_slots=initial_slots,
                seed=seed,
                run_id=run_id,
                transport="python",
                adapter=adapter,
            )
            self._session_id = str(meta["session_id"])

        self._closed = False

    def __enter__(self) -> PythonValidateDriver:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @property
    def transport(self) -> TransportKind:
        return "python"

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def engine(self) -> ValidateRuntimeEngine:
        return self._engine

    def call(
        self,
        customer_op: str,
        customer_payload: Mapping[str, Any] | None = None,
        *,
        client_request_id: str | None = None,
        async_mode: bool | None = None,
        timeout_s: float | None = None,
        callback_url: str | None = None,
    ) -> OperationResponse:
        response = self._engine.execute_customer_op(
            self._session_id,
            customer_op,
            customer_payload,
            client_request_id=client_request_id,
            async_mode=async_mode,
            timeout_s=timeout_s,
            callback_url=callback_url,
            transport="python",
        )
        return self._engine.customer_response(self._session_id, response)

    def query_job(self, job_id: str) -> OperationResponse:
        response = self._engine.query_job(self._session_id, job_id, transport="python")
        return self._engine.customer_response(self._session_id, response)

    def cancel_job(self, job_id: str) -> OperationResponse:
        response = self._engine.cancel_job(self._session_id, job_id, transport="python")
        return self._engine.customer_response(self._session_id, response)

    def confirm_receipt(self, operation_id: str) -> OperationResponse:
        response = self._engine.confirm_receipt(self._session_id, operation_id, transport="python")
        return self._engine.customer_response(self._session_id, response)

    def read_state(self, customer_device: str | None = None) -> OperationResponse:
        meta = self._engine.session_metadata(self._session_id)
        read_op = str(meta.get("read_state_customer_op", "get_state"))
        dev_param = str(meta.get("read_state_device_param", "equipment_id"))
        payload: dict[str, Any] = {}
        if customer_device is not None:
            payload[dev_param] = customer_device
        return self.call(read_op, payload)

    def advance_time(self, duration_s: float) -> OperationResponse:
        response = self._engine.advance_time(self._session_id, duration_s, transport="python")
        return self._engine.customer_response(self._session_id, response)

    def disconnect(self) -> None:
        self._engine.disconnect(self._session_id, transport="python")

    def reconnect(self) -> None:
        self._engine.reconnect(self._session_id, transport="python")

    def trigger_service_restart(self) -> dict[str, Any]:
        return self._engine.restart_session(self._session_id, transport="python")

    def drain_notifications(self) -> list[dict[str, Any]]:
        return [customer_notification(note) for note in self._engine.drain_notifications(self._session_id)]

    def public_snapshot(self) -> dict[str, Any]:
        return self._engine.public_snapshot(self._session_id)

    def fault_evidence(self) -> tuple[FaultTriggerEvidence, ...]:
        return self._engine.fault_evidence(self._session_id)

    def events(self) -> tuple[ValidationEvent, ...]:
        return self._engine.events(self._session_id)

    def session_metadata(self) -> dict[str, Any]:
        return self._engine.session_metadata(self._session_id)

    def export_native_action_log(self, path: Path | str) -> Path:
        return self._engine.export_native_action_log(self._session_id, path)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._engine.close_session(self._session_id)
        finally:
            if self._owns_engine:
                self._engine.close()


__all__ = [
    "PersistedEventRecorder",
    "PythonValidateDriver",
    "ValidateRuntimeEngine",
]
