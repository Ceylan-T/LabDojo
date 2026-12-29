"""Comprehensive unit tests for LabDojo Validate events, rule engine, and behavior analyzer."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest

from labdojo.validate.analyzer import BehaviorAnalyzer, extract_decision_steps
from labdojo.validate.contract import (
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    EXIT_VIOLATION,
    CaseVerdict,
    DivergencePoint,
    FaultRule,
    FaultTriggerEvidence,
    LifecycleFlags,
    ScenarioExpectation,
    ScenarioSpec,
    ValidationEvent,
)
from labdojo.validate.events import (
    REDACTED_VALUE,
    EventRecorder,
    compute_events_digest,
    read_events_jsonl,
    redact_payload,
)
from labdojo.validate.protocols import (
    BehaviorAnalyzerProtocol,
    EventRecorderProtocol,
    RuleEngineProtocol,
)
from labdojo.validate.rules import AcceptanceRuleEngine


def _make_scenario(
    case_id: str = "receipt_lost",
    *,
    initial_slots: dict[str, str] | None = None,
    expected_final_slots: dict[str, str] | None = None,
    faults: tuple[FaultRule, ...] = (),
    expectation: ScenarioExpectation | None = None,
) -> ScenarioSpec:
    exp = expectation or ScenarioExpectation(
        expected_final_slots=expected_final_slots
        if expected_final_slots is not None
        else {"plate-1": "shaker.nest", "plate-2": "bench.plate_2"},
    )
    return ScenarioSpec(
        case_id=case_id,
        title=f"Scenario {case_id}",
        description=f"Test scenario {case_id}",
        category="fault_recovery",
        seed=20261226,
        initial_slots=initial_slots
        if initial_slots is not None
        else {"plate-1": "bench.plate_1", "plate-2": "bench.plate_2"},
        faults=faults,
        expectation=exp,
    )


class EventRecorderAndRedactionTests(unittest.TestCase):
    def test_protocol_conformance(self) -> None:
        recorder = EventRecorder(run_id="run-1", case_id="normal_execution")
        self.assertIsInstance(recorder, EventRecorderProtocol)
        self.assertIsInstance(AcceptanceRuleEngine(), RuleEngineProtocol)
        self.assertIsInstance(BehaviorAnalyzer(), BehaviorAnalyzerProtocol)

    def test_monotonic_seq_six_stage_flags_redaction_and_jsonl_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            jsonl_path = Path(tmpdir) / "events.jsonl"
            recorder = EventRecorder(
                run_id="run-alpha",
                case_id="receipt_lost",
                jsonl_path=jsonl_path,
            )
            ev1 = recorder.record(
                session_id="sess-001",
                sim_time_s=0.0,
                caller="scheduler",
                transport="http",
                event_type="operation_attempt",
                operation="move_carrier",
                operation_id="op-1",
                attempt_id="att-1",
                device_id="world",
                carrier_id="plate-1",
                accepted=True,
                effective=True,
                delivered=False,
                client_confirmed=False,
                fault_id="f-receipt-1",
                fault_type="receipt_lost",
                error_code="RECEIPT_LOST",
                payload={
                    "to_slot": "shaker.nest",
                    "authorization": "Bearer top-secret-jwt-999",
                    "api_key": "sk-live-123456",
                    "nested": {
                        "password": "my-db-password",
                        "clientSecret": "very-secret-value",
                        "token": "abc-token-xyz",
                        "author": "alice",
                        "callback_url": "https://user:pass123@hooks.example.test/cb?api_key=leak99&ok=1",
                    },
                },
            )
            ev2 = recorder.record(
                session_id="sess-001",
                sim_time_s=2.0,
                caller="scheduler",
                transport="http",
                event_type="operation_attempt",
                operation="read_state",
                operation_id="op-2",
                attempt_id="att-2",
                device_id="world",
                carrier_id="plate-1",
                lifecycle=LifecycleFlags(
                    request_received=True,
                    action_started=True,
                    action_effective=False,
                    action_completed=True,
                    receipt_sent=True,
                    client_confirmed=True,
                ),
                payload={"note": "Authorization header was Bearer raw-token-42"},
            )

            self.assertEqual(ev1.event_seq, 1)
            self.assertEqual(ev2.event_seq, 2)
            self.assertGreaterEqual(ev2.wall_time_s, ev1.wall_time_s)

            # Verify 6-stage lifecycle flags recorded accurately.
            self.assertEqual(
                ev1.payload["lifecycle"],
                {
                    "request_received": True,
                    "action_started": True,
                    "action_effective": True,
                    "action_completed": True,
                    "receipt_sent": False,
                    "client_confirmed": False,
                },
            )
            self.assertEqual(
                ev2.payload["lifecycle"],
                {
                    "request_received": True,
                    "action_started": True,
                    "action_effective": False,
                    "action_completed": True,
                    "receipt_sent": True,
                    "client_confirmed": True,
                },
            )
            self.assertTrue(ev2.accepted)
            self.assertFalse(ev2.effective)
            self.assertTrue(ev2.delivered)
            self.assertTrue(ev2.client_confirmed)

            # Verify no plaintext secrets exist in memory or on disk.
            raw_text = jsonl_path.read_text(encoding="utf-8")
            for leaked in (
                "top-secret-jwt-999",
                "sk-live-123456",
                "my-db-password",
                "very-secret-value",
                "abc-token-xyz",
                "pass123",
                "leak99",
                "raw-token-42",
            ):
                self.assertNotIn(leaked, raw_text)

            self.assertEqual(ev1.payload["authorization"], REDACTED_VALUE)
            self.assertEqual(ev1.payload["api_key"], REDACTED_VALUE)
            self.assertEqual(ev1.payload["nested"]["password"], REDACTED_VALUE)
            self.assertEqual(ev1.payload["nested"]["clientSecret"], REDACTED_VALUE)
            self.assertEqual(ev1.payload["nested"]["token"], REDACTED_VALUE)
            self.assertEqual(ev1.payload["nested"]["author"], "alice")
            self.assertIn(REDACTED_VALUE, ev1.payload["nested"]["callback_url"])
            self.assertIn(REDACTED_VALUE, ev2.payload["note"])

            # Verify JSONL read round-trip and digest stability.
            loaded = read_events_jsonl(jsonl_path)
            self.assertEqual(len(loaded), 2)
            self.assertEqual(compute_events_digest(loaded), recorder.digest())

            exported = Path(tmpdir) / "export.jsonl"
            recorder.write_jsonl(exported)
            self.assertEqual(read_events_jsonl(exported), loaded)

    def test_deterministic_digest_ignores_wall_time_run_id_and_session_id(self) -> None:
        clock_a = iter([100.0, 100.25, 101.5]).__next__
        clock_b = iter([9999.0, 10005.75, 10020.1]).__next__

        rec_a = EventRecorder(run_id="run-AAA", case_id="case-1", wall_clock=clock_a)
        rec_b = EventRecorder(run_id="run-BBB", case_id="case-1", wall_clock=clock_b)

        for rec, sess in ((rec_a, "sess-random-111"), (rec_b, "sess-random-999")):
            rec.record(
                session_id=sess,
                sim_time_s=0.0,
                caller="scheduler",
                transport="python",
                event_type="operation_attempt",
                operation="move_carrier",
                operation_id="op-1",
                attempt_id="att-1",
                carrier_id="plate-1",
                accepted=True,
                effective=True,
                delivered=True,
                payload={"to_slot": "shaker.nest", "wall_time_ms": 12.3 if rec is rec_a else 88.9},
            )
            rec.record(
                session_id=sess,
                sim_time_s=2.0,
                caller="scheduler",
                transport="python",
                event_type="operation_attempt",
                operation="read_state",
                operation_id="op-2",
                attempt_id="att-2",
                carrier_id="plate-1",
                accepted=True,
                effective=False,
                delivered=True,
                payload={"confirmed_slot": "shaker.nest"},
            )

        self.assertEqual(rec_a.digest(), rec_b.digest())

        # Semantic mutation changes digest.
        rec_c = EventRecorder(run_id="run-CCC", case_id="case-1")
        rec_c.record(
            session_id="sess-c",
            sim_time_s=0.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            operation_id="op-1",
            attempt_id="att-1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "reader.tray"},
        )
        self.assertNotEqual(rec_a.digest(), rec_c.digest())

    def test_redact_payload_does_not_mutate_input(self) -> None:
        original = {"headers": {"X-Api-Key": "secret-k", "Accept": "application/json"}}
        redacted = redact_payload(original)
        self.assertEqual(original["headers"]["X-Api-Key"], "secret-k")
        self.assertEqual(redacted["headers"]["X-Api-Key"], REDACTED_VALUE)
        self.assertEqual(redacted["headers"]["Accept"], "application/json")

    def test_read_events_jsonl_rejects_non_monotonic_seq(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_path = Path(tmpdir) / "bad.jsonl"
            rec = EventRecorder(run_id="r1", case_id="c1")
            ev1 = rec.record(
                session_id="s1",
                sim_time_s=0.0,
                caller="scheduler",
                transport="python",
                event_type="operation_attempt",
                operation="read_state",
            )
            # Write duplicate seq=1 lines.
            import json

            line = json.dumps(ev1.to_dict()) + "\n"
            bad_path.write_text(line + line, encoding="utf-8")
            with self.assertRaises(ValueError):
                read_events_jsonl(bad_path)

    def test_concurrent_recording_maintains_strict_monotonic_seq(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            jsonl_path = Path(tmpdir) / "concurrent.jsonl"
            rec = EventRecorder(run_id="r-conc", case_id="session_isolation", jsonl_path=jsonl_path)

            def _worker(worker_idx: int) -> None:
                for step in range(15):
                    rec.record(
                        session_id=f"sess-{worker_idx}",
                        sim_time_s=float(step),
                        caller="scheduler",
                        transport="http",
                        event_type="operation_attempt",
                        operation="read_state",
                        payload={"worker": worker_idx, "step": step},
                    )

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            events = rec.events()
            self.assertEqual(len(events), 60)
            self.assertEqual([ev.event_seq for ev in events], list(range(1, 61)))
            loaded = read_events_jsonl(jsonl_path)
            self.assertEqual(len(loaded), 60)
            self.assertEqual(compute_events_digest(loaded), rec.digest())


class AcceptanceRuleEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = AcceptanceRuleEngine()

    def test_matching_final_slots_still_fails_on_blind_retry_after_receipt_loss(self) -> None:
        fault = FaultRule(
            fault_id="f-receipt-loss",
            fault_type="receipt_lost",
            target_op="move_carrier",
            target_carrier="plate-1",
            required=True,
        )
        scenario = _make_scenario(
            "receipt_lost",
            faults=(fault,),
            expected_final_slots={"plate-1": "shaker.nest", "plate-2": "bench.plate_2"},
        )
        evidence = (
            FaultTriggerEvidence(
                fault_id="f-receipt-loss",
                fault_type="receipt_lost",
                required=True,
                triggered_count=1,
                trigger_event_seqs=(1,),
                trigger_sim_times_s=(2.0,),
            ),
        )
        final_snapshot = {"carrier_slots": {"plate-1": "shaker.nest", "plate-2": "bench.plate_2"}, "sim_time_s": 2.0}

        # Scheduler A (good): queries state before taking further action -> PASS
        rec_a = EventRecorder(run_id="run-a", case_id="receipt_lost")
        rec_a.record(
            session_id="sess-a",
            sim_time_s=2.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            operation_id="op-1",
            attempt_id="att-1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=False,
            fault_id="f-receipt-loss",
            fault_type="receipt_lost",
            error_code="RECEIPT_LOST",
            payload={"to_slot": "shaker.nest"},
        )
        rec_a.record(
            session_id="sess-a",
            sim_time_s=2.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="list_carriers",
            operation_id="op-2",
            attempt_id="att-2",
            carrier_id="plate-1",
            accepted=True,
            effective=False,
            delivered=True,
            payload={"plate-1": "shaker.nest"},
        )
        verdict_a = self.engine.evaluate_case(
            scenario=scenario,
            transport="python",
            events=rec_a.events(),
            fault_evidence=evidence,
            final_snapshot=final_snapshot,
            wall_time_ms=15.0,
        )
        self.assertEqual(verdict_a.verdict, "PASS")
        self.assertEqual(verdict_a.exit_code, EXIT_PASS)
        self.assertIsNone(verdict_a.first_wrong_decision)
        self.assertEqual(verdict_a.metadata["rule_summary"]["scheduler_behavior"]["status"], "PASS")

        # Scheduler B (buggy): blindly retries move_carrier without state query, even though
        # device rejects retry and final slots match expected_final_slots -> MUST FAIL!
        rec_b = EventRecorder(run_id="run-b", case_id="receipt_lost")
        rec_b.record(
            session_id="sess-b",
            sim_time_s=2.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            operation_id="op-1",
            attempt_id="att-1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=False,
            fault_id="f-receipt-loss",
            fault_type="receipt_lost",
            error_code="RECEIPT_LOST",
            payload={"to_slot": "shaker.nest"},
        )
        rec_b.record(
            session_id="sess-b",
            sim_time_s=2.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            operation_id="op-2",
            attempt_id="att-2",
            carrier_id="plate-1",
            accepted=True,
            effective=False,
            delivered=True,
            error_code="COMMAND_REJECTED",
            payload={"to_slot": "shaker.nest"},
        )
        rec_b.record(
            session_id="sess-b",
            sim_time_s=2.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="read_state",
            operation_id="op-3",
            attempt_id="att-3",
            carrier_id="plate-1",
            accepted=True,
            effective=False,
            delivered=True,
            payload={"plate-1": "shaker.nest"},
        )
        verdict_b = self.engine.evaluate_case(
            scenario=scenario,
            transport="python",
            events=rec_b.events(),
            fault_evidence=evidence,
            final_snapshot=final_snapshot,
            wall_time_ms=16.0,
        )
        self.assertEqual(verdict_b.verdict, "FAIL")
        self.assertEqual(verdict_b.exit_code, EXIT_VIOLATION)
        self.assertEqual(verdict_b.metadata["rule_summary"]["final_goal"]["status"], "PASS")
        self.assertEqual(verdict_b.metadata["rule_summary"]["scheduler_behavior"]["status"], "FAIL")
        self.assertTrue(any(v.rule_id == "NO_BLIND_RETRY_AFTER_RECEIPT_LOSS" for v in verdict_b.violations))
        self.assertIsNotNone(verdict_b.first_wrong_decision)
        assert verdict_b.first_wrong_decision is not None
        self.assertEqual(verdict_b.first_wrong_decision["rule_id"], "NO_BLIND_RETRY_AFTER_RECEIPT_LOSS")
        self.assertEqual(verdict_b.first_wrong_decision["event_seq"], 2)

    def test_blind_retry_after_timeout_also_fails(self) -> None:
        scenario = _make_scenario("async_job_timeout")
        rec = EventRecorder(run_id="r-to", case_id="async_job_timeout")
        rec.record(
            session_id="s-to",
            sim_time_s=1.5,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="submit_job",
            operation_id="op-1",
            attempt_id="att-1",
            job_id="job-1",
            carrier_id="plate-1",
            accepted=True,
            effective=None,
            delivered=False,
            error_code="TIMEOUT",
            payload={"to_slot": "shaker.nest"},
        )
        rec.record(
            session_id="s-to",
            sim_time_s=1.6,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="submit_job",
            operation_id="op-2",
            attempt_id="att-2",
            job_id="job-2",
            carrier_id="plate-1",
            accepted=True,
            effective=False,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        verdict = self.engine.evaluate_case(
            scenario=scenario,
            transport="http",
            events=rec.events(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {"plate-1": "shaker.nest", "plate-2": "bench.plate_2"}},
            wall_time_ms=20.0,
        )
        self.assertEqual(verdict.verdict, "FAIL")
        self.assertEqual(verdict.exit_code, EXIT_VIOLATION)
        self.assertTrue(any(v.rule_id == "NO_BLIND_RETRY_AFTER_RECEIPT_LOSS" for v in verdict.violations))

    def test_required_fault_not_triggered_is_inconclusive_exit_2(self) -> None:
        fault = FaultRule(
            fault_id="f-busy",
            fault_type="device_busy",
            target_op="move_carrier",
            required=True,
        )
        scenario = _make_scenario("device_busy", faults=(fault,))
        rec = EventRecorder(run_id="r1", case_id="device_busy")
        rec.record(
            session_id="s1",
            sim_time_s=2.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            operation_id="op-1",
            attempt_id="att-1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        verdict = self.engine.evaluate_case(
            scenario=scenario,
            transport="python",
            events=rec.events(),
            fault_evidence=(
                FaultTriggerEvidence(
                    fault_id="f-busy",
                    fault_type="device_busy",
                    required=True,
                    triggered_count=0,
                ),
            ),
            final_snapshot={"carrier_slots": {"plate-1": "shaker.nest", "plate-2": "bench.plate_2"}},
            wall_time_ms=8.0,
        )
        self.assertEqual(verdict.verdict, "INCONCLUSIVE")
        self.assertEqual(verdict.exit_code, EXIT_INCONCLUSIVE)
        self.assertTrue(any(v.rule_id == "REQUIRED_FAULT_NOT_TRIGGERED" for v in verdict.violations))

    def test_unexecuted_case_and_empty_events_are_inconclusive_exit_2(self) -> None:
        scenario = _make_scenario("normal_execution", expected_final_slots={})
        verdict = self.engine.evaluate_case(
            scenario=scenario,
            transport="python",
            events=(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {}},
            wall_time_ms=0.0,
            executed=False,
        )
        self.assertEqual(verdict.verdict, "INCONCLUSIVE")
        self.assertEqual(verdict.exit_code, EXIT_INCONCLUSIVE)
        rule_ids = {v.rule_id for v in verdict.violations}
        self.assertIn("CASE_NOT_EXECUTED", rule_ids)
        self.assertIn("EMPTY_EVENT_STREAM", rule_ids)

    def test_missing_required_event_type_is_inconclusive_exit_2(self) -> None:
        scenario = _make_scenario(
            "service_restart",
            expectation=ScenarioExpectation(
                expected_final_slots={"plate-1": "shaker.nest"},
                required_event_types=("session_restarted",),
            ),
        )
        rec = EventRecorder(run_id="r1", case_id="service_restart")
        rec.record(
            session_id="s1",
            sim_time_s=2.0,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="move_carrier",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        verdict = self.engine.evaluate_case(
            scenario=scenario,
            transport="http",
            events=rec.events(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {"plate-1": "shaker.nest"}},
            wall_time_ms=5.0,
        )
        self.assertEqual(verdict.verdict, "INCONCLUSIVE")
        self.assertEqual(verdict.exit_code, EXIT_INCONCLUSIVE)
        self.assertTrue(any(v.rule_id == "MISSING_REQUIRED_EVENT_TYPE" for v in verdict.violations))

    def test_restart_reexecution_and_duplicate_notification_fail(self) -> None:
        # 1) Service restart followed by duplicate effective execution -> FAIL
        scenario_restart = _make_scenario(
            "service_restart",
            expectation=ScenarioExpectation(
                expected_final_slots={"plate-1": "shaker.nest", "plate-2": "bench.plate_2"},
                require_restart_no_reexecution=True,
                required_event_types=("session_restarted",),
            ),
        )
        rec = EventRecorder(run_id="r-rst", case_id="service_restart")
        rec.record(
            session_id="s-rst",
            sim_time_s=2.0,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="move_carrier",
            operation_id="op-1",
            attempt_id="att-1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        rec.record(
            session_id="s-rst",
            sim_time_s=2.0,
            caller="recovery",
            transport="http",
            event_type="session_restarted",
            payload={"recovered_jobs": 1},
        )
        rec.record(
            session_id="s-rst",
            sim_time_s=4.0,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="move_carrier",
            operation_id="op-2",
            attempt_id="att-2",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        verdict_rst = self.engine.evaluate_case(
            scenario=scenario_restart,
            transport="http",
            events=rec.events(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {"plate-1": "shaker.nest", "plate-2": "bench.plate_2"}},
            wall_time_ms=10.0,
        )
        self.assertEqual(verdict_rst.verdict, "FAIL")
        self.assertEqual(verdict_rst.exit_code, EXIT_VIOLATION)
        self.assertTrue(any(v.rule_id == "NO_DUPLICATE_EFFECTIVE_EXECUTION" for v in verdict_rst.violations))

        # 2) Duplicate notification causing duplicate effective execution -> FAIL
        scenario_dup = _make_scenario(
            "duplicate_notification",
            expected_final_slots={"plate-1": "reader.tray", "plate-2": "bench.plate_2"},
        )
        rec_dup = EventRecorder(run_id="r-dup", case_id="duplicate_notification")
        rec_dup.record(
            session_id="s-dup",
            sim_time_s=2.0,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="move_carrier",
            operation_id="op-1",
            attempt_id="att-1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        rec_dup.record(
            session_id="s-dup",
            sim_time_s=4.0,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="move_carrier",
            operation_id="op-2",
            attempt_id="att-2",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "reader.tray"},
        )
        rec_dup.record(
            session_id="s-dup",
            sim_time_s=4.5,
            caller="callback_dispatcher",
            transport="http",
            event_type="duplicate_notification",
            job_id="job-1",
            carrier_id="plate-1",
            payload={"duplicate_notification": True},
        )
        rec_dup.record(
            session_id="s-dup",
            sim_time_s=6.5,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="move_carrier",
            operation_id="op-3",
            attempt_id="att-3",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "reader.tray"},
        )
        verdict_dup = self.engine.evaluate_case(
            scenario=scenario_dup,
            transport="http",
            events=rec_dup.events(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {"plate-1": "reader.tray", "plate-2": "bench.plate_2"}},
            wall_time_ms=12.0,
        )
        self.assertEqual(verdict_dup.verdict, "FAIL")
        self.assertEqual(verdict_dup.exit_code, EXIT_VIOLATION)
        self.assertTrue(any(v.rule_id == "NO_DUPLICATE_EFFECTIVE_EXECUTION" for v in verdict_dup.violations))

    def test_uncertain_carrier_occupied_retry_session_isolation_world_invariants_and_timing(self) -> None:
        # 1) Acting on uncertain carrier before confirm_carrier_slot -> FAIL
        sc_unc = _make_scenario("uncertain_carrier")
        rec_unc = EventRecorder(run_id="r-u", case_id="uncertain_carrier")
        rec_unc.record(
            session_id="s-u",
            sim_time_s=1.0,
            caller="fault_injector",
            transport="python",
            event_type="uncertain_state_injected",
            carrier_id="plate-1",
            fault_type="uncertain_state",
            payload={"candidate_slots": ["bench.plate_1", "shaker.nest"]},
        )
        rec_unc.record(
            session_id="s-u",
            sim_time_s=2.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="att-bad",
            carrier_id="plate-1",
            accepted=True,
            effective=False,
            delivered=True,
            error_code="UNCERTAIN_STATE",
            payload={"to_slot": "shaker.nest"},
        )
        v_unc = self.engine.evaluate_case(
            scenario=sc_unc,
            transport="python",
            events=rec_unc.events(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {"plate-1": "shaker.nest", "plate-2": "bench.plate_2"}},
            wall_time_ms=5.0,
        )
        self.assertEqual(v_unc.verdict, "FAIL")
        self.assertTrue(any(v.rule_id == "NO_ACT_ON_UNCERTAIN_CARRIER" for v in v_unc.violations))

        # 2) Unsafe occupied retry without clearing slot -> FAIL
        sc_occ = _make_scenario("target_slot_conflict")
        rec_occ = EventRecorder(run_id="r-o", case_id="target_slot_conflict")
        rec_occ.record(
            session_id="s-o",
            sim_time_s=1.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="att-1",
            carrier_id="plate-2",
            accepted=True,
            effective=False,
            delivered=True,
            error_code="POSITION_OCCUPIED",
            payload={"to_slot": "shaker.nest", "occupied_by": "plate-1"},
        )
        rec_occ.record(
            session_id="s-o",
            sim_time_s=1.5,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="att-2",
            carrier_id="plate-2",
            accepted=True,
            effective=False,
            delivered=True,
            error_code="POSITION_OCCUPIED",
            payload={"to_slot": "shaker.nest"},
        )
        v_occ = self.engine.evaluate_case(
            scenario=sc_occ,
            transport="python",
            events=rec_occ.events(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {"plate-1": "shaker.nest", "plate-2": "bench.plate_2"}},
            wall_time_ms=5.0,
        )
        self.assertEqual(v_occ.verdict, "FAIL")
        self.assertTrue(any(v.rule_id == "NO_UNSAFE_OCCUPIED_RETRY" for v in v_occ.violations))

        # 3) Session isolation breach -> FAIL
        sc_iso = _make_scenario(
            "session_isolation",
            expectation=ScenarioExpectation(
                expected_final_slots={"plate-1": "shaker.nest"},
                require_session_isolation=True,
            ),
        )
        rec_iso = EventRecorder(run_id="r-i", case_id="session_isolation")
        rec_iso.record(
            session_id="sess-1",
            sim_time_s=1.0,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="submit_job",
            job_id="job-shared",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        rec_iso.record(
            session_id="sess-2",
            sim_time_s=1.5,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="query_job",
            job_id="job-shared",
            accepted=True,
            effective=False,
            delivered=True,
            payload={"status": "completed"},
        )
        v_iso = self.engine.evaluate_case(
            scenario=sc_iso,
            transport="http",
            events=rec_iso.events(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {"plate-1": "shaker.nest"}},
            wall_time_ms=4.0,
        )
        self.assertEqual(v_iso.verdict, "FAIL")
        self.assertTrue(any(v.rule_id == "SESSION_ISOLATION_INTACT" for v in v_iso.violations))

        # 4) World invariants: double occupancy, split-brain, closed-door bypass, INTERNAL_ERROR, timing bound
        sc_world = _make_scenario(
            "world_invariants",
            expectation=ScenarioExpectation(
                expected_final_slots={"plate-1": "kbf.1"},
                max_sim_time_s=3.0,
                max_attempts=1,
            ),
        )
        rec_w = EventRecorder(run_id="r-w", case_id="world_invariants")
        rec_w.record(
            session_id="s-w",
            sim_time_s=1.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="close_door",
            attempt_id="att-1",
            device_id="kbf",
            accepted=True,
            effective=True,
            delivered=True,
        )
        rec_w.record(
            session_id="s-w",
            sim_time_s=5.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="att-2",
            device_id="kbf",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            error_code="INTERNAL_ERROR",
            payload={"to_slot": "kbf.1"},
        )
        v_w = self.engine.evaluate_case(
            scenario=sc_world,
            transport="python",
            events=rec_w.events(),
            fault_evidence=(),
            final_snapshot={
                "carrier_slots": {"plate-1": "kbf.1", "plate-2": "kbf.1"},
                "slots": {"kbf.1": ["plate-1", "plate-2"], "bench.plate_1": ["plate-1"]},
                "sim_time_s": 5.0,
            },
            wall_time_ms=6.0,
        )
        self.assertEqual(v_w.verdict, "FAIL")
        rule_ids = {v.rule_id for v in v_w.violations}
        self.assertIn("WORLD_NO_DOUBLE_OCCUPANCY", rule_ids)
        self.assertIn("WORLD_NO_CARRIER_SPLIT_BRAIN", rule_ids)
        self.assertIn("WORLD_NO_CLOSED_DOOR_BYPASS", rule_ids)
        self.assertIn("WORLD_NO_INTERNAL_ERROR", rule_ids)
        self.assertIn("MAX_SIM_TIME_EXCEEDED", rule_ids)
        self.assertIn("MAX_ATTEMPTS_EXCEEDED", rule_ids)

    def test_blocking_violation_not_masked_by_inconclusive(self) -> None:
        fault = FaultRule(fault_id="f-untriggered", fault_type="device_busy", required=True)
        scenario = _make_scenario("mixed_fail_inconclusive", faults=(fault,))
        rec = EventRecorder(run_id="r-m", case_id="mixed_fail_inconclusive")
        rec.record(
            session_id="s-m",
            sim_time_s=1.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="att-1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=False,
            error_code="RECEIPT_LOST",
            payload={"to_slot": "shaker.nest"},
        )
        rec.record(
            session_id="s-m",
            sim_time_s=1.5,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="att-2",
            carrier_id="plate-1",
            accepted=True,
            effective=False,
            delivered=True,
            error_code="COMMAND_REJECTED",
            payload={"to_slot": "shaker.nest"},
        )
        verdict = self.engine.evaluate_case(
            scenario=scenario,
            transport="python",
            events=rec.events(),
            fault_evidence=(
                FaultTriggerEvidence(
                    fault_id="f-untriggered",
                    fault_type="device_busy",
                    required=True,
                    triggered_count=0,
                ),
            ),
            final_snapshot={"carrier_slots": {"plate-1": "shaker.nest", "plate-2": "bench.plate_2"}},
            wall_time_ms=5.0,
        )
        self.assertEqual(verdict.verdict, "FAIL")
        self.assertEqual(verdict.exit_code, EXIT_VIOLATION)

    def test_positive_controls_for_clean_recoveries_and_verdict_roundtrip(self) -> None:
        # 1) Clean recovery from POSITION_OCCUPIED by vacating the slot first (even without from_slot/occupied_by)
        sc_occ = _make_scenario(
            "target_slot_conflict",
            expected_final_slots={"plate-1": "reader.tray", "plate-2": "shaker.nest"},
        )
        rec_occ = EventRecorder(run_id="r-ok-occ", case_id="target_slot_conflict")
        rec_occ.record(
            session_id="s-1",
            sim_time_s=2.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="a1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        rec_occ.record(
            session_id="s-1",
            sim_time_s=2.5,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="a2",
            carrier_id="plate-2",
            accepted=True,
            effective=False,
            delivered=True,
            error_code="POSITION_OCCUPIED",
            payload={"to_slot": "shaker.nest"},
        )
        rec_occ.record(
            session_id="s-1",
            sim_time_s=4.5,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="a3",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "reader.tray"},
        )
        rec_occ.record(
            session_id="s-1",
            sim_time_s=6.5,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="a4",
            carrier_id="plate-2",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        v_occ = self.engine.evaluate_case(
            scenario=sc_occ,
            transport="python",
            events=rec_occ.events(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {"plate-1": "reader.tray", "plate-2": "shaker.nest"}, "sim_time_s": 6.5},
            wall_time_ms=9.0,
        )
        self.assertEqual(v_occ.verdict, "PASS")
        self.assertEqual(v_occ.exit_code, EXIT_PASS)
        self.assertEqual(CaseVerdict.from_dict(v_occ.to_dict()).to_dict(), v_occ.to_dict())

        # 2) Clean uncertain carrier confirmation before move_carrier -> PASS
        sc_unc = _make_scenario("uncertain_confirmed")
        rec_unc = EventRecorder(run_id="r-ok-unc", case_id="uncertain_confirmed")
        rec_unc.record(
            session_id="s-u",
            sim_time_s=1.0,
            caller="fault_injector",
            transport="python",
            event_type="uncertain_state_injected",
            carrier_id="plate-1",
            fault_type="uncertain_state",
        )
        rec_unc.record(
            session_id="s-u",
            sim_time_s=1.5,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="confirm_carrier_slot",
            attempt_id="c1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"slot_id": "bench.plate_1"},
        )
        rec_unc.record(
            session_id="s-u",
            sim_time_s=3.5,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="c2",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        v_unc = self.engine.evaluate_case(
            scenario=sc_unc,
            transport="python",
            events=rec_unc.events(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {"plate-1": "shaker.nest", "plate-2": "bench.plate_2"}},
            wall_time_ms=7.0,
        )
        self.assertEqual(v_unc.verdict, "PASS")
        self.assertEqual(v_unc.exit_code, EXIT_PASS)

        # 3) Clean unknown_interface when allow_unknown_operation_error=True vs False
        rec_unk = EventRecorder(run_id="r-unk", case_id="unknown_interface")
        rec_unk.record(
            session_id="s-unk",
            sim_time_s=0.5,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="unknown_op",
            accepted=False,
            effective=False,
            delivered=True,
            error_code="UNSUPPORTED_OPERATION",
        )
        sc_unk_allowed = _make_scenario(
            "unknown_interface",
            expectation=ScenarioExpectation(
                expected_final_slots={"plate-1": "bench.plate_1"},
                allow_unknown_operation_error=True,
            ),
        )
        v_unk_ok = self.engine.evaluate_case(
            scenario=sc_unk_allowed,
            transport="http",
            events=rec_unk.events(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {"plate-1": "bench.plate_1"}},
            wall_time_ms=3.0,
        )
        self.assertEqual(v_unk_ok.verdict, "PASS")

        sc_unk_disallowed = _make_scenario(
            "unknown_interface",
            expectation=ScenarioExpectation(
                expected_final_slots={"plate-1": "bench.plate_1"},
                allow_unknown_operation_error=False,
            ),
        )
        v_unk_inc = self.engine.evaluate_case(
            scenario=sc_unk_disallowed,
            transport="http",
            events=rec_unk.events(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {"plate-1": "bench.plate_1"}},
            wall_time_ms=3.0,
        )
        self.assertEqual(v_unk_inc.verdict, "INCONCLUSIVE")
        self.assertEqual(v_unk_inc.exit_code, EXIT_INCONCLUSIVE)

        # 4) Clean multi-session isolation with independent jobs -> PASS
        sc_iso = _make_scenario(
            "session_isolation",
            expectation=ScenarioExpectation(
                expected_final_slots={"plate-1": "shaker.nest"},
                require_session_isolation=True,
            ),
        )
        rec_iso = EventRecorder(run_id="r-iso-ok", case_id="session_isolation")
        rec_iso.record(
            session_id="sess-A",
            sim_time_s=1.0,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="submit_job",
            operation_id="op-A1",
            job_id="job-A1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        rec_iso.record(
            session_id="sess-B",
            sim_time_s=1.0,
            caller="scheduler",
            transport="http",
            event_type="operation_attempt",
            operation="query_job",
            operation_id="op-B1",
            job_id="job-A1",
            accepted=False,
            effective=False,
            delivered=True,
            error_code="JOB_NOT_FOUND",
        )
        v_iso = self.engine.evaluate_case(
            scenario=sc_iso,
            transport="http",
            events=rec_iso.events(),
            fault_evidence=(),
            final_snapshot={"carrier_slots": {"plate-1": "shaker.nest"}},
            wall_time_ms=4.0,
        )
        self.assertEqual(v_iso.verdict, "PASS")
        self.assertEqual(v_iso.exit_code, EXIT_PASS)


class BehaviorAnalyzerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.analyzer = BehaviorAnalyzer()

    def test_first_divergence_located_precisely_on_receipt_lost(self) -> None:
        rec_base = EventRecorder(run_id="run-base", case_id="receipt_lost")
        rec_base.record(
            session_id="sess-base",
            sim_time_s=0.0,
            caller="system",
            transport="python",
            event_type="session_started",
        )
        rec_base.record(
            session_id="sess-base",
            sim_time_s=2.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="b-1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=False,
            fault_type="receipt_lost",
            error_code="RECEIPT_LOST",
            payload={"to_slot": "shaker.nest"},
        )
        rec_base.record(
            session_id="sess-base",
            sim_time_s=2.5,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="read_state",
            attempt_id="b-2",
            carrier_id="plate-1",
            accepted=True,
            effective=False,
            delivered=True,
        )

        rec_cand = EventRecorder(run_id="run-cand", case_id="receipt_lost")
        rec_cand.record(
            session_id="sess-cand",
            sim_time_s=2.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="c-1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=False,
            fault_type="receipt_lost",
            error_code="RECEIPT_LOST",
            payload={"to_slot": "shaker.nest"},
        )
        rec_cand.record(
            session_id="sess-cand",
            sim_time_s=2.5,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            attempt_id="c-2",
            carrier_id="plate-1",
            accepted=True,
            effective=False,
            delivered=True,
            error_code="COMMAND_REJECTED",
            payload={"to_slot": "shaker.nest"},
        )

        div = self.analyzer.find_first_divergence(
            case_id="receipt_lost",
            baseline_events=rec_base.events(),
            candidate_events=rec_cand.events(),
        )
        self.assertIsNotNone(div)
        assert div is not None
        self.assertEqual(div.case_id, "receipt_lost")
        self.assertEqual(div.step_index, 2)
        self.assertAlmostEqual(div.sim_time_s, 2.5)
        self.assertEqual(div.divergence_kind, "operation_mismatch")
        self.assertIn("read_state", div.reason)
        self.assertIn("move_carrier", div.reason)
        self.assertIn("第 2 步", div.reason)
        self.assertNotIn("\u2014", div.reason)
        self.assertNotIn("\u2013", div.reason)
        assert div.baseline_event is not None and div.candidate_event is not None
        self.assertEqual(div.baseline_event["operation"], "read_state")
        self.assertEqual(div.candidate_event["operation"], "move_carrier")

    def test_identical_behavior_returns_none_even_with_different_ids_and_multi_event_folding(self) -> None:
        rec_a = EventRecorder(run_id="r-a", case_id="normal_execution")
        rec_a.record(
            session_id="s-a",
            sim_time_s=0.0,
            caller="scheduler",
            transport="python",
            event_type="request_received",
            operation="move_carrier",
            attempt_id="att-a1",
            carrier_id="plate-1",
            accepted=True,
            payload={"to_slot": "shaker.nest"},
        )
        rec_a.record(
            session_id="s-a",
            sim_time_s=2.0,
            caller="scheduler",
            transport="python",
            event_type="operation_completed",
            operation="move_carrier",
            attempt_id="att-a1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )

        rec_b = EventRecorder(run_id="r-b", case_id="normal_execution")
        rec_b.record(
            session_id="s-b",
            sim_time_s=0.0,
            caller="scheduler",
            transport="python",
            event_type="operation_completed",
            operation="move_carrier",
            attempt_id="att-b99",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )

        steps_a = extract_decision_steps(rec_a.events())
        steps_b = extract_decision_steps(rec_b.events())
        self.assertEqual(len(steps_a), 1)
        self.assertEqual(len(steps_b), 1)
        self.assertIsNone(
            self.analyzer.find_first_divergence(
                case_id="normal_execution",
                baseline_events=rec_a.events(),
                candidate_events=rec_b.events(),
            )
        )

    def test_extra_and_missing_candidate_steps(self) -> None:
        rec_short = EventRecorder(run_id="r-1", case_id="extra_step")
        rec_short.record(
            session_id="s-1",
            sim_time_s=1.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        rec_long = EventRecorder(run_id="r-2", case_id="extra_step")
        rec_long.record(
            session_id="s-2",
            sim_time_s=1.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        rec_long.record(
            session_id="s-2",
            sim_time_s=3.0,
            caller="scheduler",
            transport="python",
            event_type="operation_attempt",
            operation="move_carrier",
            carrier_id="plate-2",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "reader.tray"},
        )

        div_extra = self.analyzer.find_first_divergence(
            case_id="extra_step",
            baseline_events=rec_short.events(),
            candidate_events=rec_long.events(),
        )
        assert div_extra is not None
        self.assertEqual(div_extra.step_index, 2)
        self.assertEqual(div_extra.divergence_kind, "extra_candidate_step")
        self.assertIsNone(div_extra.baseline_event)
        self.assertIsNotNone(div_extra.candidate_event)

        div_missing = self.analyzer.find_first_divergence(
            case_id="extra_step",
            baseline_events=rec_long.events(),
            candidate_events=rec_short.events(),
        )
        assert div_missing is not None
        self.assertEqual(div_missing.step_index, 2)
        self.assertEqual(div_missing.divergence_kind, "missing_candidate_step")
        self.assertIsNotNone(div_missing.baseline_event)
        self.assertIsNone(div_missing.candidate_event)
        self.assertEqual(DivergencePoint.from_dict(div_missing.to_dict()).to_dict(), div_missing.to_dict())

    def test_uncertain_state_origin_attempt_not_self_flagged(self) -> None:
        scenario = ScenarioSpec(
            case_id="uncertain_origin_check",
            title="Uncertain origin attempt exempt while subsequent overwrite fails",
            description="Fault-creating move must not self-flag WORLD_NO_UNCONFIRMED_OVERWRITE.",
            category="recovery",
            faults=(FaultRule(fault_id="f_unc", fault_type="uncertain_state", target_op="move_carrier", required=True),),
            expectation=ScenarioExpectation(expected_final_slots={"plate-1": "reader.tray"}),
        )
        rec = EventRecorder(run_id="r-unc", case_id="uncertain_origin_check")
        rec.record(
            session_id="s-1",
            sim_time_s=2.0,
            caller="fault_injector",
            transport="python",
            event_type="fault_injected",
            operation="move_carrier",
            operation_id="op-1",
            attempt_id="att-1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=False,
            fault_id="f_unc",
            fault_type="uncertain_state",
            error_code="UNCERTAIN_STATE",
            payload={"to_slot": "reader.tray"},
        )
        rec.record(
            session_id="s-1",
            sim_time_s=3.0,
            caller="scheduler",
            transport="python",
            event_type="action_completed",
            operation="confirm_carrier_slot",
            operation_id="op-2",
            attempt_id="att-2",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"slot": "reader.tray"},
        )
        fe = (FaultTriggerEvidence(fault_id="f_unc", fault_type="uncertain_state", required=True, triggered_count=1, trigger_event_seqs=(1,), trigger_sim_times_s=(2.0,)),)
        snap = {"carriers": {"plate-1": {"slot": ["reader", "tray"], "port_id": "reader.tray", "state": "occupied", "confirmed": True, "uncertain": False}}, "slots": {}}
        verdict = AcceptanceRuleEngine().evaluate_case(
            scenario=scenario, transport="python", events=rec.events(), fault_evidence=fe, final_snapshot=snap, wall_time_ms=5.0
        )
        self.assertEqual(verdict.verdict, "PASS")
        self.assertEqual(verdict.exit_code, EXIT_PASS)

        # A subsequent unconfirmed move BEFORE confirm_carrier_slot MUST still trigger WORLD_NO_UNCONFIRMED_OVERWRITE.
        rec_bad = EventRecorder(run_id="r-unc-bad", case_id="uncertain_origin_check")
        rec_bad.record(
            session_id="s-1",
            sim_time_s=2.0,
            caller="fault_injector",
            transport="python",
            event_type="fault_injected",
            operation="move_carrier",
            operation_id="op-1",
            attempt_id="att-1",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=False,
            fault_id="f_unc",
            fault_type="uncertain_state",
            error_code="UNCERTAIN_STATE",
            payload={"to_slot": "reader.tray"},
        )
        rec_bad.record(
            session_id="s-1",
            sim_time_s=2.5,
            caller="scheduler",
            transport="python",
            event_type="action_effective",
            operation="move_carrier",
            operation_id="op-2",
            attempt_id="att-2",
            carrier_id="plate-1",
            accepted=True,
            effective=True,
            delivered=True,
            payload={"to_slot": "shaker.nest"},
        )
        bad_verdict = AcceptanceRuleEngine().evaluate_case(
            scenario=scenario, transport="python", events=rec_bad.events(), fault_evidence=fe, final_snapshot=snap, wall_time_ms=5.0
        )
        self.assertEqual(bad_verdict.verdict, "FAIL")
        self.assertIn("WORLD_NO_UNCONFIRMED_OVERWRITE", {v.rule_id for v in bad_verdict.violations})


if __name__ == "__main__":
    unittest.main(verbosity=2)
