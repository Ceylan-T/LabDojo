"""End-to-end Python-transport A/B validation demo for LabDojo Validate.

Runs SchedulerA (compliant baseline) and SchedulerB (defective candidate) across
the full 15-scenario commissioning suite over the in-process Python driver,
persists JSON, Markdown, and standalone offline HTML comparison reports, prints
a bilingual summary, and exits with the real Validate exit code (0/1/2).

Usage:
    python -B -m labdojo.validate.examples.run_python_demo --out /tmp/validate_py_demo
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys

from ..ci import build_ci_summary, render_ci_summary_md
from ..compare import compare_runs
from ..contract import (
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    EXIT_VIOLATION,
    ComparisonReport,
)
from ..report_html import write_report_html
from ..report_schema import write_report_json
from ..runner import ValidationRunner


def _print_comparison_summary(
    comparison: ComparisonReport,
    *,
    transport_label: str,
    json_path: Path,
    html_path: Path,
    md_path: Path,
    extra_lines: Sequence[str] = (),
) -> None:
    summary = build_ci_summary(comparison)
    counts = summary["counts"]
    print(f"=== LabDojo Validate {transport_label} A/B Demo ===", flush=True)
    print(
        f"Baseline (基线):  {summary['baseline_scheduler']} -> "
        f"{comparison.baseline.verdict} ({comparison.baseline.passed_cases}/{comparison.baseline.total_cases} passed, "
        f"exit={comparison.baseline.exit_code})",
        flush=True,
    )
    print(
        f"Candidate (候选): {summary['candidate_scheduler']} -> "
        f"{comparison.candidate.verdict} ({comparison.candidate.passed_cases}/{comparison.candidate.total_cases} passed, "
        f"{comparison.candidate.failed_cases} failed, exit={comparison.candidate.exit_code})",
        flush=True,
    )
    print(
        f"Comparison (对比): verdict={summary['verdict']} exit_code={summary['exit_code']} "
        f"comparable={summary['comparable']} | "
        f"regression={counts['regression']} unchanged_pass={counts['unchanged_pass']} "
        f"existing_issue={counts['existing_issue']} fixed={counts['fixed']} "
        f"incomparable={counts['incomparable']}",
        flush=True,
    )
    for line in extra_lines:
        print(line, flush=True)

    if summary["regression_cases"]:
        print("Regressions detected (检出的回归场景):", flush=True)
        for item in summary["regression_cases"]:
            step = item.get("step_index")
            kind = item.get("divergence_kind")
            reason = item.get("reason", "")
            print(f"  - {item['case_id']}: step={step} ({kind}) {reason}", flush=True)

    print(f"Artifacts (报告产物):", flush=True)
    print(f"  JSON:     {json_path}", flush=True)
    print(f"  HTML:     {html_path}", flush=True)
    print(f"  Markdown: {md_path}", flush=True)
    print(
        "Exit Code Contract (退出码契约): 0=PASS, 1=FAIL/VIOLATION (gate blocked), "
        "2=INCONCLUSIVE/INCOMPARABLE",
        flush=True,
    )


def run_python_demo(
    *,
    out_dir: Path | str,
    suite: str = "validate_suite_v1",
    cases: Sequence[str] | None = None,
    seed: int | None = None,
    adapter: str = "synthetic_enterprise",
) -> tuple[ComparisonReport, Path, Path, Path]:
    """Execute the full Python-transport A/B demo and persist reports."""
    target_dir = Path(out_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    runner = ValidationRunner()
    baseline_report = runner.run(
        "scheduler_a",
        suite=suite,
        cases=cases,
        transport="python",
        adapter=adapter,
        seed=seed,
        out_dir=target_dir / "baseline",
    )
    candidate_report = runner.run(
        "scheduler_b",
        suite=suite,
        cases=cases,
        transport="python",
        adapter=adapter,
        seed=seed,
        out_dir=target_dir / "candidate",
    )

    replay_cmd = (
        f"python -B -m labdojo validate compare --baseline scheduler_a "
        f"--candidate scheduler_b --transport python --suite {suite}"
    )
    comparison = compare_runs(
        baseline_report,
        candidate_report,
        replay_command=replay_cmd,
    )

    json_path = write_report_json(comparison, target_dir / "comparison_report.json")
    html_path = write_report_html(comparison, target_dir / "comparison_report.html")
    md_path = target_dir / "ci_summary.md"
    md_path.write_text(render_ci_summary_md(comparison), encoding="utf-8")
    return comparison, json_path, html_path, md_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -B -m labdojo.validate.examples.run_python_demo",
        description="Run SchedulerA vs SchedulerB across all 15 scenarios over the Python Validate driver.",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="Output directory for baseline/candidate runs, comparison_report.json, and comparison_report.html.",
    )
    parser.add_argument(
        "--suite",
        default="validate_suite_v1",
        help="Validation suite identifier or TOML/JSON path (default: validate_suite_v1).",
    )
    parser.add_argument(
        "--case",
        action="append",
        default=None,
        help="Optional case_id filter (repeatable; defaults to all 15 scenarios).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional deterministic seed override.",
    )
    parser.add_argument(
        "--adapter",
        default="synthetic_enterprise",
        help="Customer adapter name or config path (default: synthetic_enterprise).",
    )
    parser.add_argument(
        "--expect-regression",
        action="store_true",
        help="Verify that the real comparison exit code is 1 (regression blocked) without swallowing unexpected exit codes.",
    )
    parser.add_argument(
        "--json-stdout",
        action="store_true",
        help="Emit compact CI summary JSON to stdout instead of human-readable text.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    comparison, json_path, html_path, md_path = run_python_demo(
        out_dir=args.out,
        suite=args.suite,
        cases=args.case,
        seed=args.seed,
        adapter=args.adapter,
    )

    real_exit = int(comparison.exit_code)
    if args.json_stdout:
        summary = build_ci_summary(comparison)
        summary["comparison_report_json"] = str(json_path)
        summary["comparison_report_html"] = str(html_path)
        summary["ci_summary_md"] = str(md_path)
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True), flush=True)
    else:
        extra: list[str] = []
        if args.expect_regression:
            if real_exit == EXIT_VIOLATION:
                extra.append(
                    "Expect-Regression Check (预期阻断核验): real_exit_code=1 matched expected gate block; returning real exit code 1."
                )
            else:
                extra.append(
                    f"Expect-Regression Check (预期阻断核验): UNEXPECTED real_exit_code={real_exit} (expected 1)."
                )
        _print_comparison_summary(
            comparison,
            transport_label="Python",
            json_path=json_path,
            html_path=html_path,
            md_path=md_path,
            extra_lines=extra,
        )

    if args.expect_regression and real_exit != EXIT_VIOLATION:
        return EXIT_INCONCLUSIVE if real_exit == EXIT_PASS else real_exit
    return real_exit


if __name__ == "__main__":
    sys.exit(main())
