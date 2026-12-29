"""A/B version comparability verification and regression comparison for LabDojo Validate.

Enforces strict pre-comparison provenance checks so mismatched suites, seeds,
transports, adapters, simulator versions, or parameter snapshots are never
misattributed as regressions or fixes (all cases classified as 'incomparable',
overall verdict INCONCLUSIVE, exit code 2).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .analyzer import BehaviorAnalyzer
from .archive import verify_for_comparison
from .contract import (
    DIFF_CATEGORIES,
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    EXIT_VIOLATION,
    CaseVerdict,
    ComparabilityCheck,
    ComparisonCaseDiff,
    ComparisonReport,
    DiffCategory,
    RuleViolation,
    RunReport,
    VerdictStatus,
)

COMPARABILITY_FIELDS: tuple[str, ...] = (
    "suite_id",
    "suite_digest",
    "seed",
    "transport",
    "adapter_digest",
    "sim_evaluation_version",
    "parameter_snapshot_digest",
    "validate_engine_version",
)


def _extract_blocking_rule_ids(
    violations: Sequence[RuleViolation],
    *,
    verdict: VerdictStatus | str | None,
) -> tuple[tuple[str, ...], bool]:
    """Return sorted unique blocking rule IDs and whether an unclassifiable failure exists."""
    rule_ids: set[str] = set()
    has_unidentified = False
    for v in violations:
        if v.severity != "blocking":
            continue
        rid = v.rule_id.strip() if isinstance(v.rule_id, str) else ""
        if rid:
            rule_ids.add(rid)
        else:
            has_unidentified = True
    if verdict == "FAIL" and not rule_ids:
        has_unidentified = True
    return tuple(sorted(rule_ids)), has_unidentified


def _extract_blocking_rule_ids_from_mappings(
    violations: Sequence[Any],
    *,
    verdict: str | None,
) -> tuple[tuple[str, ...], bool]:
    """Extract sorted unique blocking rule IDs from serialized violation mappings."""
    rule_ids: set[str] = set()
    has_unidentified = False
    for item in violations:
        if not isinstance(item, Mapping):
            continue
        if item.get("severity") != "blocking":
            continue
        raw_id = item.get("rule_id")
        rid = raw_id.strip() if isinstance(raw_id, str) else ""
        if rid:
            rule_ids.add(rid)
        else:
            has_unidentified = True
    if verdict == "FAIL" and not rule_ids:
        has_unidentified = True
    return tuple(sorted(rule_ids)), has_unidentified


def resolve_case_rule_diff(diff: Mapping[str, Any]) -> dict[str, list[str]]:
    """Resolve blocking rule diff lists from a serialized ComparisonCaseDiff mapping.

    Uses explicit rule-diff fields when present, and derives them conservatively
    from baseline_violations/candidate_violations for legacy comparison reports.
    """
    has_explicit = any(
        key in diff
        for key in (
            "new_blocking_rule_ids",
            "existing_blocking_rule_ids",
            "fixed_blocking_rule_ids",
        )
    )
    if has_explicit:
        return {
            "new_blocking_rule_ids": [
                str(x).strip()
                for x in (diff.get("new_blocking_rule_ids") or ())
                if isinstance(x, str) and x.strip()
            ],
            "existing_blocking_rule_ids": [
                str(x).strip()
                for x in (diff.get("existing_blocking_rule_ids") or ())
                if isinstance(x, str) and x.strip()
            ],
            "fixed_blocking_rule_ids": [
                str(x).strip()
                for x in (diff.get("fixed_blocking_rule_ids") or ())
                if isinstance(x, str) and x.strip()
            ],
        }

    if diff.get("diff_category") == "incomparable":
        return {
            "new_blocking_rule_ids": [],
            "existing_blocking_rule_ids": [],
            "fixed_blocking_rule_ids": [],
        }

    b_verdict = diff.get("baseline_verdict")
    c_verdict = diff.get("candidate_verdict")
    b_ids, _ = _extract_blocking_rule_ids_from_mappings(
        diff.get("baseline_violations") or (),
        verdict=str(b_verdict) if b_verdict is not None else None,
    )
    c_ids, c_unidentified = _extract_blocking_rule_ids_from_mappings(
        diff.get("candidate_violations") or (),
        verdict=str(c_verdict) if c_verdict is not None else None,
    )
    b_set = set(b_ids)
    c_set = set(c_ids)
    fixed_ids = [] if (c_verdict == "FAIL" and c_unidentified) else sorted(b_set - c_set)
    return {
        "new_blocking_rule_ids": sorted(c_set - b_set),
        "existing_blocking_rule_ids": sorted(b_set & c_set),
        "fixed_blocking_rule_ids": fixed_ids,
    }


def _format_rule_diff_summary(
    new_ids: tuple[str, ...],
    existing_ids: tuple[str, ...],
    fixed_ids: tuple[str, ...],
) -> str:
    parts: list[str] = []
    if new_ids:
        parts.append(f"new: {', '.join(new_ids)}")
    if existing_ids:
        parts.append(f"existing: {', '.join(existing_ids)}")
    if fixed_ids:
        parts.append(f"fixed: {', '.join(fixed_ids)}")
    return ", ".join(parts)


def check_comparability(baseline: RunReport, candidate: RunReport) -> ComparabilityCheck:
    """Verify all mandatory provenance fields match before comparing two runs."""
    mismatches: list[str] = []
    b_meta = baseline.metadata
    c_meta = candidate.metadata

    for field_name in COMPARABILITY_FIELDS:
        b_val = getattr(b_meta, field_name, None)
        c_val = getattr(c_meta, field_name, None)
        if field_name == "validate_engine_version":
            b_missing = not isinstance(b_val, str) or not b_val.strip()
            c_missing = not isinstance(c_val, str) or not c_val.strip()
            if b_missing or c_missing:
                missing_sides: list[str] = []
                if b_missing:
                    missing_sides.append("baseline")
                if c_missing:
                    missing_sides.append("candidate")
                mismatches.append(
                    f"validate_engine_version missing/empty in {', '.join(missing_sides)}: "
                    f"baseline={b_val!r} vs candidate={c_val!r}"
                )
                continue
        if b_val != c_val:
            mismatches.append(
                f"{field_name} mismatch: baseline={b_val!r} vs candidate={c_val!r}"
            )

    for role, report in (("baseline", baseline), ("candidate", candidate)):
        try:
            verify_for_comparison(report)
        except (ValueError, TypeError, AttributeError, LookupError, OverflowError) as exc:
            mismatches.append(f"{role}: {exc}")

    return ComparabilityCheck(
        comparable=(len(mismatches) == 0),
        mismatches=tuple(mismatches),
    )


def _classify_comparable_pair(
    b_case: CaseVerdict,
    c_case: CaseVerdict,
) -> tuple[DiffCategory, str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Classify one comparable (baseline, candidate) CaseVerdict pair with rule-level diff."""
    if b_case.scenario_digest != c_case.scenario_digest:
        return (
            "incomparable",
            (
                f"scenario_digest mismatch: baseline={b_case.scenario_digest[:12]} "
                f"vs candidate={c_case.scenario_digest[:12]}"
            ),
            (),
            (),
            (),
        )
    if b_case.seed != c_case.seed:
        return (
            "incomparable",
            f"case seed mismatch: baseline={b_case.seed} vs candidate={c_case.seed}",
            (),
            (),
            (),
        )
    if b_case.verdict == "INCONCLUSIVE" or c_case.verdict == "INCONCLUSIVE":
        return (
            "incomparable",
            f"inconclusive evidence (baseline={b_case.verdict}, candidate={c_case.verdict})",
            (),
            (),
            (),
        )

    b_ids, b_unidentified = _extract_blocking_rule_ids(b_case.violations, verdict=b_case.verdict)
    c_ids, c_unidentified = _extract_blocking_rule_ids(c_case.violations, verdict=c_case.verdict)
    b_set = set(b_ids)
    c_set = set(c_ids)

    if b_case.verdict == "PASS" and c_case.verdict == "FAIL":
        new_ids = c_ids
        if c_unidentified and not new_ids:
            note = "Baseline passed, candidate failed with unclassifiable blocking failure."
        elif c_unidentified:
            note = (
                f"Baseline passed, candidate failed with new blocking rules and unclassifiable failure "
                f"(new: {', '.join(new_ids)})."
            )
        else:
            note = f"Baseline passed, candidate failed (new: {', '.join(new_ids)})."
        return "regression", note, new_ids, (), ()

    if b_case.verdict == "FAIL" and c_case.verdict == "FAIL":
        new_ids = tuple(sorted(c_set - b_set))
        existing_ids = tuple(sorted(b_set & c_set))
        fixed_ids = () if c_unidentified else tuple(sorted(b_set - c_set))
        detail_str = _format_rule_diff_summary(new_ids, existing_ids, fixed_ids)

        if b_unidentified or c_unidentified:
            sides: list[str] = []
            if b_unidentified:
                sides.append("baseline")
            if c_unidentified:
                sides.append("candidate")
            suffix = f" ({detail_str})" if detail_str else ""
            note = (
                f"Both baseline and candidate failed. An unclassifiable failure in {' and '.join(sides)} "
                f"conservatively classified as regression{suffix}."
            )
            return "regression", note, new_ids, existing_ids, fixed_ids

        if new_ids:
            note = f"Both baseline and candidate failed with new blocking rules ({detail_str})."
            return "regression", note, new_ids, existing_ids, fixed_ids

        if fixed_ids:
            note = (
                f"Both baseline and candidate failed. Some blocking rules fixed "
                f"but existing blockers remain ({detail_str})."
            )
            return "existing_issue", note, new_ids, existing_ids, fixed_ids

        note = f"Both baseline and candidate failed with identical blocking rules ({detail_str})."
        return "existing_issue", note, new_ids, existing_ids, fixed_ids

    if b_case.verdict == "FAIL" and c_case.verdict == "PASS":
        fixed_ids = b_ids
        if fixed_ids:
            note = f"Baseline failed, candidate passed (fixed: {', '.join(fixed_ids)})."
        else:
            note = "Baseline failed, candidate passed."
        return "fixed", note, (), (), fixed_ids

    if b_case.verdict == "PASS" and c_case.verdict == "PASS":
        return "unchanged_pass", "Both baseline and candidate passed.", (), (), ()

    return (
        "incomparable",
        f"unrecognized verdict pair (baseline={b_case.verdict!r}, candidate={c_case.verdict!r})",
        (),
        (),
        (),
    )


def _ordered_case_ids(baseline: RunReport, candidate: RunReport) -> tuple[str, ...]:
    ordered: list[str] = []
    seen: set[str] = set()
    sources: Sequence[Sequence[str]] = (
        baseline.expected_case_ids,
        candidate.expected_case_ids,
        [c.case_id for c in baseline.cases],
        [c.case_id for c in candidate.cases],
    )
    for src in sources:
        for cid in src:
            if cid not in seen:
                seen.add(cid)
                ordered.append(cid)
    return tuple(ordered)


def compare_runs(
    baseline: RunReport,
    candidate: RunReport,
    *,
    replay_command: str = "",
) -> ComparisonReport:
    """Compare a baseline RunReport against a candidate RunReport with strict comparability."""
    comparability = check_comparability(baseline, candidate)
    base_by_id = {c.case_id: c for c in baseline.cases}
    cand_by_id = {c.case_id: c for c in candidate.cases}
    all_case_ids = _ordered_case_ids(baseline, candidate)

    analyzer = BehaviorAnalyzer()
    counts: dict[str, int] = {cat: 0 for cat in DIFF_CATEGORIES}
    case_diffs: list[ComparisonCaseDiff] = []

    if not comparability.comparable:
        mismatch_note = "Incomparable runs: " + "; ".join(comparability.mismatches)
        for cid in all_case_ids:
            b_case = base_by_id.get(cid)
            c_case = cand_by_id.get(cid)
            ref = c_case or b_case
            title = ref.title if ref is not None else cid
            category = ref.category if ref is not None else "general"
            transport = c_case.transport if c_case is not None else (
                b_case.transport if b_case is not None else candidate.metadata.transport
            )
            diff = ComparisonCaseDiff(
                case_id=cid,
                title=title,
                category=category,
                transport=transport,
                baseline_verdict=b_case.verdict if b_case is not None else None,
                candidate_verdict=c_case.verdict if c_case is not None else None,
                diff_category="incomparable",
                first_divergence=None,
                baseline_violations=b_case.violations if b_case is not None else (),
                candidate_violations=c_case.violations if c_case is not None else (),
                notes=mismatch_note,
            )
            case_diffs.append(diff)
            counts["incomparable"] += 1

        return ComparisonReport(
            baseline=baseline,
            candidate=candidate,
            comparability=comparability,
            verdict="INCONCLUSIVE",
            exit_code=EXIT_INCONCLUSIVE,
            case_diffs=tuple(case_diffs),
            counts=counts,
            replay_command=replay_command,
        )

    for cid in all_case_ids:
        b_case = base_by_id.get(cid)
        c_case = cand_by_id.get(cid)

        if b_case is None or c_case is None:
            ref = c_case or b_case
            missing_side = "baseline" if b_case is None else "candidate"
            diff = ComparisonCaseDiff(
                case_id=cid,
                title=ref.title if ref is not None else cid,
                category=ref.category if ref is not None else "general",
                transport=ref.transport if ref is not None else candidate.metadata.transport,
                baseline_verdict=b_case.verdict if b_case is not None else None,
                candidate_verdict=c_case.verdict if c_case is not None else None,
                diff_category="incomparable",
                first_divergence=None,
                baseline_violations=b_case.violations if b_case is not None else (),
                candidate_violations=c_case.violations if c_case is not None else (),
                notes=f"Case {cid!r} missing in {missing_side} run.",
            )
            case_diffs.append(diff)
            counts["incomparable"] += 1
            continue

        diff_cat, note, new_ids, existing_ids, fixed_ids = _classify_comparable_pair(b_case, c_case)
        first_div = (
            analyzer.find_first_divergence(
                case_id=cid,
                baseline_events=b_case.events,
                candidate_events=c_case.events,
            )
            if diff_cat != "incomparable"
            else None
        )
        diff = ComparisonCaseDiff(
            case_id=cid,
            title=c_case.title,
            category=c_case.category,
            transport=c_case.transport,
            baseline_verdict=b_case.verdict,
            candidate_verdict=c_case.verdict,
            diff_category=diff_cat,
            first_divergence=first_div,
            baseline_violations=b_case.violations,
            candidate_violations=c_case.violations,
            notes=note,
            new_blocking_rule_ids=new_ids,
            existing_blocking_rule_ids=existing_ids,
            fixed_blocking_rule_ids=fixed_ids,
        )
        case_diffs.append(diff)
        counts[diff_cat] = counts.get(diff_cat, 0) + 1

    # Aggregate comparison verdict and exit code:
    # - Any regression, existing_issue, or candidate blocking FAIL -> FAIL (exit 1)
    # - Otherwise any incomparable/inconclusive/missing expected cases or 0 cases -> INCONCLUSIVE (exit 2)
    # - Otherwise -> PASS (exit 0)
    if (
        counts["regression"] > 0
        or counts["existing_issue"] > 0
        or candidate.exit_code == EXIT_VIOLATION
    ):
        overall_verdict: VerdictStatus = "FAIL"
        overall_exit = EXIT_VIOLATION
    elif (
        counts["incomparable"] > 0
        or len(case_diffs) == 0
        or candidate.exit_code == EXIT_INCONCLUSIVE
        or baseline.exit_code == EXIT_INCONCLUSIVE
    ):
        overall_verdict = "INCONCLUSIVE"
        overall_exit = EXIT_INCONCLUSIVE
    else:
        overall_verdict = "PASS"
        overall_exit = EXIT_PASS

    return ComparisonReport(
        baseline=baseline,
        candidate=candidate,
        comparability=comparability,
        verdict=overall_verdict,
        exit_code=overall_exit,
        case_diffs=tuple(case_diffs),
        counts=counts,
        replay_command=replay_command,
    )


__all__ = [
    "COMPARABILITY_FIELDS",
    "check_comparability",
    "compare_runs",
    "resolve_case_rule_diff",
]
