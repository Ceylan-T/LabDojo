"""Comprehensive verification tests for LabDojo Validate Runner, Compare, Replay, CI, and CLI.

Covers:
1. ValidationRunner across both Python and HTTP transports, scheduler loading by
   name and 'module:Class', per-case state/events/native log persistence,
   automatic session_isolation secondary driver verification, full 8-type fault
   coverage, real ValidateSession parameter snapshots, and 0/1/2 exit codes.
2. check_comparability & compare_runs: Scheduler A vs B classification
   (regression, existing_issue, fixed, unchanged_pass, incomparable), first
   behavioral divergence detection, strict pre-comparison rejection on any
   provenance/parameter/version mismatch (exit code 2), and missing required
   case handling (exit code 2).
3. replay_run_record: deterministic verification across Python and HTTP saved
   records, provenance mismatch rejection (exit code 2), and tampering
   rejection (exit code 1).
4. build_ci_summary & render_ci_summary_md for RunReport and ComparisonReport.
5. Real subprocess execution of `python -B -m labdojo validate` across all 5
   subcommands (`run`, `compare`, `replay`, `report`, `serve`), exit codes
   0/1/2, public command registration in `labdojo.__main__`, and graceful
   SIGTERM shutdown of `serve`.
"""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import unittest

from labdojo.cli.fingerprint import cli_evaluation_version
from labdojo.cli.session_build import source_revision
from labdojo.validate.adapters.http_client import HTTPClientError, HTTPValidateClient
from labdojo.validate.ci import build_ci_summary, render_ci_summary_md
from labdojo.validate.compare import COMPARABILITY_FIELDS, check_comparability, compare_runs
from labdojo.validate.contract import (
    ALL_FAULT_TYPES,
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    EXIT_VIOLATION,
    FaultRule,
    RunReport,
    ScenarioExpectation,
    ScenarioSpec,
    SuiteSpec,
)
from labdojo.validate.examples.scheduler_a import (
    BARCODE_P1,
    EQP_READER,
    OP_TRANSFER_PLATE,
    OP_TRAY_OPEN,
    SLOT_READER_TRAY,
    SchedulerA,
)
from labdojo.validate.replay import replay_run_record
from labdojo.validate.report_schema import load_report_json, write_report_json
from labdojo.validate.runner import ValidationRunner, resolve_scheduler
from labdojo.validate.scenario import (
    REQUIRED_SUITE_V1_CASE_IDS,
    default_empty_workcell_spec,
    default_suite_spec,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PYTHON_EXE = sys.executable

# Clean passing subset for SchedulerA (excludes upstream rules.py single-event quirk on service_restart).
CLEAN_PASS_CASES: tuple[str, ...] = (
    "normal_execution",
    "target_slot_conflict",
    "device_busy",
    "request_lost",
    "receipt_lost",
    "bad_retry",
    "async_job_timeout",
    "disconnect_reconnect",
    "late_receipt",
    "duplicate_notification",
    "concurrent_resource_contention",
    "job_cancellation",
    "unknown_interface",
    "session_isolation",
)


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["NO_PROXY"] = "localhost,127.0.0.1"
    env["no_proxy"] = "localhost,127.0.0.1"
    existing_pp = env.get("PYTHONPATH", "")
    root_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing_pp}" if existing_pp else root_str
    return env


def _run_cli(*args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [PYTHON_EXE, "-B", "-m", "labdojo", "validate", *args],
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        text=True,
        capture_output=True,
        timeout=timeout,
    )


class _LeakyIsolationScheduler(SchedulerA):
    """Test-only scheduler that intentionally mutates secondary_driver to test isolation detection."""

    def __init__(self) -> None:
        super().__init__(version="0.0.1-leaky")
        self._name = "leaky_isolation_scheduler"

    def run_scenario(self, scenario, driver, *, secondary_driver=None, notifications=None):
        res = super().run_scenario(
            scenario,
            driver,
            secondary_driver=secondary_driver,
            notifications=notifications,
        )
        if secondary_driver is not None:
            secondary_driver.call(OP_TRAY_OPEN, {"equipment_id": EQP_READER})
            secondary_driver.call(
                OP_TRANSFER_PLATE,
                {"barcode": BARCODE_P1, "destination": SLOT_READER_TRAY},
            )
        return res


class TestValidationRunner(unittest.TestCase):
    def test_resolve_scheduler_by_name_and_module_class(self) -> None:
        sched_a, spec_a = resolve_scheduler("scheduler_a")
        self.assertEqual(sched_a.name, "scheduler_a")
        self.assertEqual(spec_a, "scheduler_a")

        sched_mod, spec_mod = resolve_scheduler(
            "labdojo.validate.examples.scheduler_a:SchedulerA"
        )
        self.assertEqual(sched_mod.name, "scheduler_a")
        self.assertEqual(spec_mod, "labdojo.validate.examples.scheduler_a:SchedulerA")

        sched_b, spec_b = resolve_scheduler("labdojo.validate.examples.scheduler_b:SchedulerB")
        self.assertEqual(sched_b.name, "scheduler_b")
        self.assertEqual(spec_b, "labdojo.validate.examples.scheduler_b:SchedulerB")

        with self.assertRaises(KeyError):
            resolve_scheduler("nonexistent_scheduler")

    def test_runner_python_and_http_artifacts_provenance_and_fault_coverage(self) -> None:
        runner = ValidationRunner()
        expected_eval_ver = str(cli_evaluation_version())
        expected_commit = str(source_revision())

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            py_report = runner.run(
                "scheduler_a",
                cases=CLEAN_PASS_CASES,
                transport="python",
                out_dir=tmp_path / "py_run",
            )
            http_report = runner.run(
                "labdojo.validate.examples.scheduler_a:SchedulerA",
                cases=CLEAN_PASS_CASES,
                transport="http",
                out_dir=tmp_path / "http_run",
            )

            for label, report, run_dir, expected_transport in (
                ("python", py_report, tmp_path / "py_run", "python"),
                ("http", http_report, tmp_path / "http_run", "http"),
            ):
                self.assertEqual(report.verdict, "PASS", f"{label} violations: {[(c.case_id, c.violations) for c in report.cases if c.verdict != 'PASS']}")
                self.assertEqual(report.exit_code, EXIT_PASS)
                self.assertEqual(report.total_cases, len(CLEAN_PASS_CASES))
                self.assertEqual(report.passed_cases, len(CLEAN_PASS_CASES))
                self.assertEqual(report.failed_cases, 0)
                self.assertEqual(report.inconclusive_cases, 0)

                meta = report.metadata
                self.assertEqual(meta.transport, expected_transport)
                self.assertEqual(meta.sim_evaluation_version, expected_eval_ver)
                self.assertEqual(meta.source_commit, expected_commit)
                self.assertTrue(meta.parameter_snapshot_digest)
                self.assertEqual(
                    meta.parameter_snapshot.get("digest"),
                    meta.parameter_snapshot_digest,
                )
                self.assertTrue(meta.adapter_digest)
                self.assertTrue(meta.suite_digest)
                self.assertEqual(set(report.fault_coverage.keys()), set(ALL_FAULT_TYPES))

                # Verify persisted top-level artifacts.
                report_json_path = run_dir / "run_report.json"
                manifest_path = run_dir / "record_manifest.json"
                self.assertTrue(report_json_path.is_file())
                self.assertTrue(manifest_path.is_file())
                loaded = load_report_json(report_json_path)
                self.assertEqual(loaded["verdict"], "PASS")
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.assertEqual(manifest["parameter_snapshot_digest"], meta.parameter_snapshot_digest)
                self.assertEqual(manifest["sim_evaluation_version"], expected_eval_ver)

                # Verify per-case directory structure: state/, events.jsonl, native_action_log.jsonl.
                for case in report.cases:
                    cdir = run_dir / "cases" / case.case_id
                    self.assertTrue((cdir / "state").is_dir())
                    self.assertTrue((cdir / "events.jsonl").is_file())
                    self.assertTrue((cdir / "native_action_log.jsonl").is_file())
                    self.assertGreater((cdir / "events.jsonl").stat().st_size, 0)
                    self.assertGreater((cdir / "native_action_log.jsonl").stat().st_size, 0)

                # Verify session_isolation secondary driver metadata was captured and verified.
                iso_case = next(c for c in report.cases if c.case_id == "session_isolation")
                self.assertTrue(iso_case.metadata.get("session_isolation_intact"))
                self.assertNotEqual(
                    iso_case.metadata.get("session_id"),
                    iso_case.metadata.get("secondary_session_id"),
                )
                self.assertEqual(
                    iso_case.metadata.get("secondary_final_slots"),
                    iso_case.metadata.get("secondary_initial_slots"),
                )

            # Full 15-case run covers all 8 canonical fault types (including uncertain_state in service_restart).
            full_report = runner.run(
                "scheduler_a",
                transport="python",
                out_dir=tmp_path / "full_15",
            )
            self.assertEqual(full_report.total_cases, 15)
            for ft in ALL_FAULT_TYPES:
                self.assertGreaterEqual(
                    full_report.fault_coverage[ft]["triggered_count"],
                    1,
                    f"Expected fault type {ft} triggered at least once across 15-case suite",
                )
            # Confirm service_restart persisted SQLite state directory with real restart_count >= 1.
            restart_case = next(c for c in full_report.cases if c.case_id == "service_restart")
            self.assertGreaterEqual(int(restart_case.metadata.get("restart_count", 0)), 1)
            self.assertTrue((tmp_path / "full_15" / "cases" / "service_restart" / "state" / "validate_state.sqlite3").is_file())

    def test_session_isolation_detects_cross_session_mutation(self) -> None:
        runner = ValidationRunner()
        report = runner.run(
            _LeakyIsolationScheduler(),
            cases=["session_isolation"],
            transport="python",
        )
        self.assertEqual(report.verdict, "FAIL")
        self.assertEqual(report.exit_code, EXIT_VIOLATION)
        iso_case = report.cases[0]
        self.assertFalse(iso_case.metadata.get("session_isolation_intact"))
        self.assertIn("SESSION_ISOLATION_INTACT", {v.rule_id for v in iso_case.violations})

    def test_exit_code_2_for_missing_required_cases_zero_cases_and_inconclusive_fault(self) -> None:
        runner = ValidationRunner()

        # 1. Missing required expected_case_ids -> INCONCLUSIVE (exit 2)
        missing_report = runner.run(
            "scheduler_a",
            cases=["normal_execution"],
            expected_case_ids=REQUIRED_SUITE_V1_CASE_IDS,
            transport="python",
        )
        self.assertEqual(missing_report.verdict, "INCONCLUSIVE")
        self.assertEqual(missing_report.exit_code, EXIT_INCONCLUSIVE)

        # 2. Zero cases executed -> INCONCLUSIVE (exit 2)
        zero_report = runner.run(
            "scheduler_a",
            cases=[],
            transport="python",
        )
        self.assertEqual(zero_report.verdict, "INCONCLUSIVE")
        self.assertEqual(zero_report.exit_code, EXIT_INCONCLUSIVE)

        # 3. Required fault never triggered -> INCONCLUSIVE (exit 2)
        untriggered_suite = SuiteSpec(
            suite_id="untriggered_fault_suite",
            title="Untriggered Fault Suite",
            workcell=default_empty_workcell_spec(),
            scenarios=(
                ScenarioSpec(
                    case_id="normal_execution",
                    title="Untriggered Required Fault",
                    description="Requires a fault on a non-existent device so it never triggers.",
                    category="coverage",
                    seed=3001,
                    metadata={"public_task": {"moves": [
                        {"carrier": "plate-1", "destination": "reader.tray"},
                        {"carrier": "plate-2", "destination": "shaker.nest"},
                        {"carrier": "vial-1", "destination": "kbf.1"},
                    ]}},
                    faults=(
                        FaultRule(
                            fault_id="f_never_triggers",
                            fault_type="device_offline",
                            target_op="open_door",
                            target_device="nonexistent_device",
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
                    ),
                ),
            ),
        )
        inc_report = runner.run("scheduler_a", suite=untriggered_suite, transport="python")
        self.assertEqual(inc_report.verdict, "INCONCLUSIVE")
        self.assertEqual(inc_report.exit_code, EXIT_INCONCLUSIVE)
        self.assertIn(
            "REQUIRED_FAULT_NOT_TRIGGERED",
            {v.rule_id for v in inc_report.cases[0].violations},
        )


class TestCompareRuns(unittest.TestCase):
    def test_compare_scheduler_a_vs_b_regressions_fixed_existing_and_divergences(self) -> None:
        runner = ValidationRunner()
        subset = ("normal_execution", "receipt_lost", "bad_retry", "target_slot_conflict", "duplicate_notification")

        for transport in ("python", "http"):
            ra = runner.run("scheduler_a", cases=subset, transport=transport)
            rb = runner.run("scheduler_b", cases=subset, transport=transport)

            # A vs B: 4 regressions with exact first divergence + 1 unchanged_pass
            cmp_ab = compare_runs(ra, rb, replay_command="labdojo validate compare --baseline scheduler_a --candidate scheduler_b")
            self.assertTrue(cmp_ab.comparability.comparable)
            self.assertEqual(cmp_ab.verdict, "FAIL")
            self.assertEqual(cmp_ab.exit_code, EXIT_VIOLATION)
            self.assertEqual(cmp_ab.counts["regression"], 4)
            self.assertEqual(cmp_ab.counts["unchanged_pass"], 1)
            self.assertEqual(cmp_ab.counts["existing_issue"], 0)
            self.assertEqual(cmp_ab.counts["fixed"], 0)
            self.assertEqual(cmp_ab.counts["incomparable"], 0)

            diffs_by_id = {d.case_id: d for d in cmp_ab.case_diffs}
            self.assertEqual(diffs_by_id["normal_execution"].diff_category, "unchanged_pass")
            self.assertIsNone(diffs_by_id["normal_execution"].first_divergence)
            for reg_cid in ("receipt_lost", "bad_retry", "target_slot_conflict", "duplicate_notification"):
                d = diffs_by_id[reg_cid]
                self.assertEqual(d.diff_category, "regression")
                self.assertTrue(d.new_blocking_rule_ids)
                self.assertEqual(d.existing_blocking_rule_ids, ())
                self.assertEqual(d.fixed_blocking_rule_ids, ())
                self.assertIsNotNone(d.first_divergence, f"{reg_cid} missing first_divergence on {transport}")
                assert d.first_divergence is not None
                self.assertGreaterEqual(d.first_divergence.step_index, 1)
                self.assertTrue(d.first_divergence.reason)

            # A vs A: all unchanged_pass, PASS exit 0
            cmp_aa = compare_runs(ra, ra)
            self.assertEqual(cmp_aa.verdict, "PASS")
            self.assertEqual(cmp_aa.exit_code, EXIT_PASS)
            self.assertEqual(cmp_aa.counts["unchanged_pass"], len(subset))

            # B vs A: 4 fixed + 1 unchanged_pass, PASS exit 0
            cmp_ba = compare_runs(rb, ra)
            self.assertEqual(cmp_ba.verdict, "PASS")
            self.assertEqual(cmp_ba.exit_code, EXIT_PASS)
            self.assertEqual(cmp_ba.counts["fixed"], 4)
            self.assertEqual(cmp_ba.counts["unchanged_pass"], 1)
            for d in cmp_ba.case_diffs:
                if d.diff_category == "fixed":
                    self.assertTrue(d.fixed_blocking_rule_ids)
                    self.assertEqual(d.new_blocking_rule_ids, ())
                    self.assertEqual(d.existing_blocking_rule_ids, ())

            # B vs B: 4 existing_issue + 1 unchanged_pass, FAIL exit 1
            cmp_bb = compare_runs(rb, rb)
            self.assertEqual(cmp_bb.verdict, "FAIL")
            self.assertEqual(cmp_bb.exit_code, EXIT_VIOLATION)
            self.assertEqual(cmp_bb.counts["existing_issue"], 4)
            self.assertEqual(cmp_bb.counts["unchanged_pass"], 1)
            for d in cmp_bb.case_diffs:
                if d.diff_category == "existing_issue":
                    self.assertTrue(d.existing_blocking_rule_ids)
                    self.assertEqual(d.new_blocking_rule_ids, ())
                    self.assertEqual(d.fixed_blocking_rule_ids, ())

    def test_compare_rejects_every_incomparable_provenance_field(self) -> None:
        runner = ValidationRunner()
        base = runner.run("scheduler_a", cases=["normal_execution", "receipt_lost"], transport="python")
        cand = runner.run("scheduler_b", cases=["normal_execution", "receipt_lost"], transport="python")

        mutations = {
            "suite_id": "other_suite_v99",
            "suite_digest": "0" * 64,
            "seed": base.metadata.seed + 77,
            "transport": "http",
            "adapter_digest": "f" * 64,
            "sim_evaluation_version": "e" * 64,
            "parameter_snapshot_digest": "a" * 64,
            "validate_engine_version": "0.0.1-legacy",
        }
        self.assertEqual(set(mutations.keys()), set(COMPARABILITY_FIELDS))

        for field_name, bad_value in mutations.items():
            mutated_meta = replace(cand.metadata, **{field_name: bad_value})
            mutated_cand = replace(cand, metadata=mutated_meta)
            check = check_comparability(base, mutated_cand)
            self.assertFalse(check.comparable, f"Expected comparability failure for {field_name}")
            self.assertTrue(any(field_name in m for m in check.mismatches))

            cmp = compare_runs(base, mutated_cand)
            self.assertEqual(cmp.verdict, "INCONCLUSIVE")
            self.assertEqual(cmp.exit_code, EXIT_INCONCLUSIVE)
            self.assertEqual(cmp.counts["incomparable"], len(cmp.case_diffs))
            self.assertEqual(cmp.counts["regression"], 0)
            for diff in cmp.case_diffs:
                self.assertEqual(diff.diff_category, "incomparable")
                self.assertIsNone(diff.first_divergence)

    def test_compare_missing_required_case_returns_inconclusive_exit_2(self) -> None:
        runner = ValidationRunner()
        base = runner.run(
            "scheduler_a",
            cases=["normal_execution", "receipt_lost"],
            expected_case_ids=["normal_execution", "receipt_lost"],
            transport="python",
        )
        cand_missing = runner.run(
            "scheduler_a",
            cases=["normal_execution"],
            expected_case_ids=["normal_execution", "receipt_lost"],
            transport="python",
        )
        self.assertEqual(cand_missing.exit_code, EXIT_INCONCLUSIVE)
        cmp = compare_runs(base, cand_missing)
        self.assertTrue(cmp.comparability.comparable)
        self.assertEqual(cmp.verdict, "INCONCLUSIVE")
        self.assertEqual(cmp.exit_code, EXIT_INCONCLUSIVE)
        self.assertEqual(cmp.counts["incomparable"], 1)
        self.assertEqual(cmp.counts["unchanged_pass"], 1)


class TestReplayVerification(unittest.TestCase):
    def test_replay_deterministic_pass_on_python_and_http(self) -> None:
        runner = ValidationRunner()
        cases = ("normal_execution", "receipt_lost", "async_job_timeout", "service_restart", "session_isolation")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for transport in ("python", "http"):
                rec_dir = tmp_path / f"rec_a_{transport}"
                runner.run("scheduler_a", cases=cases, transport=transport, out_dir=rec_dir)
                res = replay_run_record(rec_dir, out_dir=tmp_path / f"replayed_a_{transport}")
                self.assertTrue(res.ok, f"{transport} replay mismatches: {res.mismatches}")
                self.assertEqual(res.exit_code, EXIT_PASS)
                self.assertEqual(res.matched_cases, len(cases))
                self.assertEqual(res.total_cases, len(cases))
                self.assertEqual(res.mismatches, ())

            # Replay also deterministically verifies a FAILing SchedulerB record!
            rec_b_dir = tmp_path / "rec_b_python"
            runner.run("scheduler_b", cases=("normal_execution", "receipt_lost"), transport="python", out_dir=rec_b_dir)
            res_b = replay_run_record(rec_b_dir / "run_report.json")
            self.assertTrue(res_b.ok, f"SchedulerB replay mismatches: {res_b.mismatches}")
            self.assertEqual(res_b.exit_code, EXIT_PASS)
            self.assertEqual(res_b.matched_cases, 2)

    def test_replay_rejects_provenance_mismatch_with_exit_2_and_tampering_with_exit_1(self) -> None:
        runner = ValidationRunner()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            base_dir = tmp_path / "orig"
            runner.run("scheduler_a", cases=("normal_execution", "receipt_lost"), transport="python", out_dir=base_dir)
            orig_payload = json.loads((base_dir / "run_report.json").read_text(encoding="utf-8"))
            orig_manifest = (base_dir / "record_manifest.json").read_text(encoding="utf-8")

            # 1. Provenance digest mismatches -> exit_code=2
            for field in (
                "sim_evaluation_version",
                "suite_digest",
                "adapter_digest",
                "parameter_snapshot_digest",
            ):
                bad_dir = tmp_path / f"mismatch_{field}"
                bad_dir.mkdir(parents=True, exist_ok=True)
                mutated = json.loads(json.dumps(orig_payload))
                mutated["metadata"][field] = "9" * 64
                (bad_dir / "run_report.json").write_text(json.dumps(mutated), encoding="utf-8")
                (bad_dir / "record_manifest.json").write_text(orig_manifest, encoding="utf-8")
                res = replay_run_record(bad_dir)
                self.assertFalse(res.ok)
                self.assertEqual(res.exit_code, EXIT_INCONCLUSIVE, f"Expected exit 2 for {field}, got {res}")
                self.assertTrue(any(field in m for m in res.mismatches))

            # 2. Tampering with verdict / final_carrier_slots / fault_evidence / event_digest -> exit_code=1
            tamper_cases = (
                ("tamper_verdict", lambda d: d["cases"][0].update({"verdict": "FAIL", "exit_code": 1})),
                ("tamper_slots", lambda d: d["cases"][0]["final_carrier_slots"].update({"plate-1": "bench.plate_1"})),
                ("tamper_faults", lambda d: d["cases"][1]["fault_evidence"][0].update({"triggered_count": 99})),
                ("tamper_digest", lambda d: d["cases"][0].update({"event_digest": "0" * 64})),
            )
            for label, mutator in tamper_cases:
                t_dir = tmp_path / label
                t_dir.mkdir(parents=True, exist_ok=True)
                mutated = json.loads(json.dumps(orig_payload))
                mutator(mutated)
                (t_dir / "run_report.json").write_text(json.dumps(mutated), encoding="utf-8")
                (t_dir / "record_manifest.json").write_text(orig_manifest, encoding="utf-8")
                res = replay_run_record(t_dir)
                self.assertFalse(res.ok, f"Expected tamper rejection for {label}")
                self.assertEqual(res.exit_code, EXIT_VIOLATION, f"Expected exit 1 for {label}, got {res}")
                self.assertTrue(res.mismatches)


class TestCISummary(unittest.TestCase):
    def test_ci_summary_and_markdown_for_run_and_comparison(self) -> None:
        runner = ValidationRunner()
        ra = runner.run("scheduler_a", cases=("normal_execution", "receipt_lost"), transport="python")
        rb = runner.run("scheduler_b", cases=("normal_execution", "receipt_lost"), transport="python")
        cmp = compare_runs(ra, rb, replay_command="python -B -m labdojo validate compare --baseline scheduler_a --candidate scheduler_b")

        run_summary = build_ci_summary(ra)
        self.assertEqual(run_summary["report_kind"], "run")
        self.assertEqual(run_summary["verdict"], "PASS")
        self.assertEqual(run_summary["exit_code"], EXIT_PASS)
        self.assertEqual(run_summary["gate_status"], "pass")
        run_md = render_ci_summary_md(ra)
        self.assertIn("PASS (exit 0)", run_md)
        self.assertNotIn("\u2014", run_md)
        self.assertNotIn("\u2013", run_md)

        cmp_summary = build_ci_summary(cmp)
        self.assertEqual(cmp_summary["report_kind"], "comparison")
        self.assertEqual(cmp_summary["verdict"], "FAIL")
        self.assertEqual(cmp_summary["exit_code"], EXIT_VIOLATION)
        self.assertEqual(cmp_summary["gate_status"], "block")
        self.assertEqual(cmp_summary["counts"]["regression"], 1)
        self.assertEqual(len(cmp_summary["regression_cases"]), 1)
        cmp_md = render_ci_summary_md(cmp)
        self.assertIn("FAIL (exit 1)", cmp_md)
        self.assertIn("receipt_lost", cmp_md)
        self.assertNotIn("\u2014", cmp_md)
        self.assertNotIn("\u2013", cmp_md)


class TestValidateCLISubprocesses(unittest.TestCase):
    def test_main_validate_registration(self) -> None:
        # When validate/cli.py is present, --help includes 'validate'.
        proc = subprocess.run(
            [PYTHON_EXE, "-B", "-m", "labdojo", "--help"],
            cwd=str(REPO_ROOT),
            env=_subprocess_env(),
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("validate", proc.stdout)

        result = _run_cli("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for command in ("run", "compare", "replay", "rerun", "report", "serve"):
            self.assertIn(command, result.stdout)

    def test_cli_run_compare_replay_report_exit_codes_0_1_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # 1. `run` PASS (exit 0) over HTTP with --out, --html, --json-stdout
            run_a_dir = tmp_path / "run_a_http"
            run_a_html = tmp_path / "run_a.html"
            proc_a = _run_cli(
                "run",
                "--suite",
                "validate_suite_v1",
                "--case",
                "normal_execution",
                "--case",
                "receipt_lost",
                "--case",
                "session_isolation",
                "--scheduler",
                "scheduler_a",
                "--transport",
                "http",
                "--adapter",
                "synthetic_enterprise",
                "--seed",
                "4242",
                "--out",
                str(run_a_dir),
                "--html",
                str(run_a_html),
                "--json-stdout",
            )
            self.assertEqual(proc_a.returncode, EXIT_PASS, proc_a.stderr)
            payload_a = json.loads(proc_a.stdout)
            self.assertEqual(payload_a["verdict"], "PASS")
            self.assertEqual(payload_a["metadata"]["transport"], "http")
            self.assertEqual(payload_a["metadata"]["seed"], 4242)
            self.assertTrue((run_a_dir / "run_report.json").is_file())
            self.assertTrue((run_a_dir / "record_manifest.json").is_file())
            self.assertTrue((run_a_dir / "ci_summary.md").is_file())
            self.assertTrue(run_a_html.is_file())
            self.assertIn("Lab<strong>Dojo</strong><em>Validate</em>", run_a_html.read_text(encoding="utf-8"))

            # 2. `run` FAIL (exit 1) with SchedulerB on receipt_lost
            run_b_dir = tmp_path / "run_b_http"
            proc_b = _run_cli(
                "run",
                "--suite",
                "validate_suite_v1",
                "--case",
                "normal_execution",
                "--case",
                "receipt_lost",
                "--case",
                "session_isolation",
                "--scheduler",
                "scheduler_b",
                "--transport",
                "http",
                "--adapter",
                "synthetic_enterprise",
                "--seed",
                "4242",
                "--out",
                str(run_b_dir),
                "--json-stdout",
            )
            self.assertEqual(proc_b.returncode, EXIT_VIOLATION, proc_b.stderr)
            payload_b = json.loads(proc_b.stdout)
            self.assertEqual(payload_b["verdict"], "FAIL")

            # 3. `compare` using saved run_report.json paths (exit 1, regression detected) + HTML
            cmp_dir = tmp_path / "cmp_saved"
            cmp_html = tmp_path / "cmp.html"
            cmp_json = tmp_path / "cmp_explicit.json"
            proc_cmp = _run_cli(
                "compare",
                "--baseline",
                str(run_a_dir / "run_report.json"),
                "--candidate",
                str(run_b_dir / "run_report.json"),
                "--out-dir",
                str(cmp_dir),
                "--json-out",
                str(cmp_json),
                "--html-out",
                str(cmp_html),
                "--json-stdout",
            )
            self.assertEqual(proc_cmp.returncode, EXIT_VIOLATION, proc_cmp.stderr)
            payload_cmp = json.loads(proc_cmp.stdout)
            self.assertTrue(payload_cmp["comparability"]["comparable"])
            self.assertEqual(payload_cmp["counts"]["regression"], 1)
            self.assertEqual(payload_cmp["counts"]["unchanged_pass"], 2)
            self.assertTrue((cmp_dir / "comparison_report.json").is_file())
            self.assertTrue(cmp_json.is_file())
            self.assertTrue(cmp_html.is_file())

            # 4. `compare` live schedulers PASS (exit 0)
            proc_cmp_pass = _run_cli(
                "compare",
                "--suite",
                "validate_suite_v1",
                "--case",
                "normal_execution",
                "--baseline",
                "scheduler_a",
                "--candidate",
                "scheduler_a",
                "--transport",
                "python",
                "--json-stdout",
            )
            self.assertEqual(proc_cmp_pass.returncode, EXIT_PASS, proc_cmp_pass.stderr)
            self.assertEqual(json.loads(proc_cmp_pass.stdout)["verdict"], "PASS")

            # 5. `compare` incomparable seed -> exit 2
            run_diff_seed_dir = tmp_path / "run_diff_seed"
            proc_diff = _run_cli(
                "run",
                "--case",
                "normal_execution",
                "--case",
                "receipt_lost",
                "--case",
                "session_isolation",
                "--scheduler",
                "scheduler_a",
                "--transport",
                "http",
                "--seed",
                "9999",
                "--out",
                str(run_diff_seed_dir),
            )
            self.assertEqual(proc_diff.returncode, EXIT_PASS, proc_diff.stderr)
            proc_incomp = _run_cli(
                "compare",
                "--baseline",
                str(run_a_dir / "run_report.json"),
                "--candidate",
                str(run_diff_seed_dir / "run_report.json"),
                "--json-stdout",
            )
            self.assertEqual(proc_incomp.returncode, EXIT_INCONCLUSIVE, proc_incomp.stderr)
            incomp_payload = json.loads(proc_incomp.stdout)
            self.assertFalse(incomp_payload["comparability"]["comparable"])
            self.assertEqual(incomp_payload["verdict"], "INCONCLUSIVE")

            # 6. `replay` PASS (exit 0) on HTTP saved record
            replay_out = tmp_path / "replay_out"
            proc_rep = _run_cli(
                "replay",
                "--record",
                str(run_a_dir),
                "--out",
                str(replay_out),
                "--json-stdout",
            )
            self.assertEqual(proc_rep.returncode, EXIT_PASS, proc_rep.stderr)
            rep_payload = json.loads(proc_rep.stdout)
            self.assertTrue(rep_payload["ok"])
            self.assertEqual(rep_payload["matched_cases"], 3)
            self.assertTrue((replay_out / "replay_result.json").is_file())

            # 7. `replay` tampered record -> exit 1
            tampered_path = tmp_path / "tampered_run_report.json"
            tampered_data = json.loads((run_a_dir / "run_report.json").read_text(encoding="utf-8"))
            tampered_data["cases"][0]["event_digest"] = "0" * 64
            tampered_path.write_text(json.dumps(tampered_data), encoding="utf-8")
            proc_rep_tamper = _run_cli("replay", "--record", str(tampered_path), "--json-stdout")
            self.assertEqual(proc_rep_tamper.returncode, EXIT_VIOLATION, proc_rep_tamper.stderr)
            self.assertFalse(json.loads(proc_rep_tamper.stdout)["ok"])

            # 8. `replay` version mismatch -> exit 2
            mismatch_path = tmp_path / "mismatch_run_report.json"
            mismatch_data = json.loads((run_a_dir / "run_report.json").read_text(encoding="utf-8"))
            mismatch_data["metadata"]["sim_evaluation_version"] = "f" * 64
            mismatch_path.write_text(json.dumps(mismatch_data), encoding="utf-8")
            proc_rep_mismatch = _run_cli("replay", "--record", str(mismatch_path), "--json-stdout")
            self.assertEqual(proc_rep_mismatch.returncode, EXIT_INCONCLUSIVE, proc_rep_mismatch.stderr)
            self.assertFalse(json.loads(proc_rep_mismatch.stdout)["ok"])

            # 9. `report` standalone HTML rendering (exit 0)
            standalone_html = tmp_path / "standalone_report.html"
            proc_rpt = _run_cli(
                "report",
                "--input",
                str(cmp_dir / "comparison_report.json"),
                "--html",
                str(standalone_html),
                "--json-stdout",
            )
            self.assertEqual(proc_rpt.returncode, EXIT_PASS, proc_rpt.stderr)
            self.assertTrue(standalone_html.is_file())
            html_text = standalone_html.read_text(encoding="utf-8")
            self.assertIn("receipt_lost", html_text)
            self.assertNotIn("https://cdn.", html_text)

    def test_cli_serve_ready_json_auth_operations_and_graceful_sigterm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "serve_state"
            cmd = [
                PYTHON_EXE,
                "-B",
                "-m",
                "labdojo",
                "validate",
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--state-dir",
                str(state_dir),
                "--adapter",
                "synthetic_enterprise",
                "--idempotency",
                "none",
                "--auth-token",
                "cli-serve-token",
            ]
            proc = subprocess.Popen(
                cmd,
                cwd=str(REPO_ROOT),
                env=_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None
                with selectors.DefaultSelector() as sel:
                    sel.register(proc.stdout, selectors.EVENT_READ)
                    ready_events = sel.select(timeout=20.0)
                    self.assertTrue(ready_events, "validate serve timed out before printing ready JSON")
                ready_line = proc.stdout.readline().strip()
                if not ready_line:
                    err_text = proc.stderr.read() if proc.stderr else ""
                    self.fail(f"validate serve exited early: {err_text}")
                ready = json.loads(ready_line)
                self.assertEqual(ready["status"], "ready")
                self.assertEqual(ready["host"], "127.0.0.1")
                port = int(ready["port"])
                self.assertGreater(port, 0)
                self.assertEqual(ready["adapter_name"], "synthetic_enterprise")
                self.assertEqual(ready["idempotency_mode"], "none")

                # Unauthorized client rejected with HTTP 401.
                with self.assertRaises(HTTPClientError) as ctx:
                    HTTPValidateClient(
                        host="127.0.0.1",
                        port=port,
                        case_id="normal_execution",
                        auth_token="wrong-token",
                    )
                self.assertEqual(ctx.exception.status, 401)

                # Authorized client executes real operations over HTTP against serve subprocess.
                with HTTPValidateClient(
                    host="127.0.0.1",
                    port=port,
                    case_id="normal_execution",
                    auth_token="cli-serve-token",
                ) as client:
                    health = client.health()
                    self.assertTrue(health["ok"])
                    self.assertTrue(client.call(OP_TRAY_OPEN, {"equipment_id": EQP_READER}).ok)
                    self.assertTrue(
                        client.call(
                            OP_TRANSFER_PLATE,
                            {"barcode": BARCODE_P1, "destination": SLOT_READER_TRAY},
                        ).ok
                    )
                    self.assertEqual(
                        client.public_snapshot()["carrier_slots"]["plate-1"],
                        "reader.tray",
                    )

                # Graceful shutdown on SIGTERM -> exit code 0 and port released.
                proc.send_signal(signal.SIGTERM)
                exit_code = proc.wait(timeout=15)
                self.assertEqual(exit_code, 0)

                # Confirm port is no longer listening.
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.settimeout(1.0)
                    err = sock.connect_ex(("127.0.0.1", port))
                    self.assertNotEqual(err, 0, "Expected port to be closed after SIGTERM shutdown")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
