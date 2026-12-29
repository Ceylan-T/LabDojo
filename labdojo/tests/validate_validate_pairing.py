"""Regression tests for rule-level A/B pairing, engine version checks, and report rendering."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from labdojo.validate.ci import build_ci_summary, render_ci_summary_md
from labdojo.validate.compare import (
    COMPARABILITY_FIELDS,
    _classify_comparable_pair,
    check_comparability,
    compare_runs,
    resolve_case_rule_diff,
)
from labdojo.validate.contract import (
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    EXIT_VIOLATION,
    CaseVerdict,
    ComparisonReport,
    RuleViolation,
    RunMetadata,
    RunReport,
    ValidationEvent,
    canonical_sha256,
)
from labdojo.validate.events import compute_events_digest
from labdojo.validate.evidence import verify_evidence
from labdojo.validate.archive import read_verified_record
from labdojo.validate.examples.scheduler_a import SchedulerA
from labdojo.validate.examples.scheduler_b import SchedulerB
from labdojo.validate.runner import ValidationRunner, compute_fault_coverage
from labdojo.validate.scenario import default_suite_spec
from labdojo.validate.report_html import render_report_html
from labdojo.validate.report_schema import load_report_json, write_report_json


def _make_violation(
    rule_id: str,
    *,
    severity: str = "blocking",
    category: str = "scheduler_behavior",
    message: str | None = None,
) -> RuleViolation:
    return RuleViolation(
        rule_id=rule_id,
        category=category,  # type: ignore[arg-type]
        severity=severity,  # type: ignore[arg-type]
        message=message or f"Violation for {rule_id or '<empty>'}",
    )


def _make_event(
    *,
    run_id: str,
    case_id: str,
    seq: int,
    op: str,
    sim_time_s: float = 1.0,
) -> ValidationEvent:
    return ValidationEvent(
        run_id=run_id,
        case_id=case_id,
        session_id=f"sess-{run_id}",
        event_seq=seq,
        sim_time_s=sim_time_s,
        wall_time_s=0.01 * seq,
        caller="scheduler",
        transport="python",
        event_type="operation_completed",
        operation=op,
        operation_id=f"op-{seq}",
        attempt_id=f"att-{seq}",
        device_id="reader",
        carrier_id="plate-1",
        accepted=True,
        effective=True,
        delivered=True,
        client_confirmed=True,
    )


def _make_case(
    case_id: str,
    *,
    verdict: str,
    violations: tuple[RuleViolation, ...] = (),
    events: tuple[ValidationEvent, ...] = (),
    title: str | None = None,
    seed: int = 20261226,
    scenario_digest: str = "sc-digest-1234567890abcdef",
) -> CaseVerdict:
    exit_code = (
        EXIT_PASS
        if verdict == "PASS"
        else (EXIT_VIOLATION if verdict == "FAIL" else EXIT_INCONCLUSIVE)
    )
    return CaseVerdict(
        case_id=case_id,
        title=title or f"Case {case_id}",
        category="fault_recovery",
        transport="python",
        verdict=verdict,  # type: ignore[arg-type]
        exit_code=exit_code,
        required=True,
        seed=seed,
        scenario_digest=scenario_digest,
        sim_time_s=2.0,
        wall_time_ms=10.0,
        event_count=len(events),
        event_digest=f"ev-{case_id}-{verdict}",
        final_carrier_slots={"plate-1": "reader.tray"},
        fault_evidence=(),
        violations=violations,
        events=events,
    )


def _make_run_report(
    *,
    run_id: str,
    scheduler_version: str,
    cases: tuple[CaseVerdict, ...],
    validate_engine_version: str = "0.1.0",
) -> RunReport:
    # These fixtures exercise rule pairing separately from the rule engine.
    stamped = []
    for case in cases:
        events = case.events or (_make_event(run_id=run_id, case_id=case.case_id, seq=1, op="read_state"),)
        stamped.append(replace(
            case, events=events, event_count=len(events), event_digest=compute_events_digest(events),
            metadata={"executed": True, "session_id": f"sess-{run_id}"},
        ))
    cases = tuple(stamped)
    passed = sum(1 for c in cases if c.verdict == "PASS")
    failed = sum(1 for c in cases if c.verdict == "FAIL")
    inconclusive = sum(1 for c in cases if c.verdict == "INCONCLUSIVE")
    if failed > 0:
        verdict = "FAIL"
        exit_code = EXIT_VIOLATION
    elif inconclusive > 0 or not cases:
        verdict = "INCONCLUSIVE"
        exit_code = EXIT_INCONCLUSIVE
    else:
        verdict = "PASS"
        exit_code = EXIT_PASS

    meta = RunMetadata(
        run_id=run_id,
        suite_id="pairing_test_suite",
        suite_digest="1" * 64,
        scheduler_name="PairingScheduler",
        scheduler_version=scheduler_version,
        transport="python",
        adapter_name="synthetic_enterprise",
        adapter_digest="2" * 64,
        sim_evaluation_version="3" * 64,
        source_commit="880f6987" + "0" * 32,
        parameter_snapshot_digest=canonical_sha256({}),
        parameter_snapshot={"digest": canonical_sha256({})},
        seed=20261226,
        validate_engine_version=validate_engine_version,
        created_utc="2026-12-26T00:00:00Z",
    )
    return RunReport(
        metadata=meta,
        verdict=verdict,  # type: ignore[arg-type]
        exit_code=exit_code,
        total_cases=len(cases),
        passed_cases=passed,
        failed_cases=failed,
        inconclusive_cases=inconclusive,
        expected_case_ids=tuple(c.case_id for c in cases),
        fault_coverage=compute_fault_coverage(cases),
        cases=cases,
        replay_command="python -B -m labdojo validate compare --baseline base --candidate cand",
    )


class TestArchivedRuleChanges(unittest.TestCase):
    def test_two_actual_failures_can_fix_keep_and_introduce_rules(self) -> None:
        class SlowScheduler(SchedulerA):
            name = "slow-baseline"

            def run_scenario(self, task, driver, *, secondary_driver=None):
                outcome = super().run_scenario(task, driver, secondary_driver=secondary_driver)
                driver.advance_time(150.0)
                return outcome

        suite = default_suite_spec()
        case = next(s for s in suite.scenarios if s.case_id == "receipt_lost")
        case = replace(case, expectation=replace(case.expectation, max_attempts=1))
        suite = replace(suite, scenarios=(case,))
        for transport in ("python", "http"):
            with self.subTest(transport=transport), tempfile.TemporaryDirectory() as temp:
                reports = []
                for scheduler in (SlowScheduler(), SchedulerB()):
                    target = Path(temp, scheduler.name)
                    ValidationRunner().run(scheduler, suite=suite, transport=transport, out_dir=target)
                    report = read_verified_record(target).report
                    self.assertEqual(report.verdict, "FAIL")
                    reports.append(report)
                comparison = compare_runs(reports[0], reports[1])
                self.assertEqual(comparison.exit_code, EXIT_VIOLATION)
                diff, = comparison.case_diffs
                self.assertEqual(diff.diff_category, "regression")
                self.assertEqual(diff.new_blocking_rule_ids, ("NO_BLIND_RETRY_AFTER_RECEIPT_LOSS",))
                self.assertEqual(diff.existing_blocking_rule_ids, ("MAX_ATTEMPTS_EXCEEDED",))
                self.assertEqual(diff.fixed_blocking_rule_ids, ("MAX_SIM_TIME_EXCEEDED",))


class TestRuleLevelPairing(unittest.TestCase):
    def setUp(self) -> None:
        # These are arbitrary rule IDs for the diff algorithm, with no real
        # workcell. The archive and end-to-end suites exercise re-adjudication.
        gate = patch("labdojo.validate.compare.verify_for_comparison", verify_evidence)
        gate.start()
        self.addCleanup(gate.stop)

    def test_complete_rule_replacement_both_fail_marks_regression(self) -> None:
        base = _make_run_report(
            run_id="base-replace",
            scheduler_version="1.0.0",
            cases=(
                _make_case(
                    "case_replace",
                    verdict="FAIL",
                    violations=(_make_violation("RULE_A"),),
                    events=(_make_event(run_id="base-replace", case_id="case_replace", seq=1, op="read_state"),),
                ),
            ),
        )
        cand = _make_run_report(
            run_id="cand-replace",
            scheduler_version="2.0.0",
            cases=(
                _make_case(
                    "case_replace",
                    verdict="FAIL",
                    violations=(_make_violation("RULE_B"),),
                    events=(_make_event(run_id="cand-replace", case_id="case_replace", seq=1, op="move_carrier"),),
                ),
            ),
        )
        cmp = compare_runs(base, cand)
        self.assertTrue(cmp.comparability.comparable)
        self.assertEqual(cmp.verdict, "FAIL")
        self.assertEqual(cmp.exit_code, EXIT_VIOLATION)
        self.assertEqual(cmp.counts["regression"], 1)
        self.assertEqual(cmp.counts["existing_issue"], 0)
        self.assertEqual(cmp.counts["fixed"], 0)

        diff = cmp.case_diffs[0]
        self.assertEqual(diff.diff_category, "regression")
        self.assertEqual(diff.new_blocking_rule_ids, ("RULE_B",))
        self.assertEqual(diff.existing_blocking_rule_ids, ())
        self.assertEqual(diff.fixed_blocking_rule_ids, ("RULE_A",))
        self.assertIsNotNone(diff.first_divergence)

    def test_partial_rule_overlap_both_fail_marks_regression_with_full_details(self) -> None:
        base = _make_run_report(
            run_id="base-overlap",
            scheduler_version="1.0.0",
            cases=(
                _make_case(
                    "case_overlap",
                    verdict="FAIL",
                    violations=(_make_violation("RULE_1"), _make_violation("RULE_2")),
                ),
            ),
        )
        cand = _make_run_report(
            run_id="cand-overlap",
            scheduler_version="2.0.0",
            cases=(
                _make_case(
                    "case_overlap",
                    verdict="FAIL",
                    violations=(_make_violation("RULE_2"), _make_violation("RULE_3")),
                ),
            ),
        )
        cmp = compare_runs(base, cand)
        self.assertEqual(cmp.verdict, "FAIL")
        self.assertEqual(cmp.exit_code, EXIT_VIOLATION)
        self.assertEqual(cmp.counts["regression"], 1)
        self.assertEqual(cmp.counts["existing_issue"], 0)
        self.assertEqual(cmp.counts["fixed"], 0)

        diff = cmp.case_diffs[0]
        self.assertEqual(diff.diff_category, "regression")
        self.assertEqual(diff.new_blocking_rule_ids, ("RULE_3",))
        self.assertEqual(diff.existing_blocking_rule_ids, ("RULE_2",))
        self.assertEqual(diff.fixed_blocking_rule_ids, ("RULE_1",))

    def test_subset_rules_both_fail_blocks_release_and_preserves_fixed_details(self) -> None:
        base = _make_run_report(
            run_id="base-subset",
            scheduler_version="1.0.0",
            cases=(
                _make_case(
                    "case_subset",
                    verdict="FAIL",
                    violations=(_make_violation("RULE_KEEP"), _make_violation("RULE_FIXED")),
                ),
            ),
        )
        cand = _make_run_report(
            run_id="cand-subset",
            scheduler_version="2.0.0",
            cases=(
                _make_case(
                    "case_subset",
                    verdict="FAIL",
                    violations=(_make_violation("RULE_KEEP"),),
                ),
            ),
        )
        cmp = compare_runs(base, cand)
        self.assertEqual(cmp.verdict, "FAIL")
        self.assertEqual(cmp.exit_code, EXIT_VIOLATION)
        self.assertEqual(cmp.counts["regression"], 0)
        self.assertEqual(cmp.counts["existing_issue"], 1)
        self.assertEqual(cmp.counts["fixed"], 0)

        diff = cmp.case_diffs[0]
        self.assertEqual(diff.diff_category, "existing_issue")
        self.assertEqual(diff.new_blocking_rule_ids, ())
        self.assertEqual(diff.existing_blocking_rule_ids, ("RULE_KEEP",))
        self.assertEqual(diff.fixed_blocking_rule_ids, ("RULE_FIXED",))

    def test_superset_rules_both_fail_marks_regression(self) -> None:
        base = _make_run_report(
            run_id="base-superset",
            scheduler_version="1.0.0",
            cases=(
                _make_case(
                    "case_superset",
                    verdict="FAIL",
                    violations=(_make_violation("RULE_1"),),
                ),
            ),
        )
        cand = _make_run_report(
            run_id="cand-superset",
            scheduler_version="2.0.0",
            cases=(
                _make_case(
                    "case_superset",
                    verdict="FAIL",
                    violations=(_make_violation("RULE_1"), _make_violation("RULE_2")),
                ),
            ),
        )
        cmp = compare_runs(base, cand)
        self.assertEqual(cmp.verdict, "FAIL")
        self.assertEqual(cmp.exit_code, EXIT_VIOLATION)
        diff = cmp.case_diffs[0]
        self.assertEqual(diff.diff_category, "regression")
        self.assertEqual(diff.new_blocking_rule_ids, ("RULE_2",))
        self.assertEqual(diff.existing_blocking_rule_ids, ("RULE_1",))
        self.assertEqual(diff.fixed_blocking_rule_ids, ())

    def test_identical_blocking_rules_both_fail_marks_existing_issue_and_ignores_non_blocking(self) -> None:
        base = _make_run_report(
            run_id="base-same",
            scheduler_version="1.0.0",
            cases=(
                _make_case(
                    "case_same",
                    verdict="FAIL",
                    violations=(
                        _make_violation("RULE_2"),
                        _make_violation("RULE_1"),
                        _make_violation("RULE_1"),
                        _make_violation("WARN_BASE", severity="warning"),
                    ),
                ),
            ),
        )
        cand = _make_run_report(
            run_id="cand-same",
            scheduler_version="2.0.0",
            cases=(
                _make_case(
                    "case_same",
                    verdict="FAIL",
                    violations=(
                        _make_violation("RULE_1"),
                        _make_violation("RULE_2"),
                        _make_violation("WARN_CAND", severity="warning"),
                        _make_violation("INC_CAND", severity="inconclusive"),
                    ),
                ),
            ),
        )
        cmp = compare_runs(base, cand)
        self.assertEqual(cmp.verdict, "FAIL")
        self.assertEqual(cmp.exit_code, EXIT_VIOLATION)
        self.assertEqual(cmp.counts["existing_issue"], 1)
        self.assertEqual(cmp.counts["regression"], 0)

        diff = cmp.case_diffs[0]
        self.assertEqual(diff.diff_category, "existing_issue")
        self.assertEqual(diff.new_blocking_rule_ids, ())
        self.assertEqual(diff.existing_blocking_rule_ids, ("RULE_1", "RULE_2"))
        self.assertEqual(diff.fixed_blocking_rule_ids, ())

    def test_unclassifiable_failures_conservatively_mark_regression(self) -> None:
        scenarios = (
            (
                "both_empty_violations",
                (),
                (),
                (),
                (),
                (),
            ),
            (
                "cand_empty_violations",
                (_make_violation("RULE_A"),),
                (),
                (),
                (),
                (),
            ),
            (
                "cand_warning_only",
                (_make_violation("RULE_A"),),
                (_make_violation("WARN_ONLY", severity="warning"),),
                (),
                (),
                (),
            ),
            (
                "base_empty_violations",
                (),
                (_make_violation("RULE_B"),),
                ("RULE_B",),
                (),
                (),
            ),
            (
                "cand_blank_blocking_rule_id",
                (_make_violation("RULE_A"), _make_violation("RULE_B")),
                (_make_violation("RULE_A"), _make_violation("   ")),
                (),
                ("RULE_A",),
                (),
            ),
            (
                "base_blank_blocking_rule_id",
                (_make_violation("RULE_A"), _make_violation("")),
                (_make_violation("RULE_A"),),
                (),
                ("RULE_A",),
                (),
            ),
        )
        for label, base_viols, cand_viols, exp_new, exp_existing, exp_fixed in scenarios:
            with self.subTest(case=label):
                base = _make_run_report(
                    run_id=f"base-{label}",
                    scheduler_version="1.0.0",
                    cases=(_make_case("case_unclass", verdict="FAIL", violations=base_viols),),
                )
                cand = _make_run_report(
                    run_id=f"cand-{label}",
                    scheduler_version="2.0.0",
                    cases=(_make_case("case_unclass", verdict="FAIL", violations=cand_viols),),
                )
                category, notes, new, existing, fixed = _classify_comparable_pair(
                    base.cases[0], cand.cases[0],
                )
                self.assertEqual(category, "regression")
                self.assertEqual((new, existing, fixed), (exp_new, exp_existing, exp_fixed))
                self.assertIn("unclassifiable", notes.lower())
                # A stored FAIL with no blocking violation is self-contradictory.
                if any(not any(v.severity == "blocking" for v in violations)
                       for violations in (base_viols, cand_viols)):
                    self.assertEqual(compare_runs(base, cand).exit_code, EXIT_INCONCLUSIVE)

    def test_validate_engine_version_mismatch_and_missing_rejected(self) -> None:
        self.assertIn("validate_engine_version", COMPARABILITY_FIELDS)
        base_ok = _make_run_report(
            run_id="base-ver",
            scheduler_version="1.0.0",
            cases=(_make_case("case_ok", verdict="PASS"),),
            validate_engine_version="0.1.0",
        )
        cand_ok = _make_run_report(
            run_id="cand-ver",
            scheduler_version="2.0.0",
            cases=(_make_case("case_ok", verdict="PASS"),),
            validate_engine_version="0.1.0",
        )
        self.assertTrue(check_comparability(base_ok, cand_ok).comparable)

        version_pairs: tuple[tuple[str, object, object], ...] = (
            ("mismatch", "0.1.0", "0.2.0"),
            ("baseline_empty", "", "0.1.0"),
            ("candidate_empty", "0.1.0", ""),
            ("both_empty", "", ""),
            ("baseline_whitespace", "   ", "0.1.0"),
            ("both_whitespace", "   ", "   "),
            ("baseline_none", None, "0.1.0"),
            ("candidate_none", "0.1.0", None),
            ("both_none", None, None),
        )
        for label, b_ver, c_ver in version_pairs:
            with self.subTest(case=label):
                b_rep = replace(base_ok, metadata=replace(base_ok.metadata, validate_engine_version=b_ver))  # type: ignore[arg-type]
                c_rep = replace(cand_ok, metadata=replace(cand_ok.metadata, validate_engine_version=c_ver))  # type: ignore[arg-type]
                chk = check_comparability(b_rep, c_rep)
                self.assertFalse(chk.comparable)
                self.assertTrue(any("validate_engine_version" in m for m in chk.mismatches))

                cmp = compare_runs(b_rep, c_rep)
                self.assertEqual(cmp.verdict, "INCONCLUSIVE")
                self.assertEqual(cmp.exit_code, EXIT_INCONCLUSIVE)
                self.assertEqual(cmp.counts["incomparable"], 1)
                self.assertEqual(cmp.case_diffs[0].diff_category, "incomparable")
                self.assertEqual(cmp.case_diffs[0].new_blocking_rule_ids, ())
                self.assertEqual(cmp.case_diffs[0].existing_blocking_rule_ids, ())
                self.assertEqual(cmp.case_diffs[0].fixed_blocking_rule_ids, ())

    def test_mixed_multi_case_suite_preserves_per_case_counts_and_blocks_old_issue(self) -> None:
        base = _make_run_report(
            run_id="base-mix",
            scheduler_version="1.0.0",
            cases=(
                _make_case("case_fixed", verdict="FAIL", violations=(_make_violation("R_OLD_ONLY"),)),
                _make_case("case_subset", verdict="FAIL", violations=(_make_violation("R_STILL"), _make_violation("R_SOLVED"))),
                _make_case("case_pass", verdict="PASS"),
            ),
        )
        cand = _make_run_report(
            run_id="cand-mix",
            scheduler_version="2.0.0",
            cases=(
                _make_case("case_fixed", verdict="PASS"),
                _make_case("case_subset", verdict="FAIL", violations=(_make_violation("R_STILL"),)),
                _make_case("case_pass", verdict="PASS"),
            ),
        )
        cmp = compare_runs(base, cand)
        self.assertEqual(cmp.verdict, "FAIL")
        self.assertEqual(cmp.exit_code, EXIT_VIOLATION)
        self.assertEqual(
            cmp.counts,
            {
                "regression": 0,
                "existing_issue": 1,
                "fixed": 1,
                "unchanged_pass": 1,
                "incomparable": 0,
            },
        )
        by_id = {d.case_id: d for d in cmp.case_diffs}
        self.assertEqual(by_id["case_fixed"].fixed_blocking_rule_ids, ("R_OLD_ONLY",))
        self.assertEqual(by_id["case_subset"].existing_blocking_rule_ids, ("R_STILL",))
        self.assertEqual(by_id["case_subset"].fixed_blocking_rule_ids, ("R_SOLVED",))

    def test_json_ci_and_offline_html_expose_rule_diffs_and_escape_xss(self) -> None:
        evil_rule = 'RULE_<img src=x onerror="alert(1)">'
        base = _make_run_report(
            run_id="base-render",
            scheduler_version="1.0.0",
            cases=(
                _make_case(
                    "case_overlap",
                    verdict="FAIL",
                    violations=(_make_violation("R_FIXED"), _make_violation("R_EXISTING")),
                ),
                _make_case(
                    "case_subset",
                    verdict="FAIL",
                    violations=(_make_violation("R_KEEP"), _make_violation("R_GONE")),
                ),
                _make_case("case_pass", verdict="PASS"),
            ),
        )
        cand = _make_run_report(
            run_id="cand-render",
            scheduler_version="2.0.0",
            cases=(
                _make_case(
                    "case_overlap",
                    verdict="FAIL",
                    violations=(_make_violation("R_EXISTING"), _make_violation(evil_rule)),
                ),
                _make_case(
                    "case_subset",
                    verdict="FAIL",
                    violations=(_make_violation("R_KEEP"),),
                ),
                _make_case("case_pass", verdict="PASS"),
            ),
        )
        cmp = compare_runs(base, cand)

        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "comparison_report.json"
            write_report_json(cmp, json_path)
            loaded_dict = load_report_json(json_path)
            loaded_obj = ComparisonReport.from_dict(loaded_dict)

        self.assertEqual(loaded_dict["counts"]["regression"], 1)
        self.assertEqual(loaded_dict["counts"]["existing_issue"], 1)
        self.assertEqual(loaded_dict["counts"]["unchanged_pass"], 1)
        self.assertEqual(loaded_obj.case_diffs[0].new_blocking_rule_ids, (evil_rule,))
        self.assertEqual(loaded_obj.case_diffs[0].existing_blocking_rule_ids, ("R_EXISTING",))
        self.assertEqual(loaded_obj.case_diffs[0].fixed_blocking_rule_ids, ("R_FIXED",))
        self.assertEqual(loaded_obj.case_diffs[1].existing_blocking_rule_ids, ("R_KEEP",))
        self.assertEqual(loaded_obj.case_diffs[1].fixed_blocking_rule_ids, ("R_GONE",))

        summary = build_ci_summary(loaded_dict)
        self.assertEqual(summary["counts"]["regression"], 1)
        self.assertEqual(summary["counts"]["existing_issue"], 1)
        self.assertEqual(summary["rule_diff_counts"], {"new": 1, "existing": 2, "fixed": 2})
        self.assertEqual(summary["regression_cases"][0]["new_blocking_rule_ids"], [evil_rule])
        self.assertEqual(summary["regression_cases"][0]["fixed_blocking_rule_ids"], ["R_FIXED"])

        md = render_ci_summary_md(loaded_dict)
        self.assertIn("Blocking Rule Diff", md)
        self.assertIn("R_EXISTING", md)
        self.assertIn("R_FIXED", md)
        self.assertIn("R_KEEP", md)
        self.assertIn("R_GONE", md)
        self.assertNotIn("\u2014", md)
        self.assertNotIn("\u2013", md)

        html_doc = render_report_html(loaded_dict)
        self.assertIn("阻断规则差异", html_doc)
        self.assertIn("按阻断规则统计", html_doc)
        self.assertIn("按场景统计，每个场景只计一次", html_doc)
        self.assertIn("=R_EXISTING", html_doc)
        self.assertIn("-R_FIXED", html_doc)
        self.assertIn("=R_KEEP", html_doc)
        self.assertIn("-R_GONE", html_doc)
        self.assertNotIn('<img src=x onerror="alert(1)">', html_doc)
        self.assertNotIn("\u2014", html_doc)
        self.assertNotIn("\u2013", html_doc)

        data_match = re.search(
            r'<script id="validate-report-data" type="application/json">(.*?)</script>',
            html_doc,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(data_match)
        assert data_match is not None
        vm = json.loads(data_match.group(1))
        self.assertEqual(vm["comparison"]["counts"]["regression"], 1)
        self.assertEqual(vm["comparison"]["counts"]["existing_issue"], 1)
        self.assertEqual(vm["comparison"]["rule_diff_counts"], {"new": 1, "existing": 2, "fixed": 2})
        self.assertEqual(vm["comparison"]["case_diffs"][0]["new_blocking_rule_ids"], [evil_rule])
        self.assertEqual(vm["comparison"]["case_diffs"][1]["fixed_blocking_rule_ids"], ["R_GONE"])

        node_bin = shutil.which("node")
        if node_bin is not None:
            app_matches = re.findall(r"<script>(.*?)</script>", html_doc, flags=re.DOTALL)
            self.assertEqual(len(app_matches), 1)
            proc = subprocess.run(
                [node_bin, "-e", "new Function(process.argv[1]);", app_matches[0]],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_legacy_comparison_report_backward_compatibility(self) -> None:
        base = _make_run_report(
            run_id="base-legacy",
            scheduler_version="1.0.0",
            cases=(
                _make_case("case_legacy", verdict="FAIL", violations=(_make_violation("R_OLD"), _make_violation("R_SHARED"))),
                _make_case("case_legacy_unclass", verdict="FAIL", violations=(_make_violation("R_BASE_ONLY"),)),
            ),
        )
        cand = _make_run_report(
            run_id="cand-legacy",
            scheduler_version="2.0.0",
            cases=(
                _make_case("case_legacy", verdict="FAIL", violations=(_make_violation("R_SHARED"), _make_violation("R_NEW"))),
                _make_case("case_legacy_unclass", verdict="FAIL", violations=(_make_violation(""),)),
            ),
        )
        cmp = compare_runs(base, cand)
        legacy_dict = cmp.to_dict(include_events=True)
        for diff in legacy_dict["case_diffs"]:
            diff.pop("new_blocking_rule_ids", None)
            diff.pop("existing_blocking_rule_ids", None)
            diff.pop("fixed_blocking_rule_ids", None)

        # Dataclass loader accepts legacy report cleanly without the new keys.
        loaded_obj = ComparisonReport.from_dict(legacy_dict)
        self.assertEqual(loaded_obj.case_diffs[0].new_blocking_rule_ids, ())
        self.assertEqual(loaded_obj.case_diffs[0].existing_blocking_rule_ids, ())
        self.assertEqual(loaded_obj.case_diffs[0].fixed_blocking_rule_ids, ())

        # Fallback helper conservatively resolves rule diffs for legacy dicts.
        resolved_0 = resolve_case_rule_diff(legacy_dict["case_diffs"][0])
        self.assertEqual(resolved_0["new_blocking_rule_ids"], ["R_NEW"])
        self.assertEqual(resolved_0["existing_blocking_rule_ids"], ["R_SHARED"])
        self.assertEqual(resolved_0["fixed_blocking_rule_ids"], ["R_OLD"])
        resolved_1 = resolve_case_rule_diff(legacy_dict["case_diffs"][1])
        self.assertEqual(resolved_1["fixed_blocking_rule_ids"], [])

        summary = build_ci_summary(legacy_dict)
        self.assertEqual(summary["counts"]["regression"], 2)
        self.assertEqual(summary["case_rule_diffs"][0]["new_blocking_rule_ids"], ["R_NEW"])

        md = render_ci_summary_md(legacy_dict)
        self.assertIn("R_NEW", md)
        self.assertIn("R_SHARED", md)
        self.assertIn("R_OLD", md)

        html_doc = render_report_html(legacy_dict)
        self.assertIn("+R_NEW", html_doc)
        self.assertIn("=R_SHARED", html_doc)
        self.assertIn("-R_OLD", html_doc)
        self.assertIn("未归类失败", html_doc)


if __name__ == "__main__":
    unittest.main()
