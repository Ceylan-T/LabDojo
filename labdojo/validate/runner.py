"""Validation execution runner for LabDojo Validate.

Orchestrates deterministic scenario suite runs across both Python in-process
and local HTTP transports, capturing per-case state directories, structured
event logs, native LabDojo action logs, real parameter snapshots, fault
coverage across all 8 canonical fault types, and machine-readable manifests.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from importlib import import_module
import json
from math import isfinite
from pathlib import Path
import shlex
import tempfile
import time
from typing import Any, ParamSpec, TypeVar
import uuid

from labdojo.cli.fingerprint import cli_evaluation_version
from labdojo.cli.session_build import source_revision

from .adapters.base import BaseCustomerAdapter
from .adapters.http_client import HTTPValidateClient
from .adapters.http_service import ValidateHTTPServer
from .adapters.python_driver import PythonValidateDriver, ValidateRuntimeEngine
from .adapters.server_config import ServerConfig, resolve_adapter_for_config
from .contract import (
    EXIT_INCONCLUSIVE,
    VALIDATE_SCHEMA_VERSION,
    CaseVerdict,
    CustomerAdapterConfig,
    FaultTriggerEvidence,
    IdempotencyMode,
    OperationResponse,
    RunMetadata,
    RunReport,
    RuleViolation,
    ScenarioSpec,
    SuiteSpec,
    TransportKind,
    ValidationEvent,
    canonical_json,
    canonical_sha256,
)
from .examples.scheduler_b import SCHEDULER_REGISTRY, get_scheduler
from .events import compute_events_digest
from .evidence import compute_fault_coverage, compute_run_verdict
from .journals import native_evidence
from .scheduler_interface import SchedulerTask, SchedulerUnderTestProtocol, TransferGoal
from .report_schema import write_report_json
from .rules import AcceptanceRuleEngine
from .scenario import (
    DEFAULT_SUITE_V1_PATH,
    _validate_scenario_spec,
    default_suite_spec,
    load_suite_spec,
)
from .session import ValidateSession

DEFAULT_SUITE_ALIASES: frozenset[str] = frozenset(
    {"validate_suite_v1", "suite_v1", "default"}
)
DEFAULT_FALLBACK_SEED = 20261226
_ClientParams = ParamSpec("_ClientParams")
_ClientResult = TypeVar("_ClientResult")


def resolve_scheduler(
    scheduler_ref: str | type[Any] | SchedulerUnderTestProtocol,
) -> tuple[SchedulerUnderTestProtocol, str]:
    """Resolve a scheduler by registry name, 'module:Class' path, class, or instance.

    Returns ``(scheduler_instance, canonical_scheduler_spec)``.
    """
    if isinstance(scheduler_ref, str):
        cleaned = scheduler_ref.strip()
        if not cleaned:
            raise ValueError("Scheduler reference must be a non-empty string")
        lowered = cleaned.lower()
        if lowered in SCHEDULER_REGISTRY:
            inst = get_scheduler(lowered)
            return inst, lowered
        if ":" in cleaned:
            module_path, attr_path = cleaned.split(":", 1)
            module_path = module_path.strip()
            attr_path = attr_path.strip()
            if not module_path or not attr_path:
                raise ValueError(f"Invalid module:Class scheduler reference: {scheduler_ref!r}")
            mod = import_module(module_path)
            target: Any = mod
            for part in attr_path.split("."):
                target = getattr(target, part)
            inst = target() if callable(target) else target
            if not isinstance(inst, SchedulerUnderTestProtocol):
                raise TypeError(
                    f"Resolved scheduler {scheduler_ref!r} does not implement SchedulerUnderTestProtocol"
                )
            return inst, cleaned
        # Trigger helpful KeyError with available registered schedulers.
        inst = get_scheduler(cleaned)
        return inst, cleaned.lower()

    if isinstance(scheduler_ref, type):
        inst = scheduler_ref()
        if not isinstance(inst, SchedulerUnderTestProtocol):
            raise TypeError(
                f"Scheduler class {scheduler_ref!r} does not implement SchedulerUnderTestProtocol"
            )
        spec = f"{scheduler_ref.__module__}:{scheduler_ref.__qualname__}"
        return inst, spec

    if isinstance(scheduler_ref, SchedulerUnderTestProtocol):
        name_lower = str(scheduler_ref.name).strip().lower()
        if name_lower in SCHEDULER_REGISTRY and type(scheduler_ref) is SCHEDULER_REGISTRY[name_lower]:
            spec = name_lower
        else:
            cls = type(scheduler_ref)
            spec = f"{cls.__module__}:{cls.__qualname__}"
        return scheduler_ref, spec

    raise TypeError(
        f"Expected scheduler name, 'module:Class', class, or instance; got {type(scheduler_ref).__name__}"
    )


def resolve_suite(
    suite_ref: SuiteSpec | str | Path | None = None,
) -> tuple[SuiteSpec, str | None]:
    """Resolve a SuiteSpec and its optional on-disk source path."""
    if suite_ref is None:
        return default_suite_spec(), str(DEFAULT_SUITE_V1_PATH.resolve())
    if isinstance(suite_ref, SuiteSpec):
        return suite_ref, None
    if isinstance(suite_ref, Path):
        resolved = suite_ref.resolve()
        return load_suite_spec(resolved), str(resolved)
    if isinstance(suite_ref, str):
        cleaned = suite_ref.strip()
        if not cleaned or cleaned in DEFAULT_SUITE_ALIASES:
            return default_suite_spec(), str(DEFAULT_SUITE_V1_PATH.resolve())
        candidate = Path(cleaned)
        if candidate.is_file():
            resolved = candidate.resolve()
            return load_suite_spec(resolved), str(resolved)
        raise FileNotFoundError(
            f"Unknown suite {suite_ref!r}: pass 'validate_suite_v1' or a valid TOML/JSON suite file path"
        )
    raise TypeError(f"Unsupported suite reference type: {type(suite_ref).__name__}")


def resolve_adapter(
    adapter_ref: BaseCustomerAdapter | CustomerAdapterConfig | str | Path | None = None,
    *,
    default_name: str = "synthetic_enterprise",
    idempotency_mode: IdempotencyMode | None = None,
) -> tuple[BaseCustomerAdapter, str | None]:
    """Resolve a customer adapter instance and optional config file path."""
    if isinstance(adapter_ref, BaseCustomerAdapter):
        if idempotency_mode is None:
            return adapter_ref, None
        cfg = ServerConfig(
            adapter_name=adapter_ref.adapter_name,
            idempotency_mode=idempotency_mode,
        )
        # Re-apply explicit idempotency override while keeping adapter config intact.
        from .adapters.server_config import _policy_override

        updated_cfg = replace(
            adapter_ref.config,
            idempotency=_policy_override(adapter_ref.config.idempotency, idempotency_mode),
        )
        _ = cfg
        return type(adapter_ref)(updated_cfg), None

    if isinstance(adapter_ref, CustomerAdapterConfig):
        if idempotency_mode is not None:
            from .adapters.server_config import _policy_override

            adapter_ref = replace(
                adapter_ref,
                idempotency=_policy_override(adapter_ref.idempotency, idempotency_mode),
            )
        return BaseCustomerAdapter(adapter_ref), None

    if adapter_ref is None:
        cfg = ServerConfig(
            adapter_name=default_name,
            idempotency_mode=idempotency_mode,
        )
        return resolve_adapter_for_config(cfg), None

    if isinstance(adapter_ref, (str, Path)):
        raw_str = str(adapter_ref).strip()
        if not raw_str:
            cfg = ServerConfig(
                adapter_name=default_name,
                idempotency_mode=idempotency_mode,
            )
            return resolve_adapter_for_config(cfg), None
        path_candidate = Path(raw_str)
        if path_candidate.is_file():
            resolved = str(path_candidate.resolve())
            cfg = ServerConfig(
                adapter_name=default_name,
                adapter_config_path=resolved,
                idempotency_mode=idempotency_mode,
            )
            return resolve_adapter_for_config(cfg), resolved
        cfg = ServerConfig(
            adapter_name=raw_str,
            idempotency_mode=idempotency_mode,
        )
        return resolve_adapter_for_config(cfg), None

    raise TypeError(f"Unsupported adapter reference type: {type(adapter_ref).__name__}")


def build_run_replay_command(
    *,
    record_dir: Path | str | None = None,
    suite_arg: str = "validate_suite_v1",
    scheduler_spec: str = "scheduler_a",
    transport: TransportKind = "python",
    adapter_arg: str = "synthetic_enterprise",
    seed_override: int | None = None,
    case_ids: Sequence[str] | None = None,
) -> str:
    """Build a deterministic CLI command string to reproduce or replay a run."""
    if record_dir is not None:
        return " ".join(
            [
                "python -B -m labdojo validate replay --record",
                shlex.quote(str(record_dir)),
            ]
        )
    parts = [
        "python -B -m labdojo validate run",
        "--suite",
        shlex.quote(str(suite_arg)),
        "--scheduler",
        shlex.quote(str(scheduler_spec)),
        "--transport",
        shlex.quote(str(transport)),
        "--adapter",
        shlex.quote(str(adapter_arg)),
    ]
    if seed_override is not None:
        parts.extend(["--seed", str(int(seed_override))])
    if case_ids:
        for cid in case_ids:
            parts.extend(["--case", shlex.quote(str(cid))])
    return " ".join(parts)


def _public_task(scenario: ScenarioSpec, adapter: BaseCustomerAdapter) -> SchedulerTask:
    raw = scenario.metadata.get("public_task")
    if not isinstance(raw, Mapping):
        raise ValueError("Declare metadata.public_task for this scenario.")
    moves = raw.get("moves", ())
    if not isinstance(moves, (list, tuple)):
        raise ValueError("public_task.moves must be a list of transfers.")
    goals = []
    for entry in moves:
        if not isinstance(entry, Mapping) or any(
            not isinstance(entry.get(key), str) or not entry[key]
            for key in ("carrier", "destination")
        ):
            raise ValueError("Each public transfer requires a carrier and destination.")
        fallback = entry.get("fallback")
        if fallback is not None and (not isinstance(fallback, str) or not fallback):
            raise ValueError("A public transfer fallback must be a slot name.")
        goals.append(TransferGoal(
            carrier=adapter.to_customer_carrier(entry["carrier"]),
            destination=adapter.to_customer_slot(entry["destination"]),
            fallback=adapter.to_customer_slot(fallback) if fallback is not None else None,
        ))
    async_mode = raw.get("async_mode", False)
    verify_secondary = raw.get("verify_secondary", False)
    if type(async_mode) is not bool or type(verify_secondary) is not bool:
        raise ValueError("Public task async_mode and verify_secondary must be booleans.")
    cancel_after_s = raw.get("cancel_after_s")
    if cancel_after_s is not None and (
        type(cancel_after_s) not in (int, float) or not isfinite(cancel_after_s)
        or cancel_after_s < 0 or not async_mode
    ):
        raise ValueError("Public task cancellation requires async mode and a non-negative time.")
    probe_operation = raw.get("probe_operation")
    if probe_operation is not None and (not isinstance(probe_operation, str) or not probe_operation):
        raise ValueError("Public task probe_operation must be a customer operation name.")
    if not goals and probe_operation is None:
        raise ValueError("A public task must declare a transfer or an interface probe.")
    return SchedulerTask(tuple(goals), async_mode, cancel_after_s, probe_operation, verify_secondary)


def _invalid_public_task(scenario: ScenarioSpec, transport: TransportKind, message: str) -> CaseVerdict:
    return CaseVerdict(
        case_id=scenario.case_id,
        title=scenario.title,
        category=scenario.category,
        transport=transport,
        verdict="INCONCLUSIVE",
        exit_code=EXIT_INCONCLUSIVE,
        required=scenario.required,
        seed=scenario.seed,
        scenario_digest=scenario.digest(),
        sim_time_s=0.0,
        wall_time_ms=0.0,
        event_count=0,
        event_digest=compute_events_digest(()),
        final_carrier_slots={},
        fault_evidence=tuple(
            FaultTriggerEvidence(fault.fault_id, fault.fault_type, fault.required)
            for fault in scenario.faults
        ),
        violations=(RuleViolation(
            rule_id="INVALID_PUBLIC_TASK",
            category="coverage_evidence",
            severity="inconclusive",
            message=message,
        ),),
        metadata={"executed": False},
    )


class _SchedulerClient:
    """Expose the customer operations of one host-owned driver."""

    __slots__ = ("__driver", "__notes", "__restart_faults", "__peer")

    def __init__(
        self,
        driver: PythonValidateDriver | HTTPValidateClient,
        restart_faults: frozenset[str],
        peer: PythonValidateDriver | HTTPValidateClient | None = None,
    ) -> None:
        self.__driver = driver
        self.__notes: list[dict[str, Any]] = []
        self.__restart_faults = set(restart_faults)
        self.__peer = peer

    def __sync(self) -> None:
        if self.__restart_faults:
            triggered = {
                evidence.fault_id
                for evidence in self.__driver.fault_evidence()
                if evidence.triggered_count
            } & self.__restart_faults
            if triggered:
                self.__restart_faults.difference_update(triggered)
                self.__driver.trigger_service_restart()
                if isinstance(self.__peer, HTTPValidateClient) and isinstance(self.__driver, HTTPValidateClient):
                    self.__peer._attach_server(self.__driver.server)
        self.__notes.extend(self.__driver.drain_notifications())

    def __run(
        self, action: Callable[_ClientParams, _ClientResult], *args: _ClientParams.args,
        **kwargs: _ClientParams.kwargs,
    ) -> _ClientResult:
        try:
            result = action(*args, **kwargs)
            self.__sync()
        except Exception:
            pass
        else:
            return result
        raise RuntimeError("The Validate client operation failed.")

    @property
    def transport(self) -> TransportKind:
        return self.__driver.transport

    @property
    def session_id(self) -> str:
        return self.__driver.session_id

    def call(
        self,
        customer_op: str,
        customer_payload: Mapping[str, Any] | None = None,
        *,
        client_request_id: str | None = None,
        async_mode: bool | None = None,
        timeout_s: float | None = None,
        callback_url: str | None = None,
    ) -> OperationResponse:
        return self.__run(
            self.__driver.call,
            customer_op,
            customer_payload,
            client_request_id=client_request_id,
            async_mode=async_mode,
            timeout_s=timeout_s,
            callback_url=callback_url,
        )

    def query_job(self, job_id: str) -> OperationResponse:
        return self.__run(self.__driver.query_job, job_id)

    def cancel_job(self, job_id: str) -> OperationResponse:
        return self.__run(self.__driver.cancel_job, job_id)

    def confirm_receipt(self, operation_id: str) -> OperationResponse:
        return self.__run(self.__driver.confirm_receipt, operation_id)

    def read_state(self, customer_device: str | None = None) -> OperationResponse:
        return self.__run(self.__driver.read_state, customer_device)

    def advance_time(self, duration_s: float) -> OperationResponse:
        return self.__run(self.__driver.advance_time, duration_s)

    def disconnect(self) -> None:
        self.__run(self.__driver.disconnect)

    def reconnect(self) -> None:
        self.__run(self.__driver.reconnect)

    def drain_notifications(self) -> list[dict[str, Any]]:
        self.__run(lambda: None)
        notes = self.__notes[:]
        self.__notes.clear()
        return notes


def _write_events_jsonl(path: Path, events: Sequence[ValidationEvent]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for ev in events:
            handle.write(canonical_json(ev.to_dict()) + "\n")
    return path


class ValidationRunner:
    """Deterministic LabDojo Validate suite runner for Python and HTTP transports."""

    def __init__(
        self,
        *,
        rule_engine: AcceptanceRuleEngine | None = None,
    ) -> None:
        self._rule_engine = rule_engine or AcceptanceRuleEngine()

    def run(
        self,
        scheduler: str | type[Any] | SchedulerUnderTestProtocol,
        *,
        suite: SuiteSpec | str | Path | None = None,
        cases: Sequence[str] | None = None,
        expected_case_ids: Sequence[str] | None = None,
        transport: TransportKind = "python",
        adapter: BaseCustomerAdapter | CustomerAdapterConfig | str | Path | None = None,
        idempotency_mode: IdempotencyMode | None = None,
        seed: int | None = None,
        out_dir: Path | str | None = None,
        run_id: str | None = None,
    ) -> RunReport:
        """Execute a validation suite against a scheduler and persist run artifacts."""
        if transport not in ("python", "http"):
            raise ValueError(f"Unsupported transport {transport!r}; expected 'python' or 'http'")

        scheduler_inst, scheduler_spec = resolve_scheduler(scheduler)
        suite_spec, suite_path = resolve_suite(suite)
        adapter_inst, adapter_config_path = resolve_adapter(
            adapter,
            default_name=suite_spec.adapter_config_name,
            idempotency_mode=idempotency_mode,
        )

        # Resolve scenario subset while preserving suite ordering.
        scenarios_by_id = {sc.case_id: sc for sc in suite_spec.scenarios}
        for spec in suite_spec.scenarios:
            _validate_scenario_spec(spec)
        if len(scenarios_by_id) != len(suite_spec.scenarios):
            raise ValueError("duplicate case_id in validation suite")
        if cases is None:
            selected_scenarios = list(suite_spec.scenarios)
        else:
            selected_scenarios = []
            seen: set[str] = set()
            for raw_cid in cases:
                cid = str(raw_cid).strip()
                if not cid or cid in seen:
                    continue
                if cid not in scenarios_by_id:
                    available = ", ".join(scenarios_by_id)
                    raise KeyError(f"Unknown scenario case_id {cid!r}; available: {available}")
                seen.add(cid)
                selected_scenarios.append(scenarios_by_id[cid])

        if expected_case_ids is not None:
            resolved_expected_ids = tuple(dict.fromkeys(str(cid) for cid in expected_case_ids))
        elif cases is None:
            resolved_expected_ids = tuple(sc.case_id for sc in suite_spec.scenarios if sc.required)
        else:
            resolved_expected_ids = tuple(sc.case_id for sc in selected_scenarios)

        eff_run_id = run_id or f"run-{uuid.uuid4().hex[:12]}"
        if seed is not None:
            if isinstance(seed, bool) or not isinstance(seed, int):
                raise ValueError(f"seed must be an integer, got {seed!r}")
            run_seed = int(seed)
            seed_override: int | None = int(seed)
        else:
            default_suite_seed = suite_spec.metadata.get("seed")
            if isinstance(default_suite_seed, int) and not isinstance(default_suite_seed, bool):
                run_seed = default_suite_seed
            elif suite_spec.scenarios:
                run_seed = int(suite_spec.scenarios[0].seed)
            else:
                run_seed = DEFAULT_FALLBACK_SEED
            seed_override = None

        # Collect authoritative provenance and real ValidateSession parameter snapshot.
        sim_eval_ver = str(cli_evaluation_version())
        src_commit = str(source_revision())
        with ValidateSession(
            workcell=suite_spec.workcell,
            seed=run_seed,
            session_id=f"val-meta-{eff_run_id}",
            source_commit=src_commit,
        ) as meta_session:
            param_snapshot = meta_session.parameter_snapshot
            param_snapshot_digest = meta_session.parameter_snapshot_digest

        created_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        temp_out_ctx: tempfile.TemporaryDirectory[str] | None = None
        if out_dir is not None:
            target_out_dir = Path(out_dir).resolve()
            target_out_dir.mkdir(parents=True, exist_ok=True)
            for name in ("cases", "record_manifest.json", "run_report.json"):
                target = target_out_dir / name
                if target.exists() or target.is_symlink():
                    raise ValueError(f"Use a fresh output directory, found existing {name}")
            persist_artifacts = True
        else:
            temp_out_ctx = tempfile.TemporaryDirectory(prefix="labdojo_validate_run_")
            target_out_dir = Path(temp_out_ctx.name).resolve()
            persist_artifacts = False

        try:
            case_verdicts: list[CaseVerdict] = []
            for scenario in selected_scenarios:
                effective_scenario = (
                    replace(scenario, seed=seed_override)
                    if seed_override is not None
                    else scenario
                )
                verdict = self._run_single_case(
                    scheduler=scheduler_inst,
                    suite=suite_spec,
                    scenario=effective_scenario,
                    transport=transport,
                    adapter=adapter_inst,
                    run_id=eff_run_id,
                    out_dir=target_out_dir,
                    persist_paths=persist_artifacts,
                )
                case_verdicts.append(verdict)

            fault_coverage = compute_fault_coverage(case_verdicts)
            overall_verdict, overall_exit = compute_run_verdict(
                case_verdicts,
                resolved_expected_ids,
            )

            passed_count = sum(1 for c in case_verdicts if c.verdict == "PASS")
            failed_count = sum(1 for c in case_verdicts if c.verdict == "FAIL")
            inconclusive_count = sum(1 for c in case_verdicts if c.verdict == "INCONCLUSIVE")

            replay_cmd = build_run_replay_command(
                record_dir=target_out_dir if persist_artifacts else None,
                suite_arg=suite_path or suite_spec.suite_id,
                scheduler_spec=scheduler_spec,
                transport=transport,
                adapter_arg=adapter_config_path or adapter_inst.adapter_name,
                seed_override=seed_override,
                case_ids=[sc.case_id for sc in selected_scenarios] if cases is not None else None,
            )

            metadata = RunMetadata(
                run_id=eff_run_id,
                suite_id=suite_spec.suite_id,
                suite_digest=suite_spec.digest(),
                scheduler_name=str(scheduler_inst.name),
                scheduler_version=str(scheduler_inst.version),
                transport=transport,
                adapter_name=adapter_inst.adapter_name,
                adapter_digest=adapter_inst.config_digest,
                sim_evaluation_version=sim_eval_ver,
                source_commit=src_commit,
                parameter_snapshot_digest=param_snapshot_digest,
                parameter_snapshot=param_snapshot,
                seed=run_seed,
                created_utc=created_utc,
            )

            frozen_inputs = {
                "suite_spec": suite_spec.to_dict(),
                "adapter_config": adapter_inst.config.to_dict(),
                "seed_override": seed_override,
            }
            report = RunReport(
                metadata=metadata,
                verdict=overall_verdict,
                exit_code=overall_exit,
                total_cases=len(case_verdicts),
                passed_cases=passed_count,
                failed_cases=failed_count,
                inconclusive_cases=inconclusive_count,
                expected_case_ids=resolved_expected_ids,
                fault_coverage=fault_coverage,
                cases=tuple(case_verdicts),
                replay_command=replay_cmd,
                verification_inputs=frozen_inputs,
            )

            if persist_artifacts:
                report_path = write_report_json(report, target_out_dir / "run_report.json")
                manifest_payload = {
                    "schema_version": VALIDATE_SCHEMA_VERSION,
                    "validate_engine_version": metadata.validate_engine_version,
                    "report_digest": canonical_sha256(report.to_dict()),
                    "run_id": eff_run_id,
                    "suite_id": suite_spec.suite_id,
                    "suite_path": suite_path,
                    **frozen_inputs,
                    "suite_digest": suite_spec.digest(),
                    "scheduler_spec": scheduler_spec,
                    "scheduler_name": str(scheduler_inst.name),
                    "scheduler_version": str(scheduler_inst.version),
                    "transport": transport,
                    "adapter_name": adapter_inst.adapter_name,
                    "adapter_config_path": adapter_config_path,
                    "adapter_class": type(adapter_inst).__name__,
                    "adapter_digest": adapter_inst.config_digest,
                    "idempotency_mode": idempotency_mode,
                    "seed": run_seed,
                    "selected_case_ids": [sc.case_id for sc in selected_scenarios],
                    "expected_case_ids": list(resolved_expected_ids),
                    "sim_evaluation_version": sim_eval_ver,
                    "source_commit": src_commit,
                    "parameter_snapshot_digest": param_snapshot_digest,
                    "run_report_file": report_path.name,
                    "replay_command": replay_cmd,
                    "created_utc": created_utc,
                }
                manifest_path = target_out_dir / "record_manifest.json"
                manifest_path.write_text(
                    json.dumps(manifest_payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                    encoding="utf-8",
                )

            return report
        finally:
            if temp_out_ctx is not None:
                temp_out_ctx.cleanup()

    def _run_single_case(
        self,
        *,
        scheduler: SchedulerUnderTestProtocol,
        suite: SuiteSpec,
        scenario: ScenarioSpec,
        transport: TransportKind,
        adapter: BaseCustomerAdapter,
        run_id: str,
        out_dir: Path,
        persist_paths: bool,
    ) -> CaseVerdict:
        try:
            task = _public_task(scenario, adapter)
        except ValueError as exc:
            return _invalid_public_task(scenario, transport, str(exc))

        case_dir = out_dir / "cases" / scenario.case_id
        state_dir = case_dir / "state"
        state_dir.mkdir(parents=True, exist_ok=False)

        events_path = case_dir / "events.jsonl"
        native_log_path = case_dir / "native_action_log.jsonl"

        # Every case owns its engine and state directory. Stable role labels
        # preserve replay without embedding the case name or seed in job IDs.
        primary_sid = "validate-primary"
        secondary_sid = "validate-secondary"
        needs_isolation = task.verify_secondary
        restart_faults = frozenset(
            fault.fault_id for fault in scenario.faults if fault.params.get("trigger_restart") is True
        )

        server_cfg = ServerConfig(
            host="127.0.0.1",
            port=0,
            state_dir=str(state_dir),
            adapter_name=adapter.adapter_name,
            time_mode="fast_sim",
            auth_token=uuid.uuid4().hex if transport == "http" else None,
        )

        engine: ValidateRuntimeEngine | None = None
        http_server: ValidateHTTPServer | None = None
        primary_driver: PythonValidateDriver | HTTPValidateClient | None = None
        secondary_driver: PythonValidateDriver | HTTPValidateClient | None = None

        start_wall = time.perf_counter()
        scheduler_summary: dict[str, Any] = {}
        scheduler_exception: str | None = None
        sec_initial_slots: dict[str, Any] = {}

        try:
            if transport == "python":
                engine = ValidateRuntimeEngine(server_cfg, adapter=adapter)
                primary_driver = PythonValidateDriver(
                    engine=engine,
                    scenario=scenario,
                    workcell=suite.workcell,
                    seed=scenario.seed,
                    session_id=primary_sid,
                    run_id=run_id,
                    owns_engine=False,
                )
                if needs_isolation:
                    secondary_driver = PythonValidateDriver(
                        engine=engine,
                        scenario=scenario,
                        workcell=suite.workcell,
                        seed=scenario.seed,
                        session_id=secondary_sid,
                        run_id=run_id,
                        owns_engine=False,
                    )
            else:
                http_server = ValidateHTTPServer(server_cfg, adapter=adapter).start()
                primary_driver = HTTPValidateClient.connect_server(
                    http_server,
                    scenario=scenario,
                    workcell=suite.workcell,
                    seed=scenario.seed,
                    session_id=primary_sid,
                    run_id=run_id,
                    owns_server=False,
                )
                if needs_isolation:
                    secondary_driver = HTTPValidateClient.connect_server(
                        http_server,
                        scenario=scenario,
                        workcell=suite.workcell,
                        seed=scenario.seed,
                        session_id=secondary_sid,
                        run_id=run_id,
                        owns_server=False,
                    )

            if secondary_driver is not None:
                sec_initial_slots = dict(
                    secondary_driver.public_snapshot().get("carrier_slots", {})
                )

            primary_proxy = _SchedulerClient(primary_driver, restart_faults, secondary_driver)
            secondary_proxy = (
                _SchedulerClient(secondary_driver, restart_faults, primary_driver)
                if secondary_driver is not None else None
            )

            try:
                raw_summary = scheduler.run_scenario(task, primary_proxy, secondary_driver=secondary_proxy)
                if isinstance(raw_summary, Mapping):
                    scheduler_summary = dict(raw_summary)
            except Exception as exc:  # noqa: BLE001
                scheduler_exception = f"{type(exc).__name__}: {exc}"

            events = primary_driver.events()
            fault_evidence = primary_driver.fault_evidence()
            final_snapshot = primary_driver.public_snapshot()
            sess_meta = primary_driver.session_metadata()

            if scheduler_exception is not None:
                final_snapshot = dict(final_snapshot)
                final_snapshot["internal_error"] = True

            extra_metadata: dict[str, Any] = {
                "session_id": primary_driver.session_id,
                "parameter_snapshot_digest": sess_meta.get("parameter_snapshot_digest"),
                "restart_count": sess_meta.get("restart_count", 0),
                "scheduler_summary": scheduler_summary,
                "notifications_count": sum(
                    event.caller == "callback_dispatcher" and event.delivered is True
                    for event in events
                ),
            }
            if scheduler_exception is not None:
                extra_metadata["scheduler_exception"] = scheduler_exception

            if secondary_driver is not None:
                sec_final_snap = secondary_driver.public_snapshot()
                sec_final_slots = dict(sec_final_snap.get("carrier_slots", {}))
                sec_events = secondary_driver.events()
                distinct_ids = secondary_driver.session_id != primary_driver.session_id
                sec_unmutated = sec_final_slots == sec_initial_slots
                no_cross_events = (
                    all(ev.session_id == primary_driver.session_id for ev in events)
                    and all(ev.session_id == secondary_driver.session_id for ev in sec_events)
                )
                sched_iso_flag = scheduler_summary.get("session_isolation_intact")
                sched_iso_ok = True if sched_iso_flag is None else bool(sched_iso_flag)
                isolation_intact = (
                    distinct_ids and sec_unmutated and no_cross_events and sched_iso_ok
                )
                extra_metadata["secondary_session_id"] = secondary_driver.session_id
                extra_metadata["secondary_initial_slots"] = sec_initial_slots
                extra_metadata["secondary_final_slots"] = sec_final_slots
                extra_metadata["session_isolation_intact"] = isolation_intact
                extra_metadata["cross_session_leak"] = not isolation_intact

            _write_events_jsonl(events_path, events)
            primary_driver.export_native_action_log(native_log_path)
            extra_metadata.update(native_evidence(
                native_log_path.read_bytes(), session_id=primary_sid,
                seed=scenario.seed, sim_version=str(cli_evaluation_version()),
            ))

            if persist_paths:
                extra_metadata["event_log_path"] = str(events_path)
                extra_metadata["native_action_log_path"] = str(native_log_path)
                extra_metadata["state_dir"] = str(state_dir)

            wall_time_ms = (time.perf_counter() - start_wall) * 1000.0

            return self._rule_engine.evaluate_case(
                scenario=scenario,
                transport=transport,
                events=events,
                fault_evidence=fault_evidence,
                final_snapshot=final_snapshot,
                wall_time_ms=wall_time_ms,
                executed=True,
                extra_metadata=extra_metadata,
            )
        finally:
            active_http_srv: ValidateHTTPServer | None = None
            if isinstance(primary_driver, HTTPValidateClient):
                active_http_srv = primary_driver.server

            if secondary_driver is not None:
                try:
                    secondary_driver.close()
                except Exception:
                    pass
            if primary_driver is not None:
                try:
                    primary_driver.close()
                except Exception:
                    pass
            if active_http_srv is not None:
                try:
                    active_http_srv.stop()
                except Exception:
                    pass
            if http_server is not None and http_server is not active_http_srv:
                try:
                    http_server.stop()
                except Exception:
                    pass
            if engine is not None:
                try:
                    engine.close()
                except Exception:
                    pass


__all__ = [
    "DEFAULT_FALLBACK_SEED",
    "DEFAULT_SUITE_ALIASES",
    "ValidationRunner",
    "build_run_replay_command",
    "compute_fault_coverage",
    "compute_run_verdict",
    "resolve_adapter",
    "resolve_scheduler",
    "resolve_suite",
]
