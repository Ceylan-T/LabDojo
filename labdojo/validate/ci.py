"""CI gate exit-code summary and Markdown report rendering for LabDojo Validate."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .compare import resolve_case_rule_diff
from .contract import (
    ALL_FAULT_TYPES,
    DIFF_CATEGORIES,
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    EXIT_VIOLATION,
    ComparisonReport,
    RunReport,
)
from .report_schema import normalize_report_payload


def _format_rule_diff_md(rule_diff: Mapping[str, list[str]]) -> str:
    parts: list[str] = []
    if rule_diff["new_blocking_rule_ids"]:
        parts.append("new: " + ", ".join(f"`{r}`" for r in rule_diff["new_blocking_rule_ids"]))
    if rule_diff["existing_blocking_rule_ids"]:
        parts.append("existing: " + ", ".join(f"`{r}`" for r in rule_diff["existing_blocking_rule_ids"]))
    if rule_diff["fixed_blocking_rule_ids"]:
        parts.append("fixed: " + ", ".join(f"`{r}`" for r in rule_diff["fixed_blocking_rule_ids"]))
    return "; ".join(parts) if parts else "none"


def _gate_status_for_exit(exit_code: int) -> str:
    if exit_code == EXIT_PASS:
        return "pass"
    if exit_code == EXIT_VIOLATION:
        return "block"
    return "inconclusive"


def build_ci_summary(
    report: RunReport | ComparisonReport | Mapping[str, Any],
) -> dict[str, Any]:
    """Build a structured CI summary dictionary from a RunReport or ComparisonReport."""
    payload = normalize_report_payload(report)
    kind = str(payload["report_kind"])
    verdict = str(payload["verdict"])
    exit_code = int(payload["exit_code"])

    if kind == "run":
        meta = payload["metadata"]
        summary = payload["summary"]
        cases = list(payload.get("cases", ()))
        expected = [str(cid) for cid in payload.get("expected_case_ids", ())]
        executed_ids = {str(c["case_id"]) for c in cases}
        missing_expected = [cid for cid in expected if cid not in executed_ids]
        failed_cases = [str(c["case_id"]) for c in cases if c.get("verdict") == "FAIL"]
        inconclusive_cases = [str(c["case_id"]) for c in cases if c.get("verdict") == "INCONCLUSIVE"]

        fault_cov = payload.get("fault_coverage", {})
        triggered_types = sum(
            1
            for ft in ALL_FAULT_TYPES
            if isinstance(fault_cov.get(ft), Mapping)
            and int(fault_cov[ft].get("triggered_count", 0)) > 0
        )

        return {
            "report_kind": "run",
            "verdict": verdict,
            "exit_code": exit_code,
            "gate_status": _gate_status_for_exit(exit_code),
            "run_id": str(meta["run_id"]),
            "suite_id": str(meta["suite_id"]),
            "suite_digest": str(meta["suite_digest"]),
            "scheduler_name": str(meta["scheduler_name"]),
            "scheduler_version": str(meta["scheduler_version"]),
            "transport": str(meta["transport"]),
            "adapter_name": str(meta["adapter_name"]),
            "adapter_digest": str(meta["adapter_digest"]),
            "seed": int(meta["seed"]),
            "sim_evaluation_version": str(meta["sim_evaluation_version"]),
            "source_commit": str(meta["source_commit"]),
            "parameter_snapshot_digest": str(meta["parameter_snapshot_digest"]),
            "total_cases": int(summary["total_cases"]),
            "passed_cases": int(summary["passed_cases"]),
            "failed_cases": int(summary["failed_cases"]),
            "inconclusive_cases": int(summary["inconclusive_cases"]),
            "pass_rate": float(summary.get("pass_rate", 0.0)),
            "missing_expected_cases": missing_expected,
            "failed_case_ids": failed_cases,
            "inconclusive_case_ids": inconclusive_cases,
            "fault_coverage_triggered": triggered_types,
            "fault_coverage_total": len(ALL_FAULT_TYPES),
            "replay_command": str(payload.get("replay_command", "")),
        }

    # ComparisonReport summary
    base_meta = payload["baseline"]["metadata"]
    cand_meta = payload["candidate"]["metadata"]
    comp = payload["comparability"]
    counts = {cat: int(payload["counts"].get(cat, 0)) for cat in DIFF_CATEGORIES}
    case_diffs = list(payload.get("case_diffs", ()))

    regression_details: list[dict[str, Any]] = []
    existing_issue_ids: list[str] = []
    fixed_ids: list[str] = []
    incomparable_ids: list[str] = []
    case_rule_diffs: list[dict[str, Any]] = []
    rule_diff_counts = {"new": 0, "existing": 0, "fixed": 0}
    for diff in case_diffs:
        cid = str(diff["case_id"])
        dcat = str(diff["diff_category"])
        rule_diff = resolve_case_rule_diff(diff)
        rule_diff_counts["new"] += len(rule_diff["new_blocking_rule_ids"])
        rule_diff_counts["existing"] += len(rule_diff["existing_blocking_rule_ids"])
        rule_diff_counts["fixed"] += len(rule_diff["fixed_blocking_rule_ids"])
        case_rule_diffs.append(
            {
                "case_id": cid,
                "diff_category": dcat,
                "new_blocking_rule_ids": rule_diff["new_blocking_rule_ids"],
                "existing_blocking_rule_ids": rule_diff["existing_blocking_rule_ids"],
                "fixed_blocking_rule_ids": rule_diff["fixed_blocking_rule_ids"],
            }
        )
        if dcat == "regression":
            fdiv = diff.get("first_divergence")
            regression_details.append(
                {
                    "case_id": cid,
                    "step_index": fdiv.get("step_index") if isinstance(fdiv, Mapping) else None,
                    "sim_time_s": fdiv.get("sim_time_s") if isinstance(fdiv, Mapping) else None,
                    "divergence_kind": fdiv.get("divergence_kind") if isinstance(fdiv, Mapping) else None,
                    "reason": fdiv.get("reason") if isinstance(fdiv, Mapping) else "",
                    "new_blocking_rule_ids": rule_diff["new_blocking_rule_ids"],
                    "existing_blocking_rule_ids": rule_diff["existing_blocking_rule_ids"],
                    "fixed_blocking_rule_ids": rule_diff["fixed_blocking_rule_ids"],
                }
            )
        elif dcat == "existing_issue":
            existing_issue_ids.append(cid)
        elif dcat == "fixed":
            fixed_ids.append(cid)
        elif dcat == "incomparable":
            incomparable_ids.append(cid)

    return {
        "report_kind": "comparison",
        "verdict": verdict,
        "exit_code": exit_code,
        "gate_status": _gate_status_for_exit(exit_code),
        "comparable": bool(comp["comparable"]),
        "comparability_mismatches": list(comp.get("mismatches", ())),
        "suite_id": str(cand_meta["suite_id"]),
        "suite_digest": str(cand_meta["suite_digest"]),
        "transport": str(cand_meta["transport"]),
        "adapter_name": str(cand_meta["adapter_name"]),
        "seed": int(cand_meta["seed"]),
        "sim_evaluation_version": str(cand_meta["sim_evaluation_version"]),
        "validate_engine_version": str(cand_meta.get("validate_engine_version", "")),
        "source_commit": str(cand_meta["source_commit"]),
        "parameter_snapshot_digest": str(cand_meta["parameter_snapshot_digest"]),
        "baseline_scheduler": f"{base_meta['scheduler_name']} ({base_meta['scheduler_version']})",
        "candidate_scheduler": f"{cand_meta['scheduler_name']} ({cand_meta['scheduler_version']})",
        "total_cases": len(case_diffs),
        "counts": counts,
        "rule_diff_counts": rule_diff_counts,
        "case_rule_diffs": case_rule_diffs,
        "regression_cases": regression_details,
        "existing_issue_case_ids": existing_issue_ids,
        "fixed_case_ids": fixed_ids,
        "incomparable_case_ids": incomparable_ids,
        "replay_command": str(payload.get("replay_command", "")),
    }


def render_ci_summary_md(
    report: RunReport | ComparisonReport | Mapping[str, Any],
) -> str:
    """Render a clean Markdown summary for CI logs and GitHub Step Summaries."""
    payload = normalize_report_payload(report)
    summary = build_ci_summary(payload)
    lines: list[str] = []

    if summary["report_kind"] == "run":
        lines.append(
            f"## LabDojo Validate Run Summary: {summary['verdict']} (exit {summary['exit_code']})"
        )
        lines.append("")
        lines.append("| Field | Value |")
        lines.append("| --- | --- |")
        lines.append(f"| Scheduler | `{summary['scheduler_name']}` ({summary['scheduler_version']}) |")
        lines.append(f"| Suite | `{summary['suite_id']}` (`{summary['suite_digest'][:12]}`) |")
        lines.append(f"| Transport | `{summary['transport']}` |")
        lines.append(f"| Adapter | `{summary['adapter_name']}` (`{summary['adapter_digest'][:12]}`) |")
        lines.append(f"| Seed | `{summary['seed']}` |")
        lines.append(f"| Sim Evaluation Version | `{summary['sim_evaluation_version'][:16]}` |")
        lines.append(f"| Parameter Snapshot | `{summary['parameter_snapshot_digest'][:16]}` |")
        lines.append(
            f"| Cases | {summary['passed_cases']} passed, {summary['failed_cases']} failed, "
            f"{summary['inconclusive_cases']} inconclusive / {summary['total_cases']} total "
            f"({summary['pass_rate'] * 100:.1f}%) |"
        )
        lines.append(
            f"| Fault Coverage | {summary['fault_coverage_triggered']} / "
            f"{summary['fault_coverage_total']} canonical fault types triggered |"
        )
        lines.append("")

        if summary["missing_expected_cases"]:
            lines.append(
                "Missing required cases: "
                + ", ".join(f"`{cid}`" for cid in summary["missing_expected_cases"])
            )
            lines.append("")

        cases = list(payload.get("cases", ()))
        if cases:
            lines.append("### Scenario Results")
            lines.append("")
            lines.append("| Case | Verdict | Exit | Sim Time (s) | Events | Violations |")
            lines.append("| --- | --- | --- | --- | --- | --- |")
            for case in cases:
                viols = [str(v.get("rule_id", "")) for v in case.get("violations", ())]
                viol_str = ", ".join(dict.fromkeys(viols)) if viols else "none"
                lines.append(
                    f"| `{case['case_id']}` | {case['verdict']} | {case['exit_code']} | "
                    f"{float(case.get('sim_time_s', 0.0)):.2f} | {int(case.get('event_count', 0))} | "
                    f"{viol_str} |"
                )
            lines.append("")

        if summary["replay_command"]:
            lines.append("### Replay Command")
            lines.append("")
            lines.append(f"```bash\n{summary['replay_command']}\n```")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    # ComparisonReport Markdown
    lines.append(
        f"## LabDojo Validate Comparison Summary: {summary['verdict']} (exit {summary['exit_code']})"
    )
    lines.append("")
    lines.append("| Field | Value |")
    lines.append("| --- | --- |")
    lines.append(f"| Baseline | `{summary['baseline_scheduler']}` |")
    lines.append(f"| Candidate | `{summary['candidate_scheduler']}` |")
    lines.append(f"| Suite | `{summary['suite_id']}` (`{summary['suite_digest'][:12]}`) |")
    lines.append(f"| Transport | `{summary['transport']}` |")
    lines.append(f"| Adapter | `{summary['adapter_name']}` |")
    lines.append(f"| Seed | `{summary['seed']}` |")
    lines.append(f"| Comparable | `{summary['comparable']}` |")
    lines.append(f"| Sim Evaluation Version | `{summary['sim_evaluation_version'][:16]}` |")
    if summary.get("validate_engine_version"):
        lines.append(f"| Validate Engine Version | `{summary['validate_engine_version']}` |")
    lines.append(f"| Parameter Snapshot | `{summary['parameter_snapshot_digest'][:16]}` |")
    lines.append("")

    if not summary["comparable"]:
        lines.append("### Comparability Mismatches")
        lines.append("")
        for item in summary["comparability_mismatches"]:
            lines.append(f"- {item}")
        lines.append("")

    counts = summary["counts"]
    lines.append("### Diff Classification Counts")
    lines.append("")
    lines.append("| Category | Count |")
    lines.append("| --- | --- |")
    for cat in DIFF_CATEGORIES:
        lines.append(f"| `{cat}` | {counts.get(cat, 0)} |")
    lines.append("")

    case_diffs = list(payload.get("case_diffs", ()))
    if case_diffs:
        lines.append("### Case Comparison")
        lines.append("")
        lines.append("| Case | Baseline | Candidate | Diff Category | Blocking Rule Diff | First Divergence |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for diff in case_diffs:
            rule_diff_str = _format_rule_diff_md(resolve_case_rule_diff(diff))
            fdiv = diff.get("first_divergence")
            if isinstance(fdiv, Mapping):
                div_str = (
                    f"step {fdiv.get('step_index')} "
                    f"({fdiv.get('divergence_kind')}, t={float(fdiv.get('sim_time_s', 0.0)):.2f}s)"
                )
            else:
                div_str = "none"
            lines.append(
                f"| `{diff['case_id']}` | {diff.get('baseline_verdict') or 'N/A'} | "
                f"{diff.get('candidate_verdict') or 'N/A'} | `{diff['diff_category']}` | "
                f"{rule_diff_str} | {div_str} |"
            )
        lines.append("")

    if summary["replay_command"]:
        lines.append("### Replay Command")
        lines.append("")
        lines.append(f"```bash\n{summary['replay_command']}\n```")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


__all__ = [
    "build_ci_summary",
    "render_ci_summary_md",
]
