"""Comprehensive tests for LabDojo Validate async jobs, persistence, time, and restart recovery.

Run with:
    python3 -B -m labdojo.tests.validate_validate_async_recovery
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any
import unittest

from labdojo.validate.contract import (
    FaultRule,
    FaultTriggerEvidence,
    IdempotencyPolicy,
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
from labdojo.validate.jobs import AsyncJobManager
from labdojo.validate.persistence import SQLiteValidateStore
from labdojo.validate.protocols import (
    AsyncJobManagerProtocol,
    EventRecorderProtocol,
    FaultInjectorProtocol,
    ValidateSessionProtocol,
)
from labdojo.validate.recovery import ServiceRecoveryManager
from labdojo.validate.time_manager import TimeManager


# ---------------------------------------------------------------------------
# Protocol-compliant lightweight in-memory test doubles
# ---------------------------------------------------------------------------


class InMemoryEventRecorder:
    """Lightweight EventRecorderProtocol double for testing."""

    def __init__(self, run_id: str = "run-test", case_id: str = "case-test") -> None:
        self._run_id = run_id
        self._case_id = case_id
        self._events: list[ValidationEvent] = []
        self._lock = threading.RLock()
        self._start = time.monotonic()

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def case_id(self) -> str:
        return self._case_id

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
        with self._lock:
            seq = len(self._events) + 1
            ev = ValidationEvent(
                run_id=self._run_id,
                case_id=self._case_id,
                session_id=session_id,
                event_seq=seq,
                sim_time_s=float(sim_time_s),
                wall_time_s=max(0.0, time.monotonic() - self._start),
                caller=caller,
                transport=transport,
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
                payload=dict(payload or {}),
            )
            self._events.append(ev)
            return ev

    def events(self) -> tuple[ValidationEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def digest(self) -> str:
        return canonical_sha256([ev.to_dict() for ev in self.events()])

    def write_jsonl(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(ev.to_dict(), sort_keys=True) for ev in self.events()]
        path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        return path


class InMemoryFaultInjector:
    """Lightweight deterministic FaultInjectorProtocol double with export/restore state."""

    _PRE_TYPES = frozenset({"device_busy", "position_occupied", "device_offline", "request_lost"})
    _POST_TYPES = frozenset({"receipt_lost", "response_delay", "uncertain_state"})

    def __init__(self, rules: Sequence[FaultRule] = ()) -> None:
        self._rules: dict[str, FaultRule] = {r.fault_id: r for r in rules}
        self._call_counts: dict[str, int] = {r.fault_id: 0 for r in rules}
        self._trigger_counts: dict[str, int] = {r.fault_id: 0 for r in rules}
        self._trigger_seqs: dict[str, list[int]] = {r.fault_id: [] for r in rules}
        self._trigger_times: dict[str, list[float]] = {r.fault_id: [] for r in rules}
        self._lock = threading.RLock()

    def _match(self, request: OperationRequest, *, allowed_types: frozenset[str], sim_time_s: float) -> FaultRule | None:
        with self._lock:
            for rule in self._rules.values():
                if rule.fault_type not in allowed_types:
                    continue
                if self._trigger_counts[rule.fault_id] >= rule.max_triggers:
                    continue
                if rule.target_op is not None and rule.target_op != request.operation:
                    continue
                if rule.target_device is not None and rule.target_device != request.target_device:
                    continue
                if rule.target_carrier is not None and rule.target_carrier != request.params.get("carrier_id"):
                    continue
                if rule.trigger_at_sim_time_s is not None and sim_time_s < rule.trigger_at_sim_time_s:
                    continue
                self._call_counts[rule.fault_id] += 1
                if rule.trigger_on_call is None or self._call_counts[rule.fault_id] == rule.trigger_on_call:
                    return rule
            return None

    def match_pre_execution(self, request: OperationRequest, *, sim_time_s: float) -> FaultRule | None:
        return self._match(request, allowed_types=self._PRE_TYPES, sim_time_s=sim_time_s)

    def match_post_execution(self, request: OperationRequest, *, sim_time_s: float) -> FaultRule | None:
        return self._match(request, allowed_types=self._POST_TYPES, sim_time_s=sim_time_s)

    def mark_triggered(self, fault_id: str, *, event_seq: int, sim_time_s: float) -> None:
        with self._lock:
            self._trigger_counts[fault_id] = self._trigger_counts.get(fault_id, 0) + 1
            self._trigger_seqs.setdefault(fault_id, []).append(int(event_seq))
            self._trigger_times.setdefault(fault_id, []).append(float(sim_time_s))

    def evidence(self) -> tuple[FaultTriggerEvidence, ...]:
        with self._lock:
            return tuple(
                FaultTriggerEvidence(
                    fault_id=r.fault_id,
                    fault_type=r.fault_type,
                    required=r.required,
                    triggered_count=self._trigger_counts.get(r.fault_id, 0),
                    trigger_event_seqs=tuple(self._trigger_seqs.get(r.fault_id, ())),
                    trigger_sim_times_s=tuple(self._trigger_times.get(r.fault_id, ())),
                )
                for r in self._rules.values()
            )

    def export_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "call_counts": dict(self._call_counts),
                "trigger_counts": dict(self._trigger_counts),
                "trigger_seqs": {k: list(v) for k, v in self._trigger_seqs.items()},
                "trigger_times": {k: list(v) for k, v in self._trigger_times.items()},
            }

    def restore_state(self, state: Mapping[str, Any]) -> None:
        with self._lock:
            self._call_counts = {str(k): int(v) for k, v in dict(state.get("call_counts", {})).items()}
            self._trigger_counts = {str(k): int(v) for k, v in dict(state.get("trigger_counts", {})).items()}
            self._trigger_seqs = {str(k): [int(x) for x in v] for k, v in dict(state.get("trigger_seqs", {})).items()}
            self._trigger_times = {
                str(k): [float(x) for x in v] for k, v in dict(state.get("trigger_times", {})).items()
            }


class InMemoryValidateSession:
    """Protocol-compliant lightweight in-memory ValidateSessionProtocol stub."""

    def __init__(
        self,
        session_id: str,
        *,
        initial_slots: Mapping[str, str] | None = None,
        execute_hook: Any | None = None,
    ) -> None:
        self._session_id = session_id
        self._sim_time_s = 0.0
        self._carrier_slots: dict[str, str] = dict(initial_slots or {})
        self._uncertain_carriers: dict[str, dict[str, Any]] = {}
        self._executed_operations: list[dict[str, Any]] = []
        self._op_execution_counts: dict[str, int] = {}
        self._closed = False
        self._lock = threading.RLock()
        self._execute_hook = execute_hook
        self._parameter_snapshot = {"session_id": session_id, "cell": "stub_three_device_cell"}
        self._parameter_snapshot_digest = canonical_sha256(self._parameter_snapshot)

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def sim_time_s(self) -> float:
        with self._lock:
            return self._sim_time_s

    @property
    def parameter_snapshot(self) -> dict[str, Any]:
        return dict(self._parameter_snapshot)

    @property
    def parameter_snapshot_digest(self) -> str:
        return self._parameter_snapshot_digest

    @property
    def executed_operations(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._executed_operations)

    @property
    def op_execution_counts(self) -> dict[str, int]:
        with self._lock:
            return dict(self._op_execution_counts)

    def public_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "session_id": self._session_id,
                "sim_time_s": self._sim_time_s,
                "carrier_slots": dict(self._carrier_slots),
                "uncertain_carriers": dict(self._uncertain_carriers),
                "executed_count": len(self._executed_operations),
            }

    def execute_operation(
        self,
        request: OperationRequest,
        *,
        use_native_cli_request_id: bool = False,
    ) -> OperationResponse:
        if self._execute_hook is not None:
            self._execute_hook(self, request)
        with self._lock:
            if self._closed:
                return OperationResponse(
                    ok=False,
                    operation=request.operation,
                    operation_id=request.operation_id or "op-closed",
                    attempt_id=request.attempt_id or "att-closed",
                    session_id=self._session_id,
                    error=OperationError(code="SESSION_CLOSED", message="Session is closed"),
                    lifecycle=LifecycleFlags(request_received=True, receipt_sent=True),
                    sim_time_s=self._sim_time_s,
                )

            op_id = request.operation_id or f"op-{len(self._executed_operations) + 1}"
            att_id = request.attempt_id or f"att-{len(self._executed_operations) + 1}"
            self._executed_operations.append(
                {
                    "operation": request.operation,
                    "operation_id": op_id,
                    "params": dict(request.params),
                    "sim_time_s": self._sim_time_s,
                    "caller": request.caller,
                    "use_native_cli_request_id": use_native_cli_request_id,
                }
            )
            self._op_execution_counts[op_id] = self._op_execution_counts.get(op_id, 0) + 1

            if request.operation == "move_carrier":
                carrier_id = str(request.params["carrier_id"])
                to_slot = str(request.params["to_slot"])
                if request.params.get("force_fail"):
                    return OperationResponse(
                        ok=False,
                        operation=request.operation,
                        operation_id=op_id,
                        attempt_id=att_id,
                        session_id=self._session_id,
                        error=OperationError(code="POSITION_OCCUPIED", message=f"Slot {to_slot} occupied"),
                        lifecycle=LifecycleFlags(request_received=True, action_started=True, receipt_sent=True),
                        sim_time_s=self._sim_time_s,
                    )
                prev_slot = self._carrier_slots.get(carrier_id)
                self._carrier_slots[carrier_id] = to_slot
                self._uncertain_carriers.pop(carrier_id, None)
                return OperationResponse(
                    ok=True,
                    operation=request.operation,
                    operation_id=op_id,
                    attempt_id=att_id,
                    session_id=self._session_id,
                    result={"carrier_id": carrier_id, "from_slot": prev_slot, "to_slot": to_slot},
                    lifecycle=LifecycleFlags(
                        request_received=True,
                        action_started=True,
                        action_effective=True,
                        action_completed=True,
                        receipt_sent=True,
                    ),
                    sim_time_s=self._sim_time_s,
                )

            return OperationResponse(
                ok=True,
                operation=request.operation,
                operation_id=op_id,
                attempt_id=att_id,
                session_id=self._session_id,
                result={"echo_params": dict(request.params)},
                lifecycle=LifecycleFlags(
                    request_received=True,
                    action_started=True,
                    action_effective=True,
                    action_completed=True,
                    receipt_sent=True,
                ),
                sim_time_s=self._sim_time_s,
            )

    def mark_carrier_uncertain(
        self,
        carrier_id: str,
        candidate_slots: Sequence[str],
        *,
        reason: str = "injected_uncertain_state",
    ) -> dict[str, Any]:
        with self._lock:
            entry = {
                "carrier_id": carrier_id,
                "candidate_slots": list(candidate_slots),
                "reason": reason,
                "sim_time_s": self._sim_time_s,
            }
            self._uncertain_carriers[carrier_id] = entry
            return entry

    def advance_time(self, duration_s: float) -> float:
        with self._lock:
            self._sim_time_s += float(duration_s)
            return self._sim_time_s

    def export_native_action_log(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.executed_operations, indent=2), encoding="utf-8")
        return path

    def close(self) -> None:
        with self._lock:
            self._closed = True


# ---------------------------------------------------------------------------
# Local HTTP Webhook Server Helper
# ---------------------------------------------------------------------------


class _LocalWebhookCapture:
    """Ephemeral localhost HTTP server capturing webhook POST JSON payloads."""

    def __init__(self, *, status_code: int = 200) -> None:
        self.received: list[dict[str, Any]] = []
        self.status_code = status_code
        self._lock = threading.Lock()
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                with parent._lock:
                    parent.received.append(data)
                    code = parent.status_code
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"received":true}')

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/webhook"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# Test Suite
# ---------------------------------------------------------------------------


class TestValidateAsyncAndRecovery(unittest.TestCase):
    def test_protocol_conformance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteValidateStore(tmp)
            try:
                jm = AsyncJobManager(store=store)
                sess = InMemoryValidateSession("sess-proto")
                rec = InMemoryEventRecorder()
                fi = InMemoryFaultInjector()
                self.assertIsInstance(jm, AsyncJobManagerProtocol)
                self.assertIsInstance(sess, ValidateSessionProtocol)
                self.assertIsInstance(rec, EventRecorderProtocol)
                self.assertIsInstance(fi, FaultInjectorProtocol)
            finally:
                store.close()

    def test_time_manager_fast_sim_scaled_wall_and_timeout(self) -> None:
        # 1. fast_sim: zero sleeps, deterministic sim_time_s
        sleeps: list[float] = []
        fake_now = [100.0]
        tm_fast = TimeManager(
            mode="fast_sim",
            initial_sim_time_s=1.0,
            monotonic_fn=lambda: fake_now[0],
            sleep_fn=lambda s: sleeps.append(s),
        )
        snap = tm_fast.advance_with_metrics(12.5)
        self.assertAlmostEqual(snap.sim_time_s, 13.5)
        self.assertEqual(snap.wall_delay_applied_ms, 0.0)
        self.assertEqual(sleeps, [])
        fake_now[0] += 0.025
        self.assertAlmostEqual(tm_fast.wall_time_ms, 25.0, places=3)

        # 2. scaled_wall: bounded real delay clamped at max_wall_delay_ms
        scaled_sleeps: list[float] = []
        tm_scaled = TimeManager(
            mode="scaled_wall",
            wall_scale=0.02,
            max_wall_delay_ms=15.0,
            sleep_fn=lambda s: scaled_sleeps.append(s),
        )
        snap1 = tm_scaled.advance_with_metrics(0.5)  # 0.5 * 1000 * 0.02 = 10ms <= 15ms
        self.assertAlmostEqual(snap1.sim_time_s, 0.5)
        self.assertAlmostEqual(snap1.wall_delay_applied_ms, 10.0)
        snap2 = tm_scaled.advance_with_metrics(10.0)  # 200ms clamped to 15ms
        self.assertAlmostEqual(snap2.sim_time_s, 10.5)
        self.assertAlmostEqual(snap2.wall_delay_applied_ms, 15.0)
        self.assertEqual(len(scaled_sleeps), 2)
        self.assertAlmostEqual(tm_scaled.total_wall_delay_ms, 25.0)

        # 3. Real wall sleep sanity in scaled_wall (small bounded delay)
        tm_real = TimeManager(mode="scaled_wall", wall_scale=0.01, max_wall_delay_ms=10.0)
        t0 = time.monotonic()
        tm_real.advance(2.0)  # clamped to 10ms
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertGreaterEqual(elapsed_ms, 5.0)
        self.assertLess(elapsed_ms, 500.0)

        # 4. Client timeout judgment (sim-time and wall-time)
        self.assertFalse(tm_fast.is_client_timed_out(started_sim_time_s=10.0, timeout_s=5.0))
        self.assertAlmostEqual(tm_fast.remaining_timeout_s(started_sim_time_s=10.0, timeout_s=5.0) or 0.0, 1.5)
        tm_fast.advance(1.5)
        self.assertTrue(tm_fast.is_client_timed_out(started_sim_time_s=10.0, timeout_s=5.0))
        self.assertTrue(
            tm_fast.is_client_timed_out(
                started_sim_time_s=15.0,
                timeout_s=100.0,
                started_wall_time_ms=0.0,
                wall_timeout_ms=20.0,
            )
        )
        with self.assertRaises(ValueError):
            tm_fast.advance(-1.0)

    def test_sqlite_store_wal_transactions_and_strict_idempotency_gating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteValidateStore(tmp)
            try:
                self.assertEqual(store.db_path, Path(tmp) / "validate_state.sqlite3")
                self.assertTrue(store.db_path.exists())
                self.assertEqual(store.journal_mode(), "wal")

                # Atomic transaction rollback check
                store.upsert_session("sess-tx", seed=42)
                with self.assertRaises(RuntimeError):
                    with store.transaction():
                        store.upsert_session("sess-tx", seed=99)
                        raise RuntimeError("boom")
                sess_after = store.get_session("sess-tx")
                assert sess_after is not None
                self.assertEqual(sess_after.seed, 42)

                # Idempotency strictly disabled under mode="none"
                policy_none = IdempotencyPolicy(mode="none")
                written = store.put_idempotency_record(
                    "sess-tx",
                    "req-key-1",
                    policy=policy_none,
                    operation="move_carrier",
                    operation_id="op-1",
                    request_digest="abc",
                    response_payload={"ok": True},
                )
                self.assertFalse(written)
                self.assertEqual(store.count_idempotency_records(), 0)
                self.assertIsNone(store.get_idempotency_record("sess-tx", "req-key-1", policy=policy_none))

                # Submit two jobs with identical client_request_id when policy is none -> MUST NOT dedup
                jm = AsyncJobManager(store=store)
                sess = InMemoryValidateSession("sess-tx", initial_slots={"c1": "s1"})
                req_a = OperationRequest(
                    operation="move_carrier",
                    params={"carrier_id": "c1", "to_slot": "s2"},
                    client_request_id="same-req-key",
                    session_id="sess-tx",
                )
                job_a1 = jm.submit_job(sess, req_a, duration_s=1.0, idempotency_policy=policy_none)
                job_a2 = jm.submit_job(sess, req_a, duration_s=1.0, idempotency_policy=policy_none)
                self.assertNotEqual(job_a1.job_id, job_a2.job_id)
                self.assertEqual(store.count_idempotency_records(), 0)

                # Explicit idempotency enabled -> dedup replays cached job & rejects conflicting payload
                policy_on = IdempotencyPolicy(
                    mode="client_request_id",
                    replay_cached_receipt=True,
                    reject_conflicting_payload=True,
                )
                req_b = OperationRequest(
                    operation="move_carrier",
                    params={"carrier_id": "c1", "to_slot": "s3"},
                    client_request_id="idem-key-1",
                    session_id="sess-tx",
                )
                job_b1 = jm.submit_job(sess, req_b, duration_s=1.0, idempotency_policy=policy_on)
                job_b2 = jm.submit_job(sess, req_b, duration_s=1.0, idempotency_policy=policy_on)
                self.assertEqual(job_b1.job_id, job_b2.job_id)
                self.assertEqual(store.count_idempotency_records("sess-tx"), 1)

                req_conflict = OperationRequest(
                    operation="move_carrier",
                    params={"carrier_id": "c1", "to_slot": "s99"},
                    client_request_id="idem-key-1",
                    session_id="sess-tx",
                )
                conflict_job = jm.submit_job(sess, req_conflict, duration_s=1.0, idempotency_policy=policy_on)
                self.assertEqual(conflict_job.status, "failed")
                assert conflict_job.error is not None
                self.assertEqual(conflict_job.error.code, "DUPLICATE_REQUEST")
            finally:
                store.close()

    def test_six_stage_lifecycle_independent_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteValidateStore(tmp)
            rec = InMemoryEventRecorder()
            fi = InMemoryFaultInjector(
                rules=(
                    FaultRule(fault_id="f-req-lost", fault_type="request_lost", target_op="open_door", trigger_on_call=1),
                    FaultRule(fault_id="f-rcpt-lost", fault_type="receipt_lost", target_op="move_carrier", trigger_on_call=1),
                )
            )
            jm = AsyncJobManager(store=store, event_recorder=rec, fault_injector=fi)
            sess = InMemoryValidateSession("sess-6stage", initial_slots={"c1": "slot_a"})
            try:
                # Stage 0: request_lost -> request_received is False
                lost_job = jm.submit_job(
                    sess,
                    OperationRequest(operation="open_door", operation_id="op-lost", session_id="sess-6stage"),
                    duration_s=1.0,
                )
                self.assertEqual(lost_job.status, "failed")
                self.assertFalse(lost_job.lifecycle.request_received)
                self.assertFalse(lost_job.lifecycle.action_started)
                self.assertEqual(lost_job.lifecycle.highest_stage(), "none")

                # Stages 1..6 stepped explicitly with effective_after_s=1.5, duration_s=4.0 + receipt_lost
                req = OperationRequest(
                    operation="move_carrier",
                    operation_id="op-six",
                    params={"carrier_id": "c1", "from_slot": "slot_a", "to_slot": "slot_b"},
                    session_id="sess-6stage",
                )
                j = jm.submit_job(sess, req, duration_s=4.0, effective_after_s=1.5)
                self.assertEqual(j.status, "running")
                self.assertEqual(
                    j.lifecycle,
                    LifecycleFlags(request_received=True, action_started=True),
                )
                self.assertEqual(sess.public_snapshot()["carrier_slots"]["c1"], "slot_a")

                # Advance 1.5s -> Stage 3: action_effective=True, action_completed=False
                jm.advance_and_settle(sess, 1.5)
                j_eff = jm.query_job("sess-6stage", j.job_id)
                assert j_eff is not None
                self.assertEqual(j_eff.status, "effective")
                self.assertTrue(j_eff.lifecycle.action_effective)
                self.assertFalse(j_eff.lifecycle.action_completed)
                self.assertFalse(j_eff.lifecycle.receipt_sent)
                self.assertFalse(j_eff.lifecycle.client_confirmed)
                self.assertEqual(sess.public_snapshot()["carrier_slots"]["c1"], "slot_b")
                self.assertEqual(sess.op_execution_counts["op-six"], 1)

                # Advance 2.5s -> Stage 4: action_completed=True, but receipt_lost keeps receipt_sent=False
                jm.advance_and_settle(sess, 2.5)
                j_done = jm.query_job("sess-6stage", j.job_id)
                assert j_done is not None
                self.assertEqual(j_done.status, "completed")
                self.assertTrue(j_done.lifecycle.action_effective)
                self.assertTrue(j_done.lifecycle.action_completed)
                self.assertFalse(j_done.lifecycle.receipt_sent)
                self.assertFalse(j_done.lifecycle.client_confirmed)
                # Still executed strictly once on device!
                self.assertEqual(sess.op_execution_counts["op-six"], 1)

                # Stage 5: Late receipt delivered -> receipt_sent=True, client_confirmed=False
                env = jm.dispatch_late_receipt("sess-6stage", j.job_id)
                self.assertTrue(env["is_late"])
                self.assertTrue(env["delivered"])
                j_sent = jm.query_job("sess-6stage", j.job_id)
                assert j_sent is not None
                self.assertTrue(j_sent.lifecycle.receipt_sent)
                self.assertFalse(j_sent.lifecycle.client_confirmed)

                # Stage 6: Explicit client receipt confirmation -> client_confirmed=True
                conf = jm.confirm_receipt("sess-6stage", "op-six")
                self.assertTrue(conf["ok"])
                self.assertTrue(conf["confirmed"])
                self.assertEqual(conf["lifecycle_stage"], "client_confirmed")
                j_conf = jm.query_job("sess-6stage", j.job_id)
                assert j_conf is not None
                self.assertTrue(j_conf.lifecycle.client_confirmed)
                op_stored = store.get_operation("sess-6stage", "op-six")
                assert op_stored is not None
                self.assertTrue(op_stored.lifecycle.client_confirmed)
            finally:
                store.close()

    def test_polling_callbacks_webhook_timeout_late_and_duplicate_notifications(self) -> None:
        webhook = _LocalWebhookCapture()
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteValidateStore(tmp)
            jm = AsyncJobManager(store=store)
            sess = InMemoryValidateSession("sess-async", initial_slots={"c1": "s1", "c2": "s2"})
            py_events: list[dict[str, Any]] = []
            try:
                # Job 1: times out at 1.5s, then physically completes at 4.0s emitting late_receipt
                req1 = OperationRequest(
                    operation="move_carrier",
                    operation_id="op-timeout-late",
                    params={"carrier_id": "c1", "to_slot": "s3"},
                    timeout_s=1.5,
                    callback_url=webhook.url,
                    session_id="sess-async",
                )
                j1 = jm.submit_job(sess, req1, duration_s=4.0, callback=py_events.append)
                self.assertEqual(len(jm.list_jobs("sess-async")), 1)

                waited = jm.wait_job(sess, j1.job_id, timeout_s=1.5)
                self.assertEqual(waited.status, "timed_out")
                assert waited.error is not None
                self.assertEqual(waited.error.code, "TIMEOUT")
                self.assertFalse(waited.lifecycle.action_effective)
                self.assertFalse(waited.lifecycle.receipt_sent)
                self.assertEqual(sess.op_execution_counts.get("op-timeout-late", 0), 0)

                # Advance remaining 2.5s -> underlying device finishes and dispatches late_receipt
                jm.advance_and_settle(sess, 2.5)
                j1_final = jm.query_job("sess-async", j1.job_id)
                assert j1_final is not None
                self.assertEqual(j1_final.status, "completed")
                self.assertTrue(j1_final.lifecycle.action_effective)
                self.assertTrue(j1_final.lifecycle.action_completed)
                self.assertTrue(j1_final.lifecycle.receipt_sent)
                self.assertEqual(sess.public_snapshot()["carrier_slots"]["c1"], "s3")
                self.assertEqual(sess.op_execution_counts["op-timeout-late"], 1)

                # Also dispatch a duplicate notification explicitly
                dup_env = jm.dispatch_duplicate_notification("sess-async", j1.job_id)
                self.assertTrue(dup_env["is_duplicate"])
                self.assertEqual(dup_env["notification_kind"], "duplicate_notification")

                # Verify both Python callback and local HTTP webhook received late_receipt + duplicate_notification
                py_kinds = [p["notification_kind"] for p in py_events]
                wh_kinds = [p["notification_kind"] for p in webhook.received]
                self.assertIn("late_receipt", py_kinds)
                self.assertIn("duplicate_notification", py_kinds)
                self.assertIn("late_receipt", wh_kinds)
                self.assertIn("duplicate_notification", wh_kinds)

                cbs = store.list_callbacks("sess-async", job_id=j1.job_id)
                self.assertTrue(any(cb.is_late and cb.delivered for cb in cbs))
                self.assertTrue(any(cb.is_duplicate and cb.delivered for cb in cbs))
            finally:
                store.close()
                webhook.close()

    def test_cancel_before_and_after_effective_no_silent_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteValidateStore(tmp)
            rec = InMemoryEventRecorder()
            jm = AsyncJobManager(store=store, event_recorder=rec)
            sess = InMemoryValidateSession("sess-cancel", initial_slots={"c1": "s1", "c2": "s2"})
            try:
                # 1. Cancel BEFORE action_effective -> cleanly cancelled, never executed
                j_pre = jm.submit_job(
                    sess,
                    OperationRequest(
                        operation="move_carrier",
                        operation_id="op-cancel-pre",
                        params={"carrier_id": "c1", "to_slot": "s9"},
                        session_id="sess-cancel",
                    ),
                    duration_s=5.0,
                )
                jm.advance_and_settle(sess, 1.0)
                cancelled = jm.cancel_job(sess, j_pre.job_id)
                self.assertEqual(cancelled.status, "cancelled")
                self.assertFalse(cancelled.lifecycle.action_effective)
                jm.advance_and_settle(sess, 10.0)
                self.assertEqual(sess.public_snapshot()["carrier_slots"]["c1"], "s1")
                self.assertEqual(sess.op_execution_counts.get("op-cancel-pre", 0), 0)

                # 2. Cancel AFTER action_effective=True -> MUST NOT roll back or re-execute
                j_post = jm.submit_job(
                    sess,
                    OperationRequest(
                        operation="move_carrier",
                        operation_id="op-cancel-post",
                        params={"carrier_id": "c2", "to_slot": "s8"},
                        session_id="sess-cancel",
                    ),
                    duration_s=5.0,
                    effective_after_s=1.0,
                )
                jm.advance_and_settle(sess, 1.0)
                j_eff = jm.query_job("sess-cancel", j_post.job_id)
                assert j_eff is not None
                self.assertEqual(j_eff.status, "effective")
                self.assertTrue(j_eff.lifecycle.action_effective)
                self.assertEqual(sess.public_snapshot()["carrier_slots"]["c2"], "s8")
                self.assertEqual(sess.op_execution_counts["op-cancel-post"], 1)

                rejected = jm.cancel_job(sess, j_post.job_id)
                self.assertNotEqual(rejected.status, "cancelled")
                self.assertTrue(rejected.lifecycle.action_effective)
                assert rejected.error is not None
                self.assertEqual(rejected.error.code, "COMMAND_REJECTED")
                # Physical state NOT rolled back
                self.assertEqual(sess.public_snapshot()["carrier_slots"]["c2"], "s8")

                # Advancing to completion finishes bookkeeping WITHOUT executing device a second time
                jm.advance_and_settle(sess, 5.0)
                j_done = jm.query_job("sess-cancel", j_post.job_id)
                assert j_done is not None
                self.assertEqual(j_done.status, "completed")
                self.assertEqual(sess.op_execution_counts["op-cancel-post"], 1)
                self.assertEqual(sess.public_snapshot()["carrier_slots"]["c2"], "s8")
            finally:
                store.close()

    def test_disconnect_and_reconnect_pending_notifications(self) -> None:
        webhook = _LocalWebhookCapture()
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteValidateStore(tmp)
            jm = AsyncJobManager(store=store)
            sess = InMemoryValidateSession("sess-disc", initial_slots={"c1": "s1"})
            py_notifs: list[dict[str, Any]] = []
            try:
                j = jm.submit_job(
                    sess,
                    OperationRequest(
                        operation="move_carrier",
                        operation_id="op-disc",
                        params={"carrier_id": "c1", "to_slot": "s2"},
                        callback_url=webhook.url,
                        session_id="sess-disc",
                    ),
                    duration_s=2.0,
                    callback=py_notifs.append,
                )
                jm.mark_disconnected("sess-disc")

                # Complete job while disconnected
                jm.advance_and_settle(sess, 2.0)
                j_after = jm.query_job("sess-disc", j.job_id)
                assert j_after is not None
                self.assertEqual(j_after.status, "completed")
                self.assertTrue(j_after.lifecycle.action_effective)
                self.assertTrue(j_after.lifecycle.action_completed)
                self.assertFalse(j_after.lifecycle.receipt_sent)
                self.assertFalse(j_after.callback_delivered)
                self.assertEqual(len(py_notifs), 0)
                self.assertEqual(len(webhook.received), 0)
                self.assertEqual(len(store.list_callbacks("sess-disc", pending_only=True)), 1)

                # Reconnect flushes undelivered notifications and sets receipt_sent=True
                reconn = jm.mark_reconnected("sess-disc", flush_pending=True)
                self.assertTrue(reconn["reconnected"])
                self.assertEqual(reconn["delivered_count"], 1)
                self.assertEqual(len(reconn["undelivered_notifications"]), 1)
                self.assertEqual(len(py_notifs), 1)
                self.assertEqual(len(webhook.received), 1)
                self.assertEqual(len(store.list_callbacks("sess-disc", pending_only=True)), 0)

                j_reconn = jm.query_job("sess-disc", j.job_id)
                assert j_reconn is not None
                self.assertTrue(j_reconn.lifecycle.receipt_sent)
                self.assertTrue(j_reconn.callback_delivered)
            finally:
                store.close()
                webhook.close()

    def test_real_service_restart_recovery_from_disk_sqlite(self) -> None:
        """Destroy all in-memory objects, reopen SQLite from disk, and prove zero duplicate execution."""
        with tempfile.TemporaryDirectory() as tmp:
            session_id = "sess-restart-real"
            initial_slots = {
                "c1": "slot_1",
                "c2": "slot_2",
                "c3": "slot_3",
                "c4": "slot_4",
            }
            scenario = ScenarioSpec(
                case_id="case_restart_recovery",
                title="Real Restart Recovery",
                description="Destroy process objects and rebuild from SQLite",
                category="restart_recovery",
                seed=20261226,
                initial_slots=initial_slots,
            )
            workcell = WorkcellSpec(
                workcell_id="empty_three_device_cell",
                layout_toml="layout.toml",
                scenario_toml="scenario.toml",
            )
            fault_rules = (
                FaultRule(fault_id="f-busy-once", fault_type="device_busy", target_op="open_door", trigger_on_call=1),
                FaultRule(
                    fault_id="f-rcpt-lost-c2",
                    fault_type="receipt_lost",
                    target_op="move_carrier",
                    target_carrier="c2",
                    trigger_on_call=1,
                ),
            )

            # ---- Phase 1: Pre-crash service instance ----
            store1 = SQLiteValidateStore(tmp)
            fi1 = InMemoryFaultInjector(rules=fault_rules)
            rec1 = InMemoryEventRecorder(run_id="run-pre", case_id=scenario.case_id)
            jm1 = AsyncJobManager(store=store1, fault_injector=fi1, event_recorder=rec1)
            sess1 = InMemoryValidateSession(session_id, initial_slots=initial_slots)
            old_session_obj_id = id(sess1)

            jm1.register_session(
                session_id,
                scenario=scenario,
                workcell=workcell,
                seed=scenario.seed,
                parameter_snapshot=sess1.parameter_snapshot,
                parameter_snapshot_digest=sess1.parameter_snapshot_digest,
                fault_injector=fi1,
                event_recorder=rec1,
            )

            # Op 1 (seq 1): completed + receipt_sent + client_confirmed
            j1 = jm1.submit_job(
                sess1,
                OperationRequest(
                    operation="move_carrier",
                    operation_id="op-1-confirmed",
                    params={"carrier_id": "c1", "from_slot": "slot_1", "to_slot": "slot_1b"},
                    session_id=session_id,
                ),
                duration_s=1.0,
            )
            jm1.advance_and_settle(sess1, 1.0)
            jm1.confirm_receipt(session_id, "op-1-confirmed")

            # Op 2 (seq 2): completed + action_effective=True, receipt_lost -> receipt_sent=False
            j2 = jm1.submit_job(
                sess1,
                OperationRequest(
                    operation="move_carrier",
                    operation_id="op-2-receipt-lost",
                    params={"carrier_id": "c2", "from_slot": "slot_2", "to_slot": "slot_2b"},
                    session_id=session_id,
                ),
                duration_s=1.0,
            )
            jm1.advance_and_settle(sess1, 1.0)
            j2_pre = jm1.query_job(session_id, j2.job_id)
            assert j2_pre is not None
            self.assertTrue(j2_pre.lifecycle.action_effective)
            self.assertFalse(j2_pre.lifecycle.receipt_sent)

            # Op 3 (seq 3): pre-execution device_busy fault -> action_effective=False
            j3 = jm1.submit_job(
                sess1,
                OperationRequest(
                    operation="open_door",
                    operation_id="op-3-busy-failed",
                    target_device="incubator_1",
                    session_id=session_id,
                ),
                duration_s=1.0,
            )
            self.assertEqual(j3.status, "failed")
            self.assertFalse(j3.lifecycle.action_effective)

            # Op 4 (seq 4): mid-flight crash (action_started=True, action_effective=False)
            j4 = jm1.submit_job(
                sess1,
                OperationRequest(
                    operation="move_carrier",
                    operation_id="op-4-midflight",
                    params={"carrier_id": "c3", "from_slot": "slot_3", "to_slot": "slot_3b"},
                    session_id=session_id,
                ),
                duration_s=5.0,
            )

            # Op 5 (seq 5): physically effective before crash, not yet completed
            j5 = jm1.submit_job(
                sess1,
                OperationRequest(
                    operation="move_carrier",
                    operation_id="op-5-effective-open",
                    params={"carrier_id": "c4", "from_slot": "slot_4", "to_slot": "slot_4b"},
                    session_id=session_id,
                ),
                duration_s=4.0,
                effective_after_s=0.5,
            )
            jm1.advance_and_settle(sess1, 0.5)
            j5_pre = jm1.query_job(session_id, j5.job_id)
            assert j5_pre is not None
            self.assertEqual(j5_pre.status, "effective")
            self.assertTrue(j5_pre.lifecycle.action_effective)
            self.assertFalse(j5_pre.lifecycle.action_completed)

            # Flush session + fault state before crash
            jm1.persist_session_state(sess1, scenario=scenario, workcell=workcell, fault_injector=fi1)
            j1_id, j2_id, j3_id, j4_id, j5_id = j1.job_id, j2.job_id, j3.job_id, j4.job_id, j5.job_id

            # SIMULATE REAL CRASH: close and destroy ALL in-memory objects
            sess1.close()
            store1.close()
            del sess1, jm1, fi1, rec1, store1, j1, j2, j3, j4, j5, j2_pre, j5_pre
            gc.collect()

            # ---- Phase 2: Brand-new service instance rebuilt strictly from SQLite on disk ----
            store2 = SQLiteValidateStore(tmp)
            fi2 = InMemoryFaultInjector(rules=fault_rules)
            rec2 = InMemoryEventRecorder(run_id="run-post", case_id=scenario.case_id)
            jm2 = AsyncJobManager(store=store2, fault_injector=fi2, event_recorder=rec2)
            recovery_mgr = ServiceRecoveryManager(store2)
            try:
                def build_fresh_session(persisted: Any) -> InMemoryValidateSession:
                    return InMemoryValidateSession(
                        persisted.session_id,
                        initial_slots=persisted.scenario["initial_slots"],
                    )

                rec_res = recovery_mgr.recover_session(
                    session_id,
                    session_factory=build_fresh_session,
                    fault_injector=fi2,
                    event_recorder=rec2,
                    job_manager=jm2,
                )

                new_sess = rec_res.session
                assert isinstance(new_sess, InMemoryValidateSession)
                self.assertNotEqual(id(new_sess), old_session_obj_id)
                self.assertEqual(rec_res.restart_count, 1)
                self.assertAlmostEqual(new_sess.sim_time_s, 2.5)

                # ONLY effective operations replayed in exact original seq order
                self.assertEqual(
                    rec_res.replayed_operation_ids,
                    ("op-1-confirmed", "op-2-receipt-lost", "op-5-effective-open"),
                )
                self.assertEqual(
                    rec_res.skipped_operation_ids,
                    ("op-3-busy-failed", "op-4-midflight"),
                )

                # Reconstructed world state matches exact pre-crash physical reality
                snap = new_sess.public_snapshot()
                self.assertEqual(snap["carrier_slots"]["c1"], "slot_1b")
                self.assertEqual(snap["carrier_slots"]["c2"], "slot_2b")
                self.assertEqual(snap["carrier_slots"]["c3"], "slot_3")  # NOT executed!
                self.assertEqual(snap["carrier_slots"]["c4"], "slot_4b")
                self.assertIn("c3", snap["uncertain_carriers"])

                # Every recovered JobRecord has recovered_from_restart=True and preserves exact 6-stage flags
                r1 = jm2.query_job(session_id, j1_id)
                r2 = jm2.query_job(session_id, j2_id)
                r3 = jm2.query_job(session_id, j3_id)
                r4 = jm2.query_job(session_id, j4_id)
                r5 = jm2.query_job(session_id, j5_id)
                assert r1 and r2 and r3 and r4 and r5

                for r in (r1, r2, r3, r4, r5):
                    self.assertTrue(r.recovered_from_restart)

                self.assertTrue(r1.lifecycle.client_confirmed)
                self.assertTrue(r2.lifecycle.action_effective)
                self.assertTrue(r2.lifecycle.action_completed)
                self.assertFalse(r2.lifecycle.receipt_sent)
                self.assertFalse(r3.lifecycle.action_effective)

                # Mid-flight crashed job marked uncertain requiring reconciliation
                self.assertEqual(r4.status, "uncertain")
                assert r4.error is not None
                self.assertEqual(r4.error.code, "UNCERTAIN_STATE")
                self.assertTrue(r4.lifecycle.action_started)
                self.assertFalse(r4.lifecycle.action_effective)
                self.assertEqual(rec_res.uncertain_job_ids, (j4_id,))

                # Fault injector state restored accurately
                self.assertTrue(rec_res.fault_state_restored)
                ev_by_id = {e.fault_id: e for e in fi2.evidence()}
                self.assertEqual(ev_by_id["f-busy-once"].triggered_count, 1)
                self.assertEqual(ev_by_id["f-rcpt-lost-c2"].triggered_count, 1)

                # session_restarted event recorded
                restart_events = [e for e in rec2.events() if e.event_type == "session_restarted"]
                self.assertEqual(len(restart_events), 1)
                self.assertEqual(restart_events[0].payload["restart_count"], 1)

                # has_effective_operation guards against post-restart duplicate execution
                self.assertTrue(recovery_mgr.has_effective_operation(session_id, operation_id="op-1-confirmed"))
                self.assertTrue(recovery_mgr.has_effective_operation(session_id, job_id=j2_id))
                self.assertTrue(recovery_mgr.has_effective_operation(session_id, job_id=j5_id))
                self.assertFalse(recovery_mgr.has_effective_operation(session_id, operation_id="op-3-busy-failed"))
                self.assertFalse(recovery_mgr.has_effective_operation(session_id, job_id=j4_id))

                # Post-restart: advancing time & re-submitting already-effective ops NEVER executes device twice!
                jm2.advance_and_settle(new_sess, 10.0)
                r5_done = jm2.query_job(session_id, j5_id)
                assert r5_done is not None
                self.assertEqual(r5_done.status, "completed")
                self.assertTrue(r5_done.lifecycle.action_completed)

                # Re-submit already-effective operation_id -> prevented without device execution
                dup_attempt = jm2.submit_job(
                    new_sess,
                    OperationRequest(
                        operation="move_carrier",
                        operation_id="op-2-receipt-lost",
                        params={"carrier_id": "c2", "from_slot": "slot_2", "to_slot": "slot_2b"},
                        session_id=session_id,
                    ),
                    duration_s=0.0,
                )
                self.assertEqual(dup_attempt.job_id, j2_id)

                # Prove each effective op ran strictly ONCE on the rebuilt session (only during recovery replay)
                self.assertEqual(new_sess.op_execution_counts.get("op-1-confirmed", 0), 1)
                self.assertEqual(new_sess.op_execution_counts.get("op-2-receipt-lost", 0), 1)
                self.assertEqual(new_sess.op_execution_counts.get("op-5-effective-open", 0), 1)
                self.assertEqual(new_sess.op_execution_counts.get("op-3-busy-failed", 0), 0)
                self.assertEqual(new_sess.op_execution_counts.get("op-4-midflight", 0), 0)

                # Also verify AsyncJobManagerProtocol.recover_from_store path on a fresh session
                sess3 = InMemoryValidateSession(session_id, initial_slots=initial_slots)
                summary3 = jm2.recover_from_store(sess3, scenario=scenario)
                self.assertEqual(summary3["restart_count"], 2)
                self.assertEqual(sess3.op_execution_counts["op-1-confirmed"], 1)
            finally:
                store2.close()

    def test_multithreaded_multisession_concurrency_isolation(self) -> None:
        """Multiple sessions run concurrently across threads with per-session lock isolation and zero crosstalk."""
        num_sessions = 6
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteValidateStore(tmp)
            jm = AsyncJobManager(store=store)
            errors: list[BaseException] = []
            session_0_entered = threading.Event()
            release_session_0 = threading.Event()
            other_session_finished_while_0_blocked = threading.Event()
            per_session_callbacks: dict[str, list[dict[str, Any]]] = {
                f"sess-conc-{i}": [] for i in range(num_sessions)
            }
            sessions: dict[str, InMemoryValidateSession] = {}

            def slow_hook(sess: InMemoryValidateSession, req: OperationRequest) -> None:
                if sess.session_id == "sess-conc-0" and req.operation_id == "op-conc-0-0":
                    session_0_entered.set()
                    release_session_0.wait(timeout=3.0)

            for i in range(num_sessions):
                sid = f"sess-conc-{i}"
                sessions[sid] = InMemoryValidateSession(
                    sid,
                    initial_slots={f"carrier_{i}": f"start_{i}"},
                    execute_hook=(slow_hook if i == 0 else None),
                )
                jm.register_session(sid, seed=1000 + i)

            def worker(idx: int) -> None:
                sid = f"sess-conc-{idx}"
                sess = sessions[sid]
                cb_list = per_session_callbacks[sid]
                try:
                    if idx > 0:
                        # Wait until session 0 is blocked inside its own session lock
                        session_0_entered.wait(timeout=2.0)

                    for step in range(3):
                        op_id = f"op-conc-{idx}-{step}"
                        job = jm.submit_job(
                            sess,
                            OperationRequest(
                                operation="move_carrier",
                                operation_id=op_id,
                                params={"carrier_id": f"carrier_{idx}", "to_slot": f"slot_{idx}_{step}"},
                                session_id=sid,
                            ),
                            duration_s=1.0,
                            callback=cb_list.append,
                        )
                        jm.advance_and_settle(sess, 1.0)
                        conf = jm.confirm_receipt(sid, op_id)
                        self.assertTrue(conf["confirmed"])
                        if idx == 1 and step == 0:
                            # Session 1 completed while Session 0 was still blocked!
                            other_session_finished_while_0_blocked.set()
                            release_session_0.set()
                        polled = jm.query_job(sid, job.job_id)
                        assert polled is not None
                        self.assertEqual(polled.status, "completed")
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
                    release_session_0.set()

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_sessions)]
            try:
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10.0)
                    self.assertFalse(t.is_alive(), f"Thread {t.name} timed out")

                self.assertEqual(errors, [])
                self.assertTrue(
                    other_session_finished_while_0_blocked.is_set(),
                    "Session 1 must not be blocked by Session 0's per-session lock",
                )

                for i in range(num_sessions):
                    sid = f"sess-conc-{i}"
                    sess = sessions[sid]
                    jobs = jm.list_jobs(sid)
                    self.assertEqual(len(jobs), 3)
                    self.assertTrue(all(j.session_id == sid and j.lifecycle.client_confirmed for j in jobs))
                    self.assertEqual(sess.public_snapshot()["carrier_slots"][f"carrier_{i}"], f"slot_{i}_2")
                    # Zero crosstalk in callbacks
                    cbs = per_session_callbacks[sid]
                    self.assertEqual(len(cbs), 3)
                    self.assertTrue(all(cb["session_id"] == sid for cb in cbs))
                    # SQLite durable records match exactly
                    self.assertEqual(len(store.list_operations(sid, effective_only=True)), 3)
            finally:
                store.close()


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestValidateAsyncAndRecovery)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
