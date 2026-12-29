"""Verify frozen Validate records using only local data and the installed rules."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from labdojo.cli.fingerprint import cli_evaluation_version

from .adapters.mapping import load_builtin_adapter_config
from .contract import (
    VALIDATE_ENGINE_VERSION, CaseVerdict, CustomerAdapterConfig, RunReport,
    ScenarioSpec, SuiteSpec, WorkcellSpec, canonical_sha256,
)
from .evidence import EvidenceError, parse_record, require_match, verify_evidence
from .journals import native_evidence, read_journal, read_object
from .rules import AcceptanceRuleEngine
from .scenario import _validate_scenario_spec, apply_workcell_overrides, default_suite_spec
from .session import PARAMETER_RUNTIME, build_parameter_snapshot


@dataclass(frozen=True)
class VerifiedRecord:
    report: RunReport
    suite: SuiteSpec
    adapter: CustomerAdapterConfig
    seed_override: int | None
    adapter_class: str


def _read_local(root: Path, *parts: str) -> bytes:
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise EvidenceError(f"symbolic link in validation record: {part}")
    if not path.is_file():
        raise EvidenceError(f"missing validation evidence: {path.name}")
    return path.read_bytes()


def _check_manifest(report: RunReport, manifest: dict[str, Any]) -> None:
    meta = report.metadata
    fields = ("schema_version", "run_id", "suite_id", "suite_digest", "adapter_name",
              "adapter_digest", "scheduler_name", "scheduler_version", "transport",
              "sim_evaluation_version", "source_commit", "parameter_snapshot_digest",
              "seed", "created_utc")
    for key in fields:
        if manifest.get(key) != getattr(meta, key):
            raise EvidenceError(f"manifest {key} mismatch")
    if manifest.get("selected_case_ids") != [c.case_id for c in report.cases]:
        raise EvidenceError("manifest selected_case_ids mismatch")
    if manifest.get("expected_case_ids") != list(report.expected_case_ids):
        raise EvidenceError("manifest expected_case_ids mismatch")
    if meta.validate_engine_version == "0.1.0":
        if "validate_engine_version" in manifest or "report_digest" in manifest:
            raise EvidenceError("inconsistent legacy manifest")
        return
    if manifest.get("validate_engine_version") != meta.validate_engine_version:
        raise EvidenceError("manifest validate_engine_version mismatch")
    if not manifest.get("report_digest"):
        raise EvidenceError("missing manifest report_digest")
    require_match(manifest["report_digest"], canonical_sha256(report.to_dict()), "report_digest")


def _load_inputs(report: RunReport, inputs: dict[str, Any]) -> VerifiedRecord:
    """Decode frozen tables. Never resolve a path, adapter plugin or scheduler from a record."""
    meta = report.metadata
    if meta.validate_engine_version not in ("0.1.0", VALIDATE_ENGINE_VERSION):
        raise EvidenceError("unsupported validate_engine_version")
    if meta.sim_evaluation_version != str(cli_evaluation_version()):
        raise EvidenceError("sim_evaluation_version mismatch")
    if not {"suite_spec", "adapter_config", "seed_override"} <= inputs.keys():
        raise EvidenceError("missing frozen suite, adapter or seed declaration")
    raw = inputs["suite_spec"]
    suite = SuiteSpec(
        suite_id=raw["suite_id"], title=raw["title"],
        workcell=WorkcellSpec.from_dict(raw["workcell"]),
        scenarios=tuple(ScenarioSpec.from_dict(item) for item in raw["scenarios"]),
        adapter_config_name=raw["adapter_config_name"], metadata=dict(raw["metadata"]),
    )
    if (meta.suite_id != suite.suite_id or suite.digest() != meta.suite_digest
            or canonical_sha256(raw) != meta.suite_digest):
        raise EvidenceError("suite_digest mismatch")
    for sc in suite.scenarios:
        _validate_scenario_spec(sc)
    if len({s.case_id for s in suite.scenarios}) != len(suite.scenarios):
        raise EvidenceError("duplicate scenario in suite")
    adapter = CustomerAdapterConfig.from_dict(inputs["adapter_config"])
    if (meta.adapter_name != adapter.adapter_name or adapter.digest() != meta.adapter_digest
            or canonical_sha256(inputs["adapter_config"]) != meta.adapter_digest):
        raise EvidenceError("adapter_digest mismatch")
    override = inputs["seed_override"]
    if override is not None and type(override) is not int:
        raise EvidenceError("invalid seed_override")
    default = suite.metadata.get("seed")
    if type(default) is not int:
        default = suite.scenarios[0].seed
    if meta.seed != (override if override is not None else default):
        raise EvidenceError("run seed mismatch")
    return VerifiedRecord(report, suite, adapter, override, str(inputs.get("adapter_class", "")))


def _moves(case: CaseVerdict, root: Path | None, version: str, sim_version: str) -> list[dict]:
    if root is not None:
        parts = ("cases", case.case_id)
        event_data = read_journal(_read_local(root, *parts, "events.jsonl"))
        require_match(event_data, [e.to_dict() for e in case.events], f"{case.case_id}: events.jsonl")
        journal = native_evidence(
            _read_local(root, *parts, "native_action_log.jsonl"),
            session_id=case.metadata["session_id"], seed=case.seed, sim_version=sim_version,
        )
        if version != "0.1.0":
            for key, value in journal.items():
                require_match(case.metadata.get(key), value, f"{case.case_id}: {key}")
    else:
        journal = case.metadata
        if (not journal.get("native_log_sha256") or not isinstance(journal.get("native_moves"), list)
                or not isinstance(journal.get("native_actions"), list)):
            raise EvidenceError(f"{case.case_id}: missing native operation evidence")
    # Even with the direct clock, door, tray and confirmation operations go
    # through Core. Check the same sequence for files and in-memory reports.
    paired_actions = {"open_tray", "close_tray", "open_door", "close_door",
                      "set_door_fractions", "confirm_carrier_slot"}
    native_actions = [op for op in journal["native_actions"] if op in paired_actions]
    effective = [event.operation for event in case.events if event.operation in paired_actions
                 and event.effective and event.event_type in
                 {"operation_completed", "operation_receipt_lost", "action_effective"}]
    require_match(native_actions, effective, f"{case.case_id}: native action sequence")
    return journal["native_moves"]


def _final_snapshot(case: CaseVerdict, inputs: dict, native_moves: list[dict]) -> dict:
    """Fold effective actions once. A late or duplicate delivery cannot move a plate twice."""
    slots = {key: item["slot"] for key, item in inputs["public"]["carriers"].items()}
    uncertain: set[str] = set()
    moves = iter(native_moves)
    next_move = next(moves, None)
    for event in case.events:
        carrier = event.carrier_id
        if not event.effective or not carrier:
            continue
        if event.event_type == "carrier_uncertain":
            slots[carrier] = None
            uncertain.add(carrier)
            continue
        if (event.event_type not in {"operation_completed", "operation_receipt_lost", "action_effective"}
                or event.operation not in {"move_carrier", "confirm_carrier_slot"}):
            continue
        destination = event.payload.get("to_slot")
        if (event.operation == "move_carrier" and next_move is not None
                and (next_move["carrier"], next_move["time_s"]) == (carrier, event.sim_time_s)):
            require_match(slots[carrier], next_move["from"], f"{case.case_id}: native move origin")
            if destination is not None:
                require_match(destination, next_move["to"], f"{case.case_id}: native move destination")
            destination = next_move["to"]
            next_move = next(moves, None)
        if not isinstance(destination, str) or not destination or carrier not in slots:
            raise EvidenceError(f"{case.case_id}: incomplete move at event {event.event_seq}")
        slots[carrier] = destination
        uncertain.discard(carrier)
    if next_move is not None:
        raise EvidenceError(f"{case.case_id}: unpaired native move")
    require_match(slots, case.final_carrier_slots, f"{case.case_id}: final_carrier_slots")
    return {"carrier_slots": slots, "uncertain_carriers": sorted(uncertain),
            "sim_time_s": case.events[-1].sim_time_s, "internal_error": "scheduler_exception" in case.metadata}


def _rejudge(record: VerifiedRecord, root: Path | None) -> None:
    meta = record.report.metadata
    runtime = meta.parameter_snapshot.get("runtime")
    if runtime != PARAMETER_RUNTIME:
        raise EvidenceError("parameter_snapshot_digest has incompatible runtime")
    workcell = record.suite.workcell
    layout, inputs, *_ = apply_workcell_overrides(workcell, seed=meta.seed)
    if build_parameter_snapshot(workcell, layout, inputs, runtime=runtime)["digest"] != meta.parameter_snapshot_digest:
        raise EvidenceError("parameter_snapshot_digest mismatch with frozen inputs")
    by_id = {spec.case_id: spec for spec in record.suite.scenarios}
    engine = AcceptanceRuleEngine()
    for case in record.report.cases:
        cid = case.case_id
        if cid not in by_id:
            raise EvidenceError(f"undeclared scenario {cid}")
        spec = by_id[cid]
        if record.seed_override is not None:
            spec = replace(spec, seed=record.seed_override)
        if spec.seed != case.seed or spec.digest() != case.scenario_digest:
            raise EvidenceError(f"{cid}: scenario_digest or seed mismatch")
        declared = sorted((rule.fault_id, rule.fault_type, rule.required) for rule in spec.faults)
        observed = sorted((f.fault_id, f.fault_type, f.required) for f in case.fault_evidence)
        require_match(declared, observed, f"{cid}: fault declarations")
        layout, inputs, *_ = apply_workcell_overrides(workcell, initial_slots=spec.initial_slots, seed=case.seed)
        digest = build_parameter_snapshot(workcell, layout, inputs, runtime=runtime)["digest"]
        if digest != case.metadata.get("parameter_snapshot_digest"):
            raise EvidenceError(f"{cid}: parameter_snapshot_digest mismatch")
        moves = _moves(case, root, meta.validate_engine_version, meta.sim_evaluation_version)
        snapshot = _final_snapshot(case, inputs, moves)
        judged = engine.evaluate_case(
            scenario=spec, transport=case.transport, events=case.events,
            fault_evidence=case.fault_evidence, final_snapshot=snapshot,
            wall_time_ms=case.wall_time_ms, executed=True, extra_metadata=case.metadata,
        )
        require_match(judged.to_dict(), case.to_dict(), f"{cid}: adjudication")


def _builtin_inputs(report: RunReport) -> dict[str, Any]:
    # Without an archive use only the explicitly supported, installed declarations.
    # In particular, never interpret a name stored in a report as a module or path.
    suite = default_suite_spec()
    adapter = load_builtin_adapter_config("synthetic_enterprise")
    if suite.digest() != report.metadata.suite_digest or adapter.digest() != report.metadata.adapter_digest:
        raise EvidenceError("custom or historical inputs require the complete directory archive")
    seeds = {spec.case_id: spec.seed for spec in suite.scenarios}
    use_defaults = all(case.seed == seeds.get(case.case_id) for case in report.cases)
    return {"suite_spec": suite.to_dict(), "adapter_config": adapter.to_dict(),
            "seed_override": None if use_defaults and report.metadata.seed == suite.metadata.get(
                "seed", suite.scenarios[0].seed) else report.metadata.seed,
            "adapter_class": "SyntheticEnterpriseAdapter"}


def verify_for_comparison(report: RunReport) -> None:
    """Check in-memory summaries against events and any retained host inputs."""
    verify_evidence(report)
    if report.metadata.validate_engine_version == "0.1.0":
        # Legacy JSON omits the native evidence needed to rejudge a case.
        # Only an unchanged result of the directory verifier can be compared.
        if report.verification_inputs.get("verified_legacy_digest") != canonical_sha256(report.to_dict()):
            raise EvidenceError("legacy comparison requires a verified directory archive")
        return
    if not report.verification_inputs and any(c.event_log_path or c.native_action_log_path for c in report.cases):
        raise EvidenceError("load the directory archive with read_verified_record before comparing")
    _rejudge(_load_inputs(report, report.verification_inputs or _builtin_inputs(report)), None)


def read_verified_record(path: Path | str) -> VerifiedRecord:
    """Verify a directory archive or a standalone report using installed defaults."""
    try:
        target = Path(path)
        directory = target.is_dir()
        if directory:
            target = target / "run_report.json"
        root = target.parent.resolve()
        report = parse_record(read_object(_read_local(root, target.name)))
        if (directory or any(c.event_log_path or c.native_action_log_path for c in report.cases)
                or (target.name == "run_report.json" and (root / "record_manifest.json").exists())):
            manifest = read_object(_read_local(root, "record_manifest.json"))
            _check_manifest(report, manifest)
            report = replace(report, verification_inputs={
                key: manifest[key] for key in ("suite_spec", "adapter_config", "seed_override")
            })
            record = _load_inputs(report, manifest)
            _rejudge(record, root)
            if report.metadata.validate_engine_version == "0.1.0":
                inputs = {**report.verification_inputs, "verified_legacy_digest": canonical_sha256(report.to_dict())}
                record = replace(record, report=replace(report, verification_inputs=inputs))
        else:
            if report.metadata.validate_engine_version == "0.1.0":
                raise EvidenceError("legacy replay requires a complete directory archive")
            record = _load_inputs(report, _builtin_inputs(report))
            _rejudge(record, None)
        return record
    except EvidenceError:
        raise
    except (OSError, ValueError, TypeError, AttributeError, LookupError, OverflowError, RecursionError) as exc:
        raise EvidenceError(f"invalid or incomplete validation record: {exc}") from exc
