"""Evidence checks shared by offline replay and A/B comparisons.

This verifies internal consistency, not the identity of whoever supplied a record.
Never resolve a module, a file path or a callback supplied in the report.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import isfinite
from typing import Any

from .contract import (
    ALL_FAULT_TYPES, EXIT_INCONCLUSIVE, EXIT_PASS, EXIT_VIOLATION, VALIDATE_SCHEMA_VERSION,
    CaseVerdict, VerdictStatus,
    RunReport, canonical_json, canonical_sha256,
)
from .events import compute_events_digest


def compute_fault_coverage(cases: Sequence[CaseVerdict]) -> dict[str, dict[str, int]]:
    """Aggregate fault trigger evidence across all 8 canonical ALL_FAULT_TYPES."""
    coverage: dict[str, dict[str, int]] = {
        ft: {"required": 0, "satisfied": 0, "triggered_count": 0}
        for ft in ALL_FAULT_TYPES
    }
    for case in cases:
        for fe in case.fault_evidence:
            bucket = coverage.setdefault(
                fe.fault_type,
                {"required": 0, "satisfied": 0, "triggered_count": 0},
            )
            bucket["triggered_count"] += int(fe.triggered_count)
            if fe.required:
                bucket["required"] += 1
                if fe.satisfied:
                    bucket["satisfied"] += 1
    return coverage


def compute_run_verdict(
    cases: Sequence[CaseVerdict],
    expected_case_ids: Sequence[str],
) -> tuple[VerdictStatus, int]:
    """Apply the frozen Validate run exit-code contract.

    - Any case FAIL -> ("FAIL", 1)
    - Otherwise, if 0 cases executed, any case INCONCLUSIVE, or any required
      expected_case_id missing -> ("INCONCLUSIVE", 2)
    - Otherwise (all expected cases executed and PASS with complete evidence) -> ("PASS", 0)
    """
    if any(c.verdict == "FAIL" for c in cases):
        return "FAIL", EXIT_VIOLATION
    if len(cases) == 0:
        return "INCONCLUSIVE", EXIT_INCONCLUSIVE
    if any(c.verdict == "INCONCLUSIVE" for c in cases):
        return "INCONCLUSIVE", EXIT_INCONCLUSIVE
    executed_ids = {c.case_id for c in cases}
    for req_id in expected_case_ids:
        if req_id not in executed_ids:
            return "INCONCLUSIVE", EXIT_INCONCLUSIVE
    return "PASS", EXIT_PASS


class EvidenceError(ValueError):
    """Missing inputs are unverifiable. Contradictory evidence is a mismatch."""

    def __init__(self, message: str, code: int = EXIT_INCONCLUSIVE) -> None:
        super().__init__(message)
        self.code = code


def require_match(actual: Any, expected: Any, field: str) -> None:
    if canonical_json(actual) != canonical_json(expected):
        raise EvidenceError(f"{field} mismatch", EXIT_VIOLATION)


def _check_case(report: RunReport, case: CaseVerdict) -> None:
    cid = case.case_id
    if not cid or cid in (".", "..") or "/" in cid or "\\" in cid or "\x00" in cid:
        raise EvidenceError("invalid case_id")
    if not case.events:
        raise EvidenceError(f"{cid}: missing recorded events")
    if type(case.event_count) is not int or case.event_count != len(case.events):
        raise EvidenceError(f"{cid}: event_count does not match recorded events")
    if not case.event_digest or not case.scenario_digest:
        raise EvidenceError(f"{cid}: missing event_digest or scenario_digest")
    if case.transport != report.metadata.transport:
        raise EvidenceError(f"{cid}: transport mismatch")
    sid = case.metadata.get("session_id")
    if not sid or case.metadata.get("executed") is not True:
        raise EvidenceError(f"{cid}: missing session or execution evidence")
    previous = 0.0
    triggered: dict[str, list[tuple[int, float, str | None]]] = {}
    for number, event in enumerate(case.events, 1):
        if type(event.event_seq) is not int or event.event_seq != number:
            raise EvidenceError(f"{cid}: expected contiguous event_seq {number}")
        if (event.run_id, event.case_id, event.session_id, event.transport) != (
            report.metadata.run_id, cid, sid, case.transport
        ):
            raise EvidenceError(f"{cid}: event {number} belongs to a different run, case, session or transport")
        if event.schema_version != 1 or not event.event_type:
            raise EvidenceError(f"{cid}: invalid event {number}")
        if not isfinite(event.sim_time_s) or event.sim_time_s < previous:
            raise EvidenceError(f"{cid}: invalid sim_time_s at event {number}")
        previous = event.sim_time_s
        if event.event_type == "fault_injected":
            if not event.fault_id or not event.fault_type:
                raise EvidenceError(f"{cid}: missing fault identity at event {number}")
            triggered.setdefault(event.fault_id, []).append((number, event.sim_time_s, event.fault_type))
    if not isfinite(case.sim_time_s) or case.sim_time_s < previous:
        raise EvidenceError(f"{cid}: invalid final sim_time_s")
    require_match(case.event_digest, compute_events_digest(case.events), f"{cid}: event_digest")
    fault_ids = set()
    for fault in case.fault_evidence:
        if fault.fault_id in fault_ids:
            raise EvidenceError(f"{cid}: duplicate fault evidence")
        fault_ids.add(fault.fault_id)
        occurrences = triggered.pop(fault.fault_id, [])
        if (len(occurrences) != fault.triggered_count
                or tuple(n for n, _, _ in occurrences) != fault.trigger_event_seqs
                or tuple(t for _, t, _ in occurrences) != fault.trigger_sim_times_s
                or any(kind != fault.fault_type for _, _, kind in occurrences)):
            raise EvidenceError(f"{cid}: fault_evidence mismatch for {fault.fault_id}", EXIT_VIOLATION)
        if case.verdict == "PASS" and not fault.satisfied:
            raise EvidenceError(f"{cid}: missing required fault {fault.fault_id}")
    if triggered:
        raise EvidenceError(f"{cid}: fault injection without trigger evidence")
    severities = {v.severity for v in case.violations}
    if not severities <= {"blocking", "inconclusive", "warning"}:
        raise EvidenceError(f"{cid}: unknown violation severity")
    outcome = ("FAIL", 1) if "blocking" in severities else (
        ("INCONCLUSIVE", 2) if "inconclusive" in severities else ("PASS", 0)
    )
    require_match((case.verdict, case.exit_code), outcome, f"{cid}: verdict / exit_code")


def verify_evidence(report: RunReport) -> None:
    """Check supplied evidence even when callers pass an in-memory RunReport."""
    meta = report.metadata
    if (not isinstance(meta.validate_engine_version, str) or not meta.validate_engine_version.strip()
            or meta.schema_version != VALIDATE_SCHEMA_VERSION):
        raise EvidenceError("missing validate_engine_version or incompatible schema_version")
    if not meta.run_id or meta.transport not in ("python", "http"):
        raise EvidenceError("invalid run identity")
    for key in ("suite_id", "suite_digest", "adapter_digest", "sim_evaluation_version", "scheduler_name", "scheduler_version"):
        if not isinstance(getattr(meta, key), str) or not getattr(meta, key).strip():
            raise EvidenceError(f"missing {key}")
    if not report.cases:
        raise EvidenceError("no executed cases")
    if len(set(report.expected_case_ids)) != len(report.expected_case_ids):
        raise EvidenceError("duplicate expected_case_ids")
    if len({case.case_id for case in report.cases}) != len(report.cases):
        raise EvidenceError("duplicate case_id")
    for case in report.cases:
        _check_case(report, case)
    params = meta.parameter_snapshot
    if (not meta.parameter_snapshot_digest or params.get("digest") != meta.parameter_snapshot_digest
            or canonical_sha256({k: v for k, v in params.items() if k != "digest"}) != meta.parameter_snapshot_digest):
        raise EvidenceError("parameter_snapshot_digest mismatch")
    require_match(report.fault_coverage, compute_fault_coverage(report.cases), "fault_coverage")
    require_match(
        (report.total_cases, report.passed_cases, report.failed_cases, report.inconclusive_cases),
        (len(report.cases), *(sum(c.verdict == verdict for c in report.cases)
                              for verdict in ("PASS", "FAIL", "INCONCLUSIVE"))),
        "run summary",
    )
    require_match(
        (report.verdict, report.exit_code),
        compute_run_verdict(report.cases, report.expected_case_ids),
        "run verdict / exit_code",
    )


def parse_record(raw: Mapping[str, Any]) -> RunReport:
    """Parse the original JSON before any display defaults or coercions."""
    if raw.get("report_kind") != "run" or raw.get("schema_version") != VALIDATE_SCHEMA_VERSION:
        raise EvidenceError("expected a Validate run report with a known schema_version")
    metadata = raw.get("metadata")
    if not isinstance(metadata, dict) or not isinstance(metadata.get("validate_engine_version"), str):
        raise EvidenceError("missing metadata.validate_engine_version")
    if not isinstance(raw.get("cases"), list):
        raise EvidenceError("missing cases")
    for case in raw["cases"]:
        if not isinstance(case, dict) or type(case.get("event_count")) is not int:
            raise EvidenceError("missing or invalid event_count")
        if not isinstance(case.get("events"), list) or not case["events"]:
            raise EvidenceError(f"{case.get('case_id')}: missing recorded events")
    report = RunReport.from_dict(dict(raw))
    verify_evidence(report)
    # Deserializers for old display reports supply defaults and coerce numbers.
    # Their output must not silently repair a record used for verification.
    if canonical_json(raw) != canonical_json(report.to_dict()):
        raise EvidenceError("incomplete or noncanonical run record")
    return report
