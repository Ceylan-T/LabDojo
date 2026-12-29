"""Offline archive acceptance, decision evidence and explicit re-execution."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from labdojo.simulator.lab_world import LabWorld
from labdojo.validate.archive import read_verified_record
from labdojo.validate.cli import main
from labdojo.validate.compare import compare_runs
from labdojo.validate.contract import (
    EXIT_INCONCLUSIVE, EXIT_PASS, EXIT_VIOLATION, OperationRequest, RunReport, ValidationEvent, canonical_sha256,
)
from labdojo.validate.events import compute_events_digest
from labdojo.validate.examples.scheduler_a import SchedulerA
from labdojo.validate.journals import read_object
from labdojo.validate.replay import replay_run_record, rerun_run_record
from labdojo.validate.report_schema import write_report_json
from labdojo.validate.runner import ValidationRunner
from labdojo.validate.scenario import default_empty_workcell_spec
from labdojo.validate.session import ValidateSession, _prepare_parameters


def _cli(*args: str) -> tuple[int, dict]:
    output = StringIO()
    with redirect_stdout(output), redirect_stderr(StringIO()):
        code = main([*args, "--json-stdout"])
    return code, json.loads(output.getvalue())


def _write(path: Path, obj: dict) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


def _update_digest(directory: Path, report: dict) -> None:
    _write(directory / "run_report.json", report)
    path = directory / "record_manifest.json"
    manifest = read_object(path.read_bytes())
    manifest["report_digest"] = canonical_sha256(report)
    _write(path, manifest)


class TestValidateArchive(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        workspace = tempfile.TemporaryDirectory(prefix="validate-records-")
        cls.addClassCleanup(workspace.cleanup)
        cls.root = Path(workspace.name)
        original = cls.root / "source"
        cls.base = ValidationRunner().run("scheduler_a", cases=["receipt_lost"], out_dir=original)
        if cls.base.verdict != "PASS":
            raise AssertionError(cls.base.verdict)
        cls.complete = cls.root / "relocated"
        original.rename(cls.complete)

    def setUp(self) -> None:
        self.copy = self.root / self._testMethodName
        shutil.copytree(self.complete, self.copy)
        self.report = read_object((self.copy / "run_report.json").read_bytes())

    def _reject(self, reason: str, expected: int = EXIT_INCONCLUSIVE) -> None:
        code, replay = _cli("replay", "--record", str(self.copy))
        self.assertEqual(code, expected, replay)
        self.assertFalse(replay["ok"])
        self.assertIn(reason, str(replay["mismatches"]))
        code, comparison = _cli(
            "compare", "--baseline", str(self.complete), "--candidate", str(self.copy),
            "--out", str(self.root / "comparison"),
        )
        self.assertEqual(code, EXIT_INCONCLUSIVE)
        self.assertFalse(comparison["comparability"]["comparable"])
        self.assertIn(reason, str(comparison["comparability"]["mismatches"]))
        self.assertEqual(comparison["verdict"], "INCONCLUSIVE")
        self.assertEqual(comparison["counts"]["unchanged_pass"], 0)
        self.assertEqual(comparison, read_object((self.root / "comparison/comparison_report.json").read_bytes()))

    def test_replay_does_not_resolve_scheduler_paths_or_start_devices(self) -> None:
        manifest_file = self.copy / "record_manifest.json"
        manifest = read_object(manifest_file.read_bytes())
        manifest["scheduler_spec"] = "not_installed:CustomerScheduler"
        manifest["suite_path"] = manifest["adapter_config_path"] = str(manifest_file)
        _write(manifest_file, manifest)
        before = {p: p.read_bytes() for p in self.copy.rglob("*") if p.is_file()}
        with (
            patch("labdojo.validate.runner.import_module", side_effect=AssertionError("module import")),
            patch("labdojo.validate.runner.resolve_scheduler", side_effect=AssertionError("scheduler lookup")),
            patch.object(ValidationRunner, "run", side_effect=AssertionError("rerun")),
            patch("labdojo.validate.session.ValidateSession.__init__", side_effect=AssertionError("session")),
            patch.object(LabWorld, "__init__", side_effect=AssertionError("world")),
            patch("labdojo.validate.session._prepare_parameters", wraps=_prepare_parameters) as prepare,
        ):
            res = replay_run_record(self.copy)
            self.assertTrue(res.ok, res.mismatches)
            self.assertEqual(res.replayed_run_id, "")
            self.assertEqual(res.matched_cases, 1)
            self.assertEqual(prepare.call_count, 2)
            code, comp = _cli("compare", "--baseline", str(self.complete), "--candidate", str(self.copy))
            self.assertEqual((code, comp["counts"]["unchanged_pass"]), (EXIT_PASS, 1))
        self.assertEqual(before, {p: p.read_bytes() for p in self.copy.rglob("*") if p.is_file()})

    def test_validate_constructs_one_world_with_the_resolved_parameters(self) -> None:
        default = default_empty_workcell_spec()
        custom = replace(
            default,
            layout_toml=default.layout_toml.replace("timed = true", "timed = false"),
            device_parameters={"reader": {"seconds_per_read": 5.0}},
        )
        for workcell in (default, custom):
            with (
                self.subTest(custom=workcell is custom),
                patch.object(LabWorld, "__init__", autospec=True, side_effect=LabWorld.__init__) as construct,
                ValidateSession(workcell=workcell, session_id="one-world", source_commit="a1234") as session,
            ):
                construct.assert_called_once()
                self.assertIs(construct.call_args.args[0], session.world)
                self.assertIs(session.cli_session.unified_session.world, session.world)
                self.assertEqual(session.session_id, "one-world")
                self.assertEqual(session.parameter_snapshot["handoff_duration_s"], 2.0)
                if workcell is custom:
                    reading = session.parameter_snapshot["devices"]["reader"]["seconds_per_read"]
                    live = session.cli_session.unified_session.adapters["reader"].inspect()
                    self.assertEqual((reading["source"], reading["value"], live["seconds_per_read"]),
                                     ("layout", 5.0, 5.0))
        invalid = replace(custom, layout_toml=default.layout_toml)
        with (
            patch.object(LabWorld, "__init__", side_effect=AssertionError("built invalid world")),
            self.assertRaisesRegex(ValueError, "parameter not consumed"),
        ):
            ValidateSession(workcell=invalid)

    def test_public_parameter_defaults_and_runtime_binding(self) -> None:
        cell = replace(default_empty_workcell_spec(), handoff_duration_s=3.25,
                       device_parameters={"shaker": {"max_speed_rpm": 950}})
        with ValidateSession(workcell=cell) as session:
            snapshot = session.parameter_snapshot
            self.assertEqual(snapshot["devices"]["shaker"]["max_speed_rpm"]["value"], 950)
            self.assertEqual(session.cli_session.unified_session.adapters["shaker"].inspect()["max_speed_rpm"], 950)
            snapshot["devices"]["shaker"]["max_speed_rpm"]["value"] = 1000
            self.assertEqual(session.parameter_snapshot["devices"]["shaker"]["max_speed_rpm"]["value"], 950)
            moved = session.execute_operation(OperationRequest(
                operation="move_carrier", params={"carrier": "plate-1", "to": "shaker.nest"},
            ))
            self.assertTrue(moved.ok)
            self.assertEqual(session.sim_time_s, 3.25)
        with ValidateSession() as session:
            self.assertEqual(session.parameter_snapshot["devices"]["shaker"]["max_speed_rpm"]["value"], 1200)
        for params in ({"kbf": {"max_speed_rpm": 500}}, {"shaker": {"max_speed_rpm": 1}}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                ValidateSession(workcell=replace(cell, device_parameters=params))
        with self.assertRaisesRegex(ValueError, "embedded layout"):
            ValidateSession(workcell=replace(cell, scenario_toml=cell.scenario_toml.replace("layout.toml", "other.toml")))
        params = self.report["metadata"]["parameter_snapshot"]
        params["runtime"] = "unknown-runtime"
        params["digest"] = canonical_sha256({key: val for key, val in params.items() if key != "digest"})
        self.report["metadata"]["parameter_snapshot_digest"] = params["digest"]
        manifest_path = self.copy / "record_manifest.json"
        manifest = read_object(manifest_path.read_bytes())
        manifest["parameter_snapshot_digest"] = params["digest"]
        _write(manifest_path, manifest)
        _update_digest(self.copy, self.report)
        self._reject("incompatible runtime")

    def test_run_preserves_prior_evidence(self) -> None:
        with self.assertRaisesRegex(ValueError, "fresh output directory"):
            ValidationRunner().run("scheduler_b", cases=["receipt_lost"], out_dir=self.copy)
        self.assertTrue(replay_run_record(self.copy).ok)

    def test_rehashed_parameter_snapshot_must_match_frozen_inputs(self) -> None:
        params = self.report["metadata"]["parameter_snapshot"]
        params["handoff_duration_s"] = 7.0
        params["digest"] = canonical_sha256({key: val for key, val in params.items() if key != "digest"})
        self.report["metadata"]["parameter_snapshot_digest"] = params["digest"]
        manifest_path = self.copy / "record_manifest.json"
        manifest = read_object(manifest_path.read_bytes())
        manifest["parameter_snapshot_digest"] = params["digest"]
        _write(manifest_path, manifest)
        _update_digest(self.copy, self.report)
        self._reject("parameter_snapshot_digest mismatch with frozen inputs")

    def test_original_empty_event_counterexample_and_no_live_fallback(self) -> None:
        self.report["cases"][0]["events"] = []
        _write(self.copy / "run_report.json", self.report)
        shutil.rmtree(self.copy / "cases")
        with patch("labdojo.validate.runner.resolve_scheduler", side_effect=AssertionError("unsafe load")):
            self._reject("receipt_lost")
            code, comp = _cli("compare", "--baseline", "scheduler_a", "--candidate", str(self.copy))
            self.assertEqual(code, EXIT_INCONCLUSIVE)
            self.assertFalse(comp["comparability"]["comparable"])
            res = rerun_run_record(self.copy, scheduler="not_installed:CustomerScheduler")
            self.assertEqual(res.exit_code, EXIT_INCONCLUSIVE)
        case, = self.base.cases
        broken = replace(self.base, cases=(replace(case, events=()),))
        for a, b in [(broken, self.base), (self.base, broken)]:
            comp = compare_runs(a, b)
            self.assertEqual(comp.exit_code, EXIT_INCONCLUSIVE)
            self.assertFalse(comp.comparability.comparable)

    def test_event_count_sequence_and_binding_checked_before_digests(self) -> None:
        for change, reason in (
            (lambda c: c.pop("event_count"), "event_count"),
            (lambda c: c.update(event_count=True), "event_count"),
            (lambda c: c["events"].pop(), "event_count"),
            (lambda c: c["events"].reverse(), "event_seq"),
            (lambda c: c["events"][0].update(session_id="other"), "different run"),
            (lambda c: c["events"][0].update(run_id="other"), "different run"),
            (lambda c: c["events"][0].update(case_id="other"), "different run"),
            (lambda c: c["events"][0].update(transport="http"), "different run"),
        ):
            with self.subTest(reason=reason):
                report = self.base.to_dict()
                case = report["cases"][0]
                change(case)
                case["event_digest"] = compute_events_digest(
                    [ValidationEvent.from_dict(ev) for ev in case["events"]]
                )
                _update_digest(self.copy, report)
                self._reject(reason)

    def test_missing_moved_or_damaged_sidecars(self) -> None:
        for name in ("events.jsonl", "native_action_log.jsonl"):
            path = self.copy / "cases/receipt_lost" / name
            data = path.read_bytes()
            with self.subTest(name=name):
                path.unlink()
                self._reject(name)
                path.symlink_to(self.complete / "cases/receipt_lost" / name)
                self._reject("symbolic link")
                path.unlink()
                path.write_bytes(data[:-1])
                self._reject("truncated")
                path.write_bytes(data)

    def test_rejected_request_id_does_not_interrupt_archive_creation(self) -> None:
        rejected = []

        class RetryWithValidId(SchedulerA):
            name = "retry-with-valid-id"

            def run_scenario(self, task, driver, *, secondary_driver=None):
                response = driver.call("tray_open", {"equipment_id": "RDR-01"},
                                       client_request_id="req-auto-invalid")
                rejected.append(response.error.code)
                return super().run_scenario(task, driver, secondary_driver=secondary_driver)

        for transport in ("python", "http"):
            with self.subTest(transport=transport):
                archive = self.root / f"invalid-id-{transport}"
                report = ValidationRunner().run(
                    RetryWithValidId(), cases=["receipt_lost"], idempotency_mode="client_request_id",
                    transport=transport, out_dir=archive,
                )
                self.assertEqual(rejected.pop(), "INVALID_ARGUMENT")
                self.assertEqual(report.verdict, "PASS")
                self.assertTrue(replay_run_record(archive).ok)
                restored = read_verified_record(archive).report
                self.assertEqual(compare_runs(restored, report).exit_code, EXIT_PASS)

    def test_rehashed_native_requests_must_match_their_receipts(self) -> None:
        native = self.copy / "cases/receipt_lost/native_action_log.jsonl"
        original = native.read_bytes()

        def swap_action(args):
            args["action"] = "close_tray"
            args["_cli_request"]["argv"][2] = "close_tray"

        def swap_device(args):
            args["device"] = "shaker"
            args["_cli_request"]["argv"][1] = "shaker"

        def change_command_only(args):
            args["_cli_request"]["argv"][2] = "close_tray"

        def add_argument(args):
            args["values"]["carrier"] = "plate-2"

        for change in (swap_action, swap_device, change_command_only, add_argument):
            with self.subTest(change=change.__name__):
                rows = [read_object(line) for line in original.splitlines()]
                self.assertEqual(rows[2]["device_action"], "open_tray")
                change(rows[1]["arguments"])
                data = b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in rows)
                native.write_bytes(data)
                self.report["cases"][0]["metadata"]["native_log_sha256"] = sha256(data).hexdigest()
                _update_digest(self.copy, self.report)
                self._reject("native request", EXIT_VIOLATION)

    def test_cross_check_both_journals(self) -> None:
        path = self.copy / "cases/receipt_lost/events.jsonl"
        data = path.read_bytes()
        first, rest = data.split(b"\n", 1)
        event = read_object(first)
        event["caller"] = "other"
        path.write_bytes(json.dumps(event).encode() + b"\n" + rest)
        self._reject("events.jsonl", EXIT_VIOLATION)
        path.write_bytes(data)
        native = path.with_name("native_action_log.jsonl")
        native.write_bytes(native.read_bytes().split(b"\n", 1)[0] + b"\n")
        self._reject("native_log_sha256", EXIT_VIOLATION)

    def test_tampered_outcomes_fail_even_when_manifest_hash_is_recomputed(self) -> None:
        case = self.report["cases"][0]
        case["final_carrier_slots"]["plate-1"] = "bench.plate_1"
        _update_digest(self.copy, self.report)
        self._reject("final_carrier_slots", EXIT_VIOLATION)
        failed = self.root / "failed"
        bad = ValidationRunner().run("scheduler_b", cases=["receipt_lost"], out_dir=failed)
        self.assertEqual(bad.verdict, "FAIL")
        self.assertTrue(replay_run_record(failed).ok)
        self.copy = failed
        forged = bad.to_dict()
        forged.update(verdict="PASS", exit_code=0)
        forged["summary"].update(passed_cases=1, failed_cases=0, pass_rate=1.0)
        forged["cases"][0].update(verdict="PASS", exit_code=0, violations=[], first_wrong_decision=None)
        _update_digest(failed, forged)
        self._reject("adjudication", EXIT_VIOLATION)
        original_case = bad.cases[0]
        altered = replace(bad, verdict="PASS", exit_code=0, failed_cases=0, passed_cases=1, cases=(
            replace(original_case, verdict="PASS", exit_code=0, violations=(), first_wrong_decision=None),
        ))
        result = compare_runs(bad, altered)
        self.assertFalse(result.comparability.comparable)
        self.assertIn("adjudication", str(result.comparability.mismatches))

    def test_detached_summary_cannot_replace_verified_directory(self) -> None:
        summary = RunReport.from_dict(self.report)
        rejected = compare_runs(summary, summary)
        self.assertEqual(rejected.exit_code, EXIT_INCONCLUSIVE)
        self.assertIn("directory archive", str(rejected.comparability.mismatches))
        checked = read_verified_record(self.copy).report
        self.assertEqual(compare_runs(checked, checked).exit_code, EXIT_PASS)

    def test_version_and_manifest_are_required_and_bound(self) -> None:
        for version in (None, "", "0.1.0", "unverified"):
            with self.subTest(version=version):
                report = self.base.to_dict()
                if version is None:
                    del report["metadata"]["validate_engine_version"]
                else:
                    report["metadata"]["validate_engine_version"] = version
                _update_digest(self.copy, report)
                self._reject("legacy manifest" if version == "0.1.0" else "validate_engine_version")
        _update_digest(self.copy, self.base.to_dict())
        manifest_file = self.copy / "record_manifest.json"
        manifest = read_object(manifest_file.read_bytes())
        manifest["suite_spec"]["scenarios"][0]["title"] += "-changed"
        _write(manifest_file, manifest)
        self._reject("suite_digest")
        manifest_file.unlink()
        self._reject("record_manifest.json")

    def test_single_file_archive_and_explicit_rerun(self) -> None:
        report = ValidationRunner().run("scheduler_a", cases=["async_job_timeout"], seed=701)
        path = self.root / "standalone.json"
        write_report_json(report, path)
        self.assertNotIn("suite_spec", path.read_text())
        self.assertNotIn("trigger_on_call", path.read_text())
        self.assertEqual(read_verified_record(path).report.metadata.seed, 701)
        self.assertTrue(replay_run_record(path).ok)
        with patch.object(ValidationRunner, "run", side_effect=AssertionError("wrong version")):
            mismatch = rerun_run_record(path, scheduler=SchedulerA(version="wrong"))
            self.assertEqual(mismatch.exit_code, EXIT_INCONCLUSIVE)
            self.assertIn("version", str(mismatch.mismatches))
            self.assertFalse(rerun_run_record(self.copy, scheduler="scheduler_a", out_dir=self.copy).ok)
        with self.assertRaises(SystemExit) as error:
            _cli("rerun", "--record", str(path))
        self.assertEqual(error.exception.code, EXIT_INCONCLUSIVE)
        directory = self.root / "explicit"
        code, repeated = _cli("rerun", "--record", str(path), "--scheduler", "scheduler_a",
                              "--out", str(directory))
        self.assertEqual(code, EXIT_PASS, repeated)
        self.assertNotEqual(repeated["original_run_id"], repeated["replayed_run_id"])
        self.assertEqual(repeated, read_object((directory / "rerun_result.json").read_bytes()))
        self.assertTrue(replay_run_record(directory).ok)

    def test_no_inferred_authority_or_unchecked_metadata_when_replaying_legacy(self) -> None:
        manifest_file = self.copy / "record_manifest.json"
        manifest = read_object(manifest_file.read_bytes())
        manifest.pop("validate_engine_version")
        manifest.pop("report_digest")
        manifest["scheduler_spec"] = "example_missing:Scheduler"
        _write(manifest_file, manifest)
        self.report["metadata"]["validate_engine_version"] = "0.1.0"
        for case in self.report["cases"]:
            case["metadata"].pop("native_log_sha256")
            case["metadata"].pop("native_moves")
            case["metadata"].pop("native_actions")
        _write(self.copy / "run_report.json", self.report)
        with patch("labdojo.validate.runner.resolve_scheduler", side_effect=AssertionError("import")):
            self.assertTrue(replay_run_record(self.copy).ok)
            summary = RunReport.from_dict(self.report)
            self.assertFalse(compare_runs(summary, summary).comparability.comparable)
            verified = read_verified_record(self.copy).report
            self.assertEqual(compare_runs(verified, verified).exit_code, EXIT_PASS)
            altered = replace(verified, expected_case_ids=())
            self.assertFalse(compare_runs(altered, altered).comparability.comparable)
            self.assertEqual(rerun_run_record(self.copy, scheduler="scheduler_a").exit_code, EXIT_INCONCLUSIVE)
            code, result = _cli("compare", "--baseline", str(self.complete), "--candidate", str(self.copy))
            self.assertEqual(code, EXIT_INCONCLUSIVE)
            self.assertIn("validate_engine_version", str(result["comparability"]["mismatches"]))
            native = self.copy / "cases/receipt_lost/native_action_log.jsonl"
            native.write_bytes(native.read_bytes().split(b"\n", 1)[0] + b"\n")
            self._reject("native action sequence", EXIT_VIOLATION)


if __name__ == "__main__":
    unittest.main()
