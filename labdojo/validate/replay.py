"""Offline verification and separately authorized re-execution of Validate records."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .archive import read_verified_record
from .contract import (
    EXIT_INCONCLUSIVE, EXIT_PASS, EXIT_VIOLATION, VALIDATE_ENGINE_VERSION,
    ReplayVerificationResult, RunReport,
)
from .evidence import EvidenceError
from .scheduler_interface import SchedulerUnderTestProtocol


def _verify_output(record_path: Path | str, out_dir: Path | str | None, mode: str) -> Path | None:
    if out_dir is None:
        return None
    target = Path(out_dir).resolve()
    src = Path(record_path).resolve()
    root = src if src.is_dir() else src.parent
    if target == root or (root / "cases") in (target, *target.parents):
        raise EvidenceError("output must be separate from the source archive")
    if target.exists() and (not target.is_dir() or (mode == "rerun" and any(target.iterdir()))):
        raise EvidenceError("rerun requires a new or empty output directory")
    result_path = target / f"{mode}_result.json"
    if result_path.is_symlink() or (result_path.exists() and result_path.samefile(src)):
        raise EvidenceError("output must not overwrite input evidence")
    return target


def _result(
    value: ReplayVerificationResult, target: Path | None, mode: str,
) -> ReplayVerificationResult:
    if target is not None:
        target.mkdir(parents=True, exist_ok=True)
        (target / f"{mode}_result.json").write_text(
            json.dumps(value.to_dict(), indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return value


def _failure(error: EvidenceError, report: RunReport | None = None) -> ReplayVerificationResult:
    return ReplayVerificationResult(
        ok=False, exit_code=error.code, original_run_id=report.metadata.run_id if report else "",
        replayed_run_id="", matched_cases=0, total_cases=len(report.cases) if report else 0,
        mismatches=(str(error),),
    )


def replay_run_record(
    record_path: Path | str, *, out_dir: Path | str | None = None,
) -> ReplayVerificationResult:
    """Verify evidence and recompute rule outcomes. Never load or run customer code."""
    target = None
    try:
        target = _verify_output(record_path, out_dir, "replay")
        original = read_verified_record(record_path).report
    except EvidenceError as exc:
        return _result(_failure(exc), target, "replay")
    count = len(original.cases)
    return _result(ReplayVerificationResult(
        ok=True, exit_code=EXIT_PASS, original_run_id=original.metadata.run_id,
        replayed_run_id="", matched_cases=count, total_cases=count,
    ), target, "replay")


def _compare_reexecution(original: RunReport, repeated: RunReport) -> ReplayVerificationResult:
    mismatches: list[str] = []
    for field in ("verdict", "exit_code", "expected_case_ids", "fault_coverage"):
        if getattr(original, field) != getattr(repeated, field):
            mismatches.append(f"run {field} mismatch")
    for field in ("suite_digest", "adapter_digest", "parameter_snapshot_digest", "seed",
                  "validate_engine_version", "sim_evaluation_version", "transport",
                  "scheduler_name", "scheduler_version"):
        if getattr(original.metadata, field) != getattr(repeated.metadata, field):
            mismatches.append(f"run {field} mismatch")
    matched = 0
    if [c.case_id for c in original.cases] != [c.case_id for c in repeated.cases]:
        mismatches.append("executed case IDs mismatch")
    for old, new in zip(original.cases, repeated.cases):
        fields = ("case_id", "scenario_digest", "seed", "verdict", "exit_code", "sim_time_s",
                  "final_carrier_slots", "fault_evidence", "event_count", "event_digest", "violations")
        changed = [f for f in fields if getattr(old, f) != getattr(new, f)]
        if changed:
            mismatches.append(f"{old.case_id}: mismatch in {', '.join(changed)}")
        else:
            matched += 1
    return ReplayVerificationResult(
        ok=not mismatches, exit_code=EXIT_VIOLATION if mismatches else EXIT_PASS,
        original_run_id=original.metadata.run_id, replayed_run_id=repeated.metadata.run_id,
        matched_cases=matched, total_cases=len(original.cases), mismatches=tuple(mismatches),
    )


def rerun_run_record(
    record_path: Path | str, *, scheduler: str | type[Any] | SchedulerUnderTestProtocol,
    out_dir: Path | str | None = None,
) -> ReplayVerificationResult:
    """Run an explicitly supplied trusted scheduler on the verified frozen configuration."""
    target = None
    original = None
    try:
        target = _verify_output(record_path, out_dir, "rerun")
        record = read_verified_record(record_path)
        original = record.report
        meta = original.metadata
        if meta.validate_engine_version != VALIDATE_ENGINE_VERSION:
            raise EvidenceError("rerun requires the original validate_engine_version")
        from .adapters.base import BaseCustomerAdapter
        from .adapters.synthetic_enterprise import SyntheticEnterpriseAdapter
        from .runner import ValidationRunner, resolve_scheduler

        builtin = {"SyntheticEnterpriseAdapter": SyntheticEnterpriseAdapter,
                   "BaseCustomerAdapter": BaseCustomerAdapter}
        if record.adapter_class not in builtin:
            raise EvidenceError("rerun requires a supported, locally installed adapter")
        adapter = builtin[record.adapter_class](record.adapter)

        # Only the caller's explicit argument can select executable code.
        instance, _ = resolve_scheduler(scheduler)
        if (str(instance.name), str(instance.version)) != (meta.scheduler_name, meta.scheduler_version):
            raise EvidenceError("scheduler name or version mismatch")
        repeated = ValidationRunner().run(
            instance, suite=record.suite, cases=[c.case_id for c in original.cases],
            expected_case_ids=original.expected_case_ids, transport=meta.transport,
            adapter=adapter, seed=record.seed_override, out_dir=target,
        )
        value = _compare_reexecution(original, repeated)
    except EvidenceError as exc:
        value = _failure(exc, original)
    except (ImportError, LookupError, AttributeError, TypeError, ValueError, OSError) as exc:
        value = _failure(EvidenceError(f"rerun unavailable: {exc}", EXIT_INCONCLUSIVE), original)
    return _result(value, target, "rerun")


__all__ = ["replay_run_record", "rerun_run_record"]
