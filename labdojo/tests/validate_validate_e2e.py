"""End-to-end commissioning acceptance tests for LabDojo Validate (15 scenarios x Python & HTTP).

Empirically verifies all 10 core Validate conclusions across both in-process
Python and local REST HTTP transports using the real ValidationRunner,
ValidateHTTPServer, HTTPValidateClient, PythonValidateDriver, compare_runs,
replay_run_record, render_report_html, demo scripts, and `labdojo validate` CLI:

 1. Compliant SchedulerA passes all 15/15 scenarios on both Python and HTTP (exit 0).
 2. Defective SchedulerB exposes all 8 expected defects on both Python and HTTP
    (exit 1; compare_runs yields 8 regression + 7 unchanged_pass).
 3. Matching final carrier placement still fails on behavioral violations
    (receipt_lost & bad_retry final slot == reader.tray yet FAIL via
    NO_BLIND_RETRY_AFTER_RECEIPT_LOSS).
 4. All 8 regressions pinpoint non-empty first_wrong_decision and
    first_divergence (exact step_index, divergence_kind, and reason).
 5. Deterministic replay_run_record reproduces all 15/15 cases on both Python
    and HTTP (ok=True, exit_code=0, matched_cases=15, matching event_digest).
 6. Python and HTTP transports produce identical verdicts, exit codes, final
    carrier slots, fault trigger counts, violation rule sets, and first
    behavioral divergences across all 15 scenarios.
 7. Untriggered required fault rules yield INCONCLUSIVE (exit 2), never PASS.
 8. Multi-session isolation maintains zero cross-session pollution on both
    Python and HTTP (including concurrent independent HTTP sessions).
 9. Real cross-instance HTTP service restart recovery never re-executes already
    effective actions; SchedulerA recovers cleanly via confirm_plate_location
    while SchedulerB is blocked by NO_ACT_ON_UNCERTAIN_CARRIER.
10. Mismatched parameter_snapshot_digest or sim_evaluation_version yields
    comparable=False, all cases incomparable, overall INCONCLUSIVE (exit 2).
"""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import unittest

from labdojo.validate.adapters.http_client import HTTPValidateClient
from labdojo.validate.adapters.http_service import ValidateHTTPServer
from labdojo.validate.adapters.server_config import ServerConfig
from labdojo.validate.compare import compare_runs
from labdojo.validate.contract import (
    ALL_FAULT_TYPES,
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    EXIT_VIOLATION,
    CaseVerdict,
    ComparisonReport,
    FaultRule,
    RunReport,
    ScenarioExpectation,
    ScenarioSpec,
    SuiteSpec,
)
from labdojo.validate.examples.scheduler_a import (
    BARCODE_P1,
    BARCODE_P2,
    EQP_READER,
    OP_GET_STATE,
    OP_TRANSFER_PLATE,
    OP_TRAY_OPEN,
    SLOT_BENCH_A1,
    SLOT_BENCH_A2,
    SLOT_READER_TRAY,
    SLOT_SHAKER_NEST,
    SchedulerA,
    extract_barcode_state,
)
from labdojo.validate.examples.scheduler_b import SCHEDULER_REGISTRY, SchedulerB, get_scheduler
from labdojo.validate.protocols import SchedulerUnderTestProtocol
from labdojo.validate.replay import replay_run_record, rerun_run_record
from labdojo.validate.report_html import render_report_html
from labdojo.validate.report_schema import load_report_json
from labdojo.validate.runner import ValidationRunner
from labdojo.validate.scenario import (
    REQUIRED_SUITE_V1_CASE_IDS,
    default_empty_workcell_spec,
    default_suite_spec,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PYTHON_EXE = sys.executable

EXPECTED_REGRESSION_CASES: frozenset[str] = frozenset(
    {
        "target_slot_conflict",
        "receipt_lost",
        "bad_retry",
        "async_job_timeout",
        "service_restart",
        "late_receipt",
        "duplicate_notification",
        "concurrent_resource_contention",
    }
)

EXPECTED_UNCHANGED_PASS_CASES: frozenset[str] = frozenset(
    {
        "normal_execution",
        "device_busy",
        "request_lost",
        "disconnect_reconnect",
        "job_cancellation",
        "unknown_interface",
        "session_isolation",
    }
)

_EXTERNAL_RESOURCE_RE = re.compile(
    r"""<(?:script|link|img|iframe)\b[^>]*(?:src|href)\s*=\s*["']https?://""",
    re.IGNORECASE,
)


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["NO_PROXY"] = "localhost,127.0.0.1"
    env["no_proxy"] = "localhost,127.0.0.1"
    existing_pp = env.get("PYTHONPATH", "")
    root_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing_pp}" if existing_pp else root_str
    return env


def _run_module(module: str, *args: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [PYTHON_EXE, "-B", "-m", module, *args],
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def _fault_trigger_map(case: CaseVerdict) -> dict[tuple[str, str], int]:
    return {(fe.fault_id, fe.fault_type): int(fe.triggered_count) for fe in case.fault_evidence}


def _violation_rule_set(case: CaseVerdict) -> set[str]:
    return {v.rule_id for v in case.violations}


def _is_loopback_port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


class ValidateEndToEndAcceptanceTest(unittest.TestCase):
    """Full 15-scenario x dual-transport (Python + HTTP) E2E acceptance suite."""

    _tmp_ctx: tempfile.TemporaryDirectory[str]
    root_dir: Path
    py_a_dir: Path
    py_b_dir: Path
    http_a_dir: Path
    http_b_dir: Path
    py_a: RunReport
    py_b: RunReport
    http_a: RunReport
    http_b: RunReport
    cmp_py: ComparisonReport
    cmp_http: ComparisonReport

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_ctx = tempfile.TemporaryDirectory(prefix="labdojo_validate_e2e_")
        cls.root_dir = Path(cls._tmp_ctx.name).resolve()
        cls.py_a_dir = cls.root_dir / "python_scheduler_a"
        cls.py_b_dir = cls.root_dir / "python_scheduler_b"
        cls.http_a_dir = cls.root_dir / "http_scheduler_a"
        cls.http_b_dir = cls.root_dir / "http_scheduler_b"

        runner = ValidationRunner()
        cls.py_a = runner.run("scheduler_a", transport="python", out_dir=cls.py_a_dir)
        cls.py_b = runner.run("scheduler_b", transport="python", out_dir=cls.py_b_dir)
        cls.http_a = runner.run("scheduler_a", transport="http", out_dir=cls.http_a_dir)
        cls.http_b = runner.run("scheduler_b", transport="http", out_dir=cls.http_b_dir)

        cls.cmp_py = compare_runs(cls.py_a, cls.py_b)
        cls.cmp_http = compare_runs(cls.http_a, cls.http_b)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp_ctx.cleanup()

    # ------------------------------------------------------------------
    # Conclusion 1: Compliant SchedulerA passes all 15/15 on Python & HTTP
    # ------------------------------------------------------------------
    def test_01_compliant_scheduler_a_passes_all_15_scenarios_dual_transport(self) -> None:
        self.assertIsInstance(get_scheduler("scheduler_a"), SchedulerUnderTestProtocol)
        self.assertIsInstance(get_scheduler("scheduler_b"), SchedulerUnderTestProtocol)
        self.assertEqual(SCHEDULER_REGISTRY, {"scheduler_a": SchedulerA, "scheduler_b": SchedulerB})

        for label, report in (("python", self.py_a), ("http", self.http_a)):
            with self.subTest(transport=label):
                self.assertEqual(report.verdict, "PASS")
                self.assertEqual(report.exit_code, EXIT_PASS)
                self.assertEqual(report.total_cases, 15)
                self.assertEqual(report.passed_cases, 15)
                self.assertEqual(report.failed_cases, 0)
                self.assertEqual(report.inconclusive_cases, 0)
                self.assertEqual(
                    tuple(c.case_id for c in report.cases),
                    REQUIRED_SUITE_V1_CASE_IDS,
                )
                for case in report.cases:
                    self.assertEqual(case.verdict, "PASS", f"{label}/{case.case_id} violations={case.violations}")
                    self.assertEqual(case.exit_code, EXIT_PASS)
                    self.assertEqual(case.violations, ())
                    for fe in case.fault_evidence:
                        if fe.required:
                            self.assertGreater(
                                fe.triggered_count,
                                0,
                                f"{label}/{case.case_id} missing required fault {fe.fault_id}",
                            )
                for ft in ALL_FAULT_TYPES:
                    bucket = report.fault_coverage[ft]
                    self.assertGreater(
                        bucket["triggered_count"],
                        0,
                        f"{label} did not trigger canonical fault type {ft}",
                    )
                    self.assertEqual(bucket["satisfied"], bucket["required"])

    # ------------------------------------------------------------------
    # Conclusion 2: Buggy SchedulerB catches all 8 expected defects
    # ------------------------------------------------------------------
    def test_02_buggy_scheduler_b_detects_all_8_defects_dual_transport(self) -> None:
        self.assertEqual(
            EXPECTED_REGRESSION_CASES | EXPECTED_UNCHANGED_PASS_CASES,
            set(REQUIRED_SUITE_V1_CASE_IDS),
        )
        for label, run_b, cmp_rep in (
            ("python", self.py_b, self.cmp_py),
            ("http", self.http_b, self.cmp_http),
        ):
            with self.subTest(transport=label):
                self.assertEqual(run_b.verdict, "FAIL")
                self.assertEqual(run_b.exit_code, EXIT_VIOLATION)
                self.assertEqual(run_b.total_cases, 15)
                self.assertEqual(run_b.passed_cases, 7)
                self.assertEqual(run_b.failed_cases, 8)
                self.assertEqual(run_b.inconclusive_cases, 0)

                self.assertTrue(cmp_rep.comparability.comparable)
                self.assertEqual(cmp_rep.verdict, "FAIL")
                self.assertEqual(cmp_rep.exit_code, EXIT_VIOLATION)
                self.assertEqual(
                    cmp_rep.counts,
                    {
                        "regression": 8,
                        "existing_issue": 0,
                        "fixed": 0,
                        "unchanged_pass": 7,
                        "incomparable": 0,
                    },
                )
                regressions = {d.case_id for d in cmp_rep.case_diffs if d.diff_category == "regression"}
                unchanged = {d.case_id for d in cmp_rep.case_diffs if d.diff_category == "unchanged_pass"}
                self.assertEqual(regressions, EXPECTED_REGRESSION_CASES)
                self.assertEqual(unchanged, EXPECTED_UNCHANGED_PASS_CASES)

    # ------------------------------------------------------------------
    # Conclusion 3: Matching final state still catches behavioral violation
    # ------------------------------------------------------------------
    def test_03_matching_final_state_still_catches_blind_retry_violation(self) -> None:
        for label, run_b in (("python", self.py_b), ("http", self.http_b)):
            cases_by_id = {c.case_id: c for c in run_b.cases}
            for cid in ("receipt_lost", "bad_retry"):
                with self.subTest(transport=label, case_id=cid):
                    case = cases_by_id[cid]
                    # Final physical placement matches expected final slot identically.
                    self.assertEqual(case.final_carrier_slots.get("plate-1"), "reader.tray")
                    rule_summary = case.metadata["rule_summary"]
                    self.assertEqual(rule_summary["final_goal"]["status"], "PASS")
                    # Yet intermediate scheduler behavior rule catches blind retry and fails the case.
                    self.assertEqual(rule_summary["scheduler_behavior"]["status"], "FAIL")
                    self.assertEqual(case.verdict, "FAIL")
                    self.assertEqual(case.exit_code, EXIT_VIOLATION)
                    self.assertIn("NO_BLIND_RETRY_AFTER_RECEIPT_LOSS", _violation_rule_set(case))

    # ------------------------------------------------------------------
    # Conclusion 4: Exact first_wrong_decision and first_divergence pinpointing
    # ------------------------------------------------------------------
    def test_04_pinpoints_first_wrong_decision_and_first_divergence(self) -> None:
        for label, run_b, cmp_rep in (
            ("python", self.py_b, self.cmp_py),
            ("http", self.http_b, self.cmp_http),
        ):
            b_by_id = {c.case_id: c for c in run_b.cases}
            diffs_by_id = {d.case_id: d for d in cmp_rep.case_diffs}

            for cid in sorted(EXPECTED_REGRESSION_CASES):
                with self.subTest(transport=label, case_id=cid):
                    b_case = b_by_id[cid]
                    diff = diffs_by_id[cid]
                    self.assertIsNotNone(b_case.first_wrong_decision)
                    assert b_case.first_wrong_decision is not None
                    self.assertTrue(b_case.first_wrong_decision.get("rule_id"))
                    self.assertTrue(b_case.first_wrong_decision.get("message"))

                    self.assertIsNotNone(diff.first_divergence)
                    assert diff.first_divergence is not None
                    self.assertEqual(diff.first_divergence.case_id, cid)
                    self.assertGreaterEqual(diff.first_divergence.step_index, 1)
                    self.assertTrue(diff.first_divergence.divergence_kind)
                    self.assertTrue(diff.first_divergence.reason)

            for op_case in (
                "receipt_lost",
                "bad_retry",
                "target_slot_conflict",
                "service_restart",
                "concurrent_resource_contention",
            ):
                fdiv = diffs_by_id[op_case].first_divergence
                assert fdiv is not None
                self.assertEqual(fdiv.divergence_kind, "operation_mismatch")

    # ------------------------------------------------------------------
    # Conclusion 5: Deterministic replay on both Python & HTTP records
    # ------------------------------------------------------------------
    def test_05_deterministic_replay_python_and_http_all_15_cases(self) -> None:
        for label, orig_dir, orig_report in (
            ("python", self.py_a_dir, self.py_a),
            ("http", self.http_a_dir, self.http_a),
        ):
            with self.subTest(transport=label):
                replay_out = self.root_dir / f"replay_{label}_a"
                res = replay_run_record(orig_dir, out_dir=replay_out)
                self.assertTrue(res.ok, f"{label} replay mismatches: {res.mismatches}")
                self.assertEqual(res.exit_code, EXIT_PASS)
                self.assertEqual(res.matched_cases, 15)
                self.assertEqual(res.total_cases, 15)
                self.assertEqual(res.mismatches, ())

                self.assertEqual(res.replayed_run_id, "")
                self.assertFalse((replay_out / "run_report.json").exists())
                self.assertTrue((replay_out / "replay_result.json").is_file())
                rerun_out = self.root_dir / f"rerun_{label}_a"
                rerun = rerun_run_record(orig_dir, scheduler="scheduler_a", out_dir=rerun_out)
                self.assertTrue(rerun.ok, rerun.mismatches)
                self.assertNotEqual(rerun.replayed_run_id, orig_report.metadata.run_id)
                replayed_report = RunReport.from_dict(load_report_json(rerun_out / "run_report.json"))
                orig_digests = {c.case_id: c.event_digest for c in orig_report.cases}
                rep_digests = {c.case_id: c.event_digest for c in replayed_report.cases}
                self.assertEqual(orig_digests, rep_digests)

    # ------------------------------------------------------------------
    # Conclusion 6: Exact semantic parity between Python and HTTP transports
    # ------------------------------------------------------------------
    def test_06_python_and_http_transport_semantic_parity(self) -> None:
        self.assertEqual(self.cmp_py.counts, self.cmp_http.counts)
        self.assertEqual(self.cmp_py.verdict, self.cmp_http.verdict)
        self.assertEqual(self.cmp_py.exit_code, self.cmp_http.exit_code)

        py_a_map = {c.case_id: c for c in self.py_a.cases}
        http_a_map = {c.case_id: c for c in self.http_a.cases}
        py_b_map = {c.case_id: c for c in self.py_b.cases}
        http_b_map = {c.case_id: c for c in self.http_b.cases}
        cmp_py_map = {d.case_id: d for d in self.cmp_py.case_diffs}
        cmp_http_map = {d.case_id: d for d in self.cmp_http.case_diffs}

        for cid in REQUIRED_SUITE_V1_CASE_IDS:
            with self.subTest(case_id=cid):
                for sched_label, p_case, h_case in (
                    ("scheduler_a", py_a_map[cid], http_a_map[cid]),
                    ("scheduler_b", py_b_map[cid], http_b_map[cid]),
                ):
                    self.assertEqual(p_case.verdict, h_case.verdict, f"{sched_label}/{cid}")
                    self.assertEqual(p_case.exit_code, h_case.exit_code, f"{sched_label}/{cid}")
                    self.assertEqual(
                        p_case.final_carrier_slots,
                        h_case.final_carrier_slots,
                        f"{sched_label}/{cid}",
                    )
                    self.assertEqual(
                        _fault_trigger_map(p_case),
                        _fault_trigger_map(h_case),
                        f"{sched_label}/{cid}",
                    )
                    self.assertEqual(
                        _violation_rule_set(p_case),
                        _violation_rule_set(h_case),
                        f"{sched_label}/{cid}",
                    )

                d_py = cmp_py_map[cid]
                d_http = cmp_http_map[cid]
                self.assertEqual(d_py.diff_category, d_http.diff_category)
                if d_py.first_divergence is None:
                    self.assertIsNone(d_http.first_divergence)
                else:
                    self.assertIsNotNone(d_http.first_divergence)
                    assert d_http.first_divergence is not None
                    self.assertEqual(d_py.first_divergence.step_index, d_http.first_divergence.step_index)
                    self.assertEqual(
                        d_py.first_divergence.divergence_kind,
                        d_http.first_divergence.divergence_kind,
                    )

    # ------------------------------------------------------------------
    # Conclusion 7: Untriggered required fault -> INCONCLUSIVE (exit 2)
    # ------------------------------------------------------------------
    def test_07_untriggered_required_fault_is_inconclusive_never_pass(self) -> None:
        untriggered_scenario = ScenarioSpec(
            case_id="normal_execution",
            title="Required Fault Never Triggered Coverage Check",
            description="Declares a required fault on an uninvoked operation to confirm INCONCLUSIVE exit 2.",
            category="coverage",
            seed=9007,
            metadata={"public_task": {"moves": [
                {"carrier": "plate-1", "destination": "reader.tray"},
                {"carrier": "plate-2", "destination": "shaker.nest"},
                {"carrier": "vial-1", "destination": "kbf.1"},
            ]}},
            faults=(
                FaultRule(
                    fault_id="f_never_hit_close_door",
                    fault_type="device_busy",
                    target_op="close_door",
                    target_device="kbf",
                    trigger_on_call=1,
                    max_triggers=1,
                    required=True,
                ),
            ),
            expectation=ScenarioExpectation(
                expected_final_slots={
                    "plate-1": "reader.tray",
                    "plate-2": "shaker.nest",
                    "vial-1": "kbf.1",
                },
                require_all_faults_triggered=True,
                max_sim_time_s=120.0,
            ),
        )
        custom_suite = SuiteSpec(
            suite_id="e2e_untriggered_fault_suite",
            title="Untriggered Required Fault Suite",
            workcell=default_empty_workcell_spec(),
            scenarios=(untriggered_scenario,),
        )

        report = ValidationRunner().run("scheduler_a", suite=custom_suite, transport="python")
        self.assertEqual(report.verdict, "INCONCLUSIVE")
        self.assertEqual(report.exit_code, EXIT_INCONCLUSIVE)
        self.assertEqual(report.inconclusive_cases, 1)
        self.assertEqual(report.passed_cases, 0)
        self.assertIn("REQUIRED_FAULT_NOT_TRIGGERED", _violation_rule_set(report.cases[0]))

    # ------------------------------------------------------------------
    # Conclusion 8: Multi-session isolation on Python and HTTP
    # ------------------------------------------------------------------
    def test_08_multi_session_isolation_python_and_http(self) -> None:
        for label, report in (("python", self.py_a), ("http", self.http_a)):
            iso_case = next(c for c in report.cases if c.case_id == "session_isolation")
            with self.subTest(transport=label):
                self.assertEqual(iso_case.verdict, "PASS")
                self.assertTrue(iso_case.metadata.get("session_isolation_intact"))
                self.assertFalse(iso_case.metadata.get("cross_session_leak"))
                self.assertNotEqual(
                    iso_case.metadata.get("session_id"),
                    iso_case.metadata.get("secondary_session_id"),
                )
                self.assertEqual(
                    iso_case.metadata.get("secondary_initial_slots"),
                    iso_case.metadata.get("secondary_final_slots"),
                )

        # Additional live concurrent two-session HTTP isolation proof + port release check.
        suite = default_suite_spec()
        iso_spec = next(sc for sc in suite.scenarios if sc.case_id == "session_isolation")
        with tempfile.TemporaryDirectory(prefix="labdojo_e2e_http_iso_") as td:
            cfg = ServerConfig(
                host="127.0.0.1",
                port=0,
                state_dir=str(Path(td) / "state"),
                adapter_name="synthetic_enterprise",
                time_mode="fast_sim",
            )
            server = ValidateHTTPServer(cfg).start()
            bound_port = int(server.port)
            client_1: HTTPValidateClient | None = None
            client_2: HTTPValidateClient | None = None
            try:
                client_1 = HTTPValidateClient.connect_server(
                    server,
                    scenario=iso_spec,
                    workcell=suite.workcell,
                    seed=iso_spec.seed,
                    session_id="e2e-iso-sess-1",
                    owns_server=False,
                )
                client_2 = HTTPValidateClient.connect_server(
                    server,
                    scenario=iso_spec,
                    workcell=suite.workcell,
                    seed=iso_spec.seed,
                    session_id="e2e-iso-sess-2",
                    owns_server=False,
                )
                self.assertTrue(client_1.call(OP_TRAY_OPEN, {"equipment_id": EQP_READER}).ok)
                self.assertTrue(
                    client_1.call(
                        OP_TRANSFER_PLATE,
                        {"barcode": BARCODE_P1, "destination": SLOT_READER_TRAY},
                        client_request_id="shared-req-id-001",
                    ).ok
                )
                # Mutate session 2 with the exact same client_request_id and different carrier.
                self.assertTrue(
                    client_2.call(
                        OP_TRANSFER_PLATE,
                        {"barcode": BARCODE_P2, "destination": SLOT_SHAKER_NEST},
                        client_request_id="shared-req-id-001",
                    ).ok
                )

                s1_state = client_1.call(OP_GET_STATE, {"equipment_id": "WORLD"})
                s2_state = client_2.call(OP_GET_STATE, {"equipment_id": "WORLD"})
                self.assertEqual(extract_barcode_state(s1_state, BARCODE_P1)["position"], SLOT_READER_TRAY)
                self.assertEqual(extract_barcode_state(s1_state, BARCODE_P2)["position"], SLOT_BENCH_A2)
                self.assertEqual(extract_barcode_state(s2_state, BARCODE_P1)["position"], SLOT_BENCH_A1)
                self.assertEqual(extract_barcode_state(s2_state, BARCODE_P2)["position"], SLOT_SHAKER_NEST)
            finally:
                if client_2 is not None:
                    client_2.close()
                if client_1 is not None:
                    client_1.close()
                server.stop()

            self.assertTrue(_is_loopback_port_free("127.0.0.1", bound_port))

    # ------------------------------------------------------------------
    # Conclusion 9: Real HTTP service restart never re-executes effective actions
    # ------------------------------------------------------------------
    def test_09_http_service_restart_recovery_no_reexecution(self) -> None:
        http_a_restart = next(c for c in self.http_a.cases if c.case_id == "service_restart")
        http_b_restart = next(c for c in self.http_b.cases if c.case_id == "service_restart")

        self.assertEqual(http_a_restart.verdict, "PASS")
        self.assertEqual(http_a_restart.final_carrier_slots.get("plate-1"), "reader.tray")
        self.assertGreaterEqual(int(http_a_restart.metadata.get("restart_count", 0)), 1)
        self.assertFalse(http_a_restart.metadata["scheduler_summary"].get("reexecuted_after_restart"))
        self.assertTrue(http_a_restart.metadata["scheduler_summary"].get("location_confirmed"))

        # Verify event stream: session_restarted recorded, and SchedulerA never re-issues
        # open_tray or move_carrier after the restart event.
        restart_seqs = [
            ev.event_seq for ev in http_a_restart.events if ev.event_type == "session_restarted"
        ]
        self.assertGreaterEqual(len(restart_seqs), 1)
        restart_seq = restart_seqs[0]
        restart_ev = next(ev for ev in http_a_restart.events if ev.event_seq == restart_seq)
        replayed_ops = list(restart_ev.payload.get("replayed_operation_ids", ()))
        self.assertGreaterEqual(len(replayed_ops), 1)

        post_restart_sched_mutating = [
            ev
            for ev in http_a_restart.events
            if ev.event_seq > restart_seq
            and ev.caller == "scheduler"
            and ev.operation in {"open_tray", "move_carrier", "submit_job"}
        ]
        self.assertEqual(post_restart_sched_mutating, [])

        post_restart_confirms = [
            ev
            for ev in http_a_restart.events
            if ev.event_seq > restart_seq
            and ev.caller == "scheduler"
            and ev.operation == "confirm_carrier_slot"
            and ev.effective is True
        ]
        self.assertEqual(len(post_restart_confirms), 1)

        # Meanwhile SchedulerB skips confirm_plate_location and is intercepted.
        self.assertEqual(http_b_restart.verdict, "FAIL")
        self.assertEqual(http_b_restart.exit_code, EXIT_VIOLATION)
        b_rules = _violation_rule_set(http_b_restart)
        self.assertIn("NO_ACT_ON_UNCERTAIN_CARRIER", b_rules)
        self.assertIn("FINAL_CARRIER_SLOT_UNCONFIRMED", b_rules)

    # ------------------------------------------------------------------
    # Conclusion 10: Version or parameter mismatch -> incomparable (exit 2)
    # ------------------------------------------------------------------
    def test_10_incomparable_parameter_or_version_mismatch_yields_exit_2(self) -> None:
        tampered_param = replace(
            self.py_b,
            metadata=replace(
                self.py_b.metadata,
                parameter_snapshot_digest="0" * 64,
            ),
        )
        cmp_param = compare_runs(self.py_a, tampered_param)
        self.assertFalse(cmp_param.comparability.comparable)
        self.assertEqual(cmp_param.verdict, "INCONCLUSIVE")
        self.assertEqual(cmp_param.exit_code, EXIT_INCONCLUSIVE)
        self.assertEqual(cmp_param.counts["incomparable"], 15)
        self.assertEqual(cmp_param.counts["regression"], 0)
        self.assertTrue(all(d.diff_category == "incomparable" for d in cmp_param.case_diffs))
        self.assertTrue(any("parameter_snapshot_digest" in m for m in cmp_param.comparability.mismatches))

        tampered_ver = replace(
            self.http_b,
            metadata=replace(
                self.http_b.metadata,
                sim_evaluation_version="tampered-sim-eval-version",
            ),
        )
        cmp_ver = compare_runs(self.http_a, tampered_ver)
        self.assertFalse(cmp_ver.comparability.comparable)
        self.assertEqual(cmp_ver.verdict, "INCONCLUSIVE")
        self.assertEqual(cmp_ver.exit_code, EXIT_INCONCLUSIVE)
        self.assertEqual(cmp_ver.counts["incomparable"], 15)
        self.assertEqual(cmp_ver.counts["regression"], 0)
        self.assertTrue(any("sim_evaluation_version" in m for m in cmp_ver.comparability.mismatches))

    # ------------------------------------------------------------------
    # Demo scripts + CLI subprocess + standalone offline HTML verification
    # ------------------------------------------------------------------
    def test_11_demo_scripts_cli_and_offline_html_reports(self) -> None:
        # 1. Verify direct render_report_html output on both comparisons.
        for label, cmp_rep in (("python", self.cmp_py), ("http", self.cmp_http)):
            html_text = render_report_html(cmp_rep)
            self.assertTrue(html_text.lstrip().lower().startswith("<!doctype html>"))
            self.assertNotRegex(html_text, _EXTERNAL_RESOURCE_RE)
            self.assertIn("NO_BLIND_RETRY_AFTER_RECEIPT_LOSS", html_text)
            for cid in REQUIRED_SUITE_V1_CASE_IDS:
                self.assertIn(cid, html_text, f"{label} HTML missing scenario {cid}")

        # 2. Subprocess execution of run_python_demo.py and run_http_demo.py.
        py_demo_dir = self.root_dir / "demo_python"
        http_demo_dir = self.root_dir / "demo_http"

        res_py = _run_module(
            "labdojo.validate.examples.run_python_demo",
            "--out",
            str(py_demo_dir),
            "--expect-regression",
        )
        self.assertEqual(
            res_py.returncode,
            EXIT_VIOLATION,
            f"run_python_demo failed: stdout={res_py.stdout}\nstderr={res_py.stderr}",
        )
        self.assertIn("regression=8", res_py.stdout)
        self.assertIn("unchanged_pass=7", res_py.stdout)

        res_http = _run_module(
            "labdojo.validate.examples.run_http_demo",
            "--out",
            str(http_demo_dir),
            "--expect-regression",
        )
        self.assertEqual(
            res_http.returncode,
            EXIT_VIOLATION,
            f"run_http_demo failed: stdout={res_http.stdout}\nstderr={res_http.stderr}",
        )
        self.assertIn("port_released=True", res_http.stdout)
        self.assertIn("regression=8", res_http.stdout)

        for demo_label, demo_dir in (("python", py_demo_dir), ("http", http_demo_dir)):
            json_path = demo_dir / "comparison_report.json"
            html_path = demo_dir / "comparison_report.html"
            self.assertTrue(json_path.is_file(), f"{demo_label} missing comparison_report.json")
            self.assertTrue(html_path.is_file(), f"{demo_label} missing comparison_report.html")

            loaded = load_report_json(json_path)
            self.assertEqual(loaded["report_kind"], "comparison")
            self.assertEqual(loaded["verdict"], "FAIL")
            self.assertEqual(loaded["exit_code"], EXIT_VIOLATION)
            self.assertEqual(loaded["counts"]["regression"], 8)
            self.assertEqual(loaded["counts"]["unchanged_pass"], 7)

            html_content = html_path.read_text(encoding="utf-8")
            self.assertGreater(len(html_content), 2000)
            self.assertNotRegex(html_content, _EXTERNAL_RESOURCE_RE)
            self.assertIn("NO_BLIND_RETRY_AFTER_RECEIPT_LOSS", html_content)
            for cid in REQUIRED_SUITE_V1_CASE_IDS:
                self.assertIn(cid, html_content, f"{demo_label} demo HTML missing {cid}")

        # 3. Subprocess verification of `python -B -m labdojo validate` CLI commands.
        cli_run_dir = self.root_dir / "cli_run"
        cli_cmp_dir = self.root_dir / "cli_cmp"
        cli_html = cli_cmp_dir / "bad_retry_cmp.html"

        proc_run = _run_module(
            "labdojo",
            "validate",
            "run",
            "--scheduler",
            "scheduler_a",
            "--transport",
            "python",
            "--case",
            "normal_execution",
            "--out",
            str(cli_run_dir),
        )
        self.assertEqual(proc_run.returncode, EXIT_PASS, proc_run.stderr)

        proc_replay = _run_module(
            "labdojo",
            "validate",
            "replay",
            "--record",
            str(cli_run_dir),
            "--json-stdout",
        )
        self.assertEqual(proc_replay.returncode, EXIT_PASS, proc_replay.stderr)
        replay_payload = json.loads(proc_replay.stdout)
        self.assertTrue(replay_payload["ok"])
        self.assertEqual(replay_payload["matched_cases"], 1)

        proc_cmp = _run_module(
            "labdojo",
            "validate",
            "compare",
            "--baseline",
            "scheduler_a",
            "--candidate",
            "scheduler_b",
            "--transport",
            "http",
            "--case",
            "bad_retry",
            "--out",
            str(cli_cmp_dir),
            "--html",
            str(cli_html),
        )
        self.assertEqual(proc_cmp.returncode, EXIT_VIOLATION, proc_cmp.stderr)
        self.assertTrue(cli_html.is_file())
        self.assertIn("NO_BLIND_RETRY_AFTER_RECEIPT_LOSS", cli_html.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
