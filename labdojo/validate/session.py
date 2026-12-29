"""Independent simulation session for LabDojo Validate.

Directly wraps ONE authoritative LabDojo ``Session`` + ``Core`` + ``LabWorld`` +
``WorldSlotIndex`` + ``WorldDeadlineScheduler`` + ``ActionLog`` instance.
The parameter snapshot is computed from the declarations before creating the world.
Never maintains a second copy of device or carrier state and never leaks hidden
truth fields through public responses or snapshots.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from math import isfinite
from pathlib import Path
import tempfile
import time
from typing import Any

from labdojo.cli.core import Core
from labdojo.cli.session import Session
from labdojo.cli.unified_world import validate_unified_world_inputs
from labdojo.cli.units import MAX_TIME_US, to_microseconds
from labdojo.simulator.device_commands import DefinedExecutionError
from labdojo.simulator.station_protocol import DeviceFault
from labdojo.simulator.world_deadlines import WorldDeadlineScheduler
from labdojo.simulator.lab_world import LabWorld
from labdojo.simulator.world_reader_adapter import READER_ASSET_ID, load_reader_asset
from labdojo.simulator.world_shaker_adapter import SHAKER_ASSET_ID, load_shaker_asset
from labdojo.simulator.world_slots import SlotError, SlotKey, WorldSlotIndex

from .contract import (
    LifecycleFlags,
    OperationError,
    OperationRequest,
    OperationResponse,
    ScenarioSpec,
    WorkcellSpec,
    canonical_json,
    canonical_sha256,
)
from .scenario import apply_workcell_overrides, default_empty_workcell_spec, render_toml_document

_ERROR_ID_MAP: dict[str, tuple[str, int, bool]] = {
    "DeviceBusy": ("DEVICE_BUSY", 409, True),
    "PositionOccupied": ("POSITION_OCCUPIED", 409, False),
    "DeviceOffline": ("DEVICE_OFFLINE", 503, True),
    "DoorClosed": ("DOOR_CLOSED", 409, False),
    "CarrierMissing": ("CARRIER_MISSING", 404, False),
    "WrongFormat": ("WRONG_FORMAT", 400, False),
    "PositionUnknown": ("POSITION_UNKNOWN", 404, False),
    "DeviceFaulted": ("COMMAND_REJECTED", 409, False),
    "CommandRejected": ("COMMAND_REJECTED", 409, False),
    "UnsupportedAction": ("UNSUPPORTED_OPERATION", 400, False),
    "SessionSealed": ("SESSION_CLOSED", 410, False),
    "InvalidCommandExecutionUUID": ("JOB_NOT_FOUND", 404, False),
    "BudgetExhausted": ("COMMAND_REJECTED", 429, False),
}


# Bind archives only to this public declaration format. A different runtime
# must never be accepted by simply echoing the archived runtime identifier.
PARAMETER_RUNTIME = "labdojo.validate.unified.v1"


def _prepare_parameters(
    workcell: WorkcellSpec,
    layout: dict[str, Any],
    inputs: dict[str, Any],
) -> dict[str, Any]:
    """Resolve only settings consumed and exposed by the unified adapters."""
    if inputs.get("public", {}).get("layout") != "layout.toml":
        raise ValueError("Validate requires the embedded layout.toml")
    plan = validate_unified_world_inputs(render_toml_document(inputs), layout=render_toml_document(layout))
    handoff = workcell.handoff_duration_s
    if type(handoff) not in (int, float) or not isfinite(handoff) or handoff < 0:
        raise ValueError("handoff_duration_s must be a finite nonnegative number")
    devices = {}
    for dev in plan.devices:
        defaults = {}
        if dev.asset == READER_ASSET_ID and not dev.timed:
            defaults = {"seconds_per_read": load_reader_asset()["parameters"]["seconds_per_read"]}
        elif dev.asset == SHAKER_ASSET_ID and not plan.unified_full_families:
            asset = load_shaker_asset()["parameters"]
            defaults = {key: asset[key] for key in ("min_speed_rpm", "max_speed_rpm", "orbit_diameter_mm")}
        unused = set(dev.parameters) - defaults.keys()
        if unused:
            raise ValueError(f"{dev.device_id}: parameter not consumed by this adapter: {sorted(unused)}")
        settings = {}
        for key, default in defaults.items():
            value = dev.parameters.get(key, default)
            if type(value) not in (int, float) or not isfinite(value) or value <= 0:
                raise ValueError(f"{dev.device_id}.{key} must be finite and positive")
            settings[key] = {"source": "layout" if key in dev.parameters else "asset", "value": value}
        if "min_speed_rpm" in settings and settings["min_speed_rpm"]["value"] > settings["max_speed_rpm"]["value"]:
            raise ValueError(f"{dev.device_id}: min_speed_rpm exceeds max_speed_rpm")
        devices[dev.device_id] = settings
    return {
        "schema": "labdojo.validate.public_parameters.v1",
        "runtime": PARAMETER_RUNTIME,
        "backend": plan.backend.backend,
        "lab": workcell.parameter_lab,
        "revision": workcell.parameter_revision,
        "layout_sha256": plan.layout_sha256,
        "assets": {dev.device_id: dev.asset for dev in plan.devices},
        "handoff_duration_s": float(handoff),
        "devices": devices,
    }


def build_parameter_snapshot(
    workcell: WorkcellSpec,
    layout: dict[str, Any],
    inputs: dict[str, Any],
    *,
    runtime: str | None = None,
) -> dict[str, Any]:
    """Recompute the snapshot from Validate declarations without creating a world."""
    if runtime is not None and runtime != PARAMETER_RUNTIME:
        raise ValueError("incompatible parameter runtime")
    parameters = _prepare_parameters(workcell, layout, inputs)
    return {**parameters, "digest": canonical_sha256(parameters)}


def _check_applied_parameters(session: Session, snapshot: dict[str, Any]) -> None:
    """Verify the exact embedded layout and all resolved settings in the live session."""
    unified = session.unified_session
    manifest = unified.input_manifest
    if manifest["layout_sha256"] != snapshot["layout_sha256"] or manifest["devices"] != snapshot["assets"]:
        raise ValueError("Loaded layout differs from Validate declarations")
    for device_id, settings in snapshot["devices"].items():
        live = unified.adapters[device_id].inspect()
        for key, setting in settings.items():
            if live.get(key) != setting["value"]:
                raise ValueError(f"{device_id}.{key} differs from the resolved setting")


def _map_cli_error(error_payload: Mapping[str, Any] | None) -> OperationError:
    if not error_payload:
        return OperationError(
            code="INTERNAL_ERROR",
            message="Unknown execution failure",
            http_status=500,
            retryable=False,
        )
    error_id = error_payload.get("error_id")
    error_class = error_payload.get("class")
    parameter = error_payload.get("parameter")
    message = str(error_payload.get("message", "Operation failed"))
    fix = error_payload.get("fix")

    if isinstance(error_id, str) and error_id in _ERROR_ID_MAP:
        code, http_status, retryable = _ERROR_ID_MAP[error_id]
    elif error_class == "ValidationError":
        if parameter == "request_id" and "already belongs" in message.lower():
            code, http_status, retryable = ("DUPLICATE_REQUEST", 409, False)
        else:
            code, http_status, retryable = ("INVALID_ARGUMENT", 400, False)
    else:
        code, http_status, retryable = ("INTERNAL_ERROR", 500, False)

    details: dict[str, Any] = {}
    if error_id is not None:
        details["native_error_id"] = error_id
    if error_class is not None:
        details["native_error_class"] = error_class
    if parameter is not None:
        details["parameter"] = parameter

    return OperationError(
        code=code,
        message=message,
        http_status=http_status,
        retryable=retryable,
        fix=str(fix) if fix is not None else None,
        details=details,
    )


def _map_world_exception(exc: BaseException) -> OperationError:
    if isinstance(exc, (SlotError, DeviceFault)):
        code, http_status, retryable = _ERROR_ID_MAP.get(exc.error_id, ("COMMAND_REJECTED", 409, False))
        return OperationError(
            code=code,
            message=exc.message,
            http_status=http_status,
            retryable=retryable,
            fix=exc.fix,
            details={"native_error_id": exc.error_id},
        )
    if isinstance(exc, DefinedExecutionError):
        payload = exc.payload()
        return _map_cli_error({
            "class": payload.get("type"),
            "error_id": payload.get("error_id"),
            "parameter": payload.get("parameter"),
            "fix": payload.get("fix"),
            "message": payload.get("message"),
        })
    if isinstance(exc, ValueError):
        return OperationError(
            code="INVALID_ARGUMENT",
            message=str(exc),
            http_status=400,
            retryable=False,
        )
    return OperationError(
        code="INTERNAL_ERROR",
        message="Internal simulation execution error",
        http_status=500,
        retryable=False,
    )


class ValidateSession:
    """Authoritative Validate session wrapping LabDojo's native unified Session and LabWorld."""

    def __init__(
        self,
        *,
        workcell: WorkcellSpec | None = None,
        scenario: ScenarioSpec | None = None,
        session_id: str | None = None,
        initial_slots: Mapping[str, str] | None = None,
        seed: int | str | None = None,
        source_commit: str | None = None,
    ) -> None:
        self._workcell = workcell or default_empty_workcell_spec()
        self._scenario = scenario

        merged_slots: dict[str, str] = {}
        if scenario is not None and scenario.initial_slots:
            merged_slots.update(scenario.initial_slots)
        if initial_slots:
            merged_slots.update({str(k): str(v) for k, v in initial_slots.items()})

        effective_seed: int | str | None = seed if seed is not None else (scenario.seed if scenario is not None else None)
        layout_dict, scenario_dict, layout_toml, scenario_toml = apply_workcell_overrides(
            self._workcell,
            initial_slots=merged_slots or None,
            seed=effective_seed,
        )

        self._parameter_snapshot = build_parameter_snapshot(self._workcell, layout_dict, scenario_dict)
        self._parameter_snapshot_digest = str(self._parameter_snapshot["digest"])

        self._tmpdir = tempfile.TemporaryDirectory(prefix="labdojo_validate_")
        try:
            tmp_path = Path(self._tmpdir.name)
            (tmp_path / "layout.toml").write_bytes(layout_toml.encode("utf-8"))
            scenario_path = tmp_path / "scenario.toml"
            scenario_path.write_text(scenario_toml, encoding="utf-8")
            self._cli_session = Session(
                scenario_path,
                session_id=session_id,
                source_commit=source_commit,
            )
            _check_applied_parameters(self._cli_session, self._parameter_snapshot)
            self._cli_session.open_log("cli")
        except Exception:
            self._tmpdir.cleanup()
            raise

        self._closed: bool = False
        self._op_seq: int = 0
        self._attempt_seq: int = 0
        # Used ONLY when use_native_cli_request_id=True for timed move_carrier calls.
        self._timed_request_cache: dict[tuple[str, str], tuple[str, OperationResponse]] = {}

    def __enter__(self) -> ValidateSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ properties

    @property
    def session_id(self) -> str:
        return self._cli_session.session_id

    @property
    def sim_time_s(self) -> float:
        with self._cli_session.lock:
            self._cli_session.sync_unified_time_us(self.world.time_us)
            return float(self._cli_session.time_s)

    @property
    def parameter_snapshot(self) -> dict[str, Any]:
        return deepcopy(self._parameter_snapshot)

    @property
    def parameter_snapshot_digest(self) -> str:
        return self._parameter_snapshot_digest

    @property
    def cli_session(self) -> Session:
        return self._cli_session

    @property
    def world(self) -> LabWorld:
        return self._cli_session.world

    @property
    def slot_index(self) -> WorldSlotIndex:
        return self._cli_session.world.slot_index

    @property
    def scheduler(self) -> WorldDeadlineScheduler:
        return self._cli_session.world.scheduler

    @property
    def action_log(self) -> Any:
        return self._cli_session.log

    @property
    def closed(self) -> bool:
        return self._closed

    # ------------------------------------------------------------------ helpers

    def _next_ids(self, request: OperationRequest) -> tuple[str, str]:
        self._op_seq += 1
        self._attempt_seq += 1
        op_id = request.operation_id or f"op-{self._op_seq:06d}"
        att_id = request.attempt_id or f"att-{self._attempt_seq:06d}"
        return op_id, att_id

    def _resolve_slot_key(self, slot_ref: str | Sequence[str]) -> tuple[str, SlotKey]:
        us = self._cli_session.unified_session
        if isinstance(slot_ref, (list, tuple)) and len(slot_ref) == 2:
            slot_key: SlotKey = (str(slot_ref[0]), str(slot_ref[1]))
            if not self.world.has_slot(slot_key):
                raise DeviceFault(
                    "PositionUnknown",
                    f"Unknown slot {slot_key[0]}.{slot_key[1]}",
                    "specify a declared slot from list_slots",
                )
            port_id = us.slot_to_port.get(slot_key, f"{slot_key[0]}.{slot_key[1]}")
            return port_id, slot_key
        if not isinstance(slot_ref, str) or not slot_ref.strip():
            raise ValueError(f"Slot identifier must be a non-empty string or 2-tuple, got {slot_ref!r}")
        cleaned = slot_ref.strip()
        if cleaned in us.port_to_slot:
            slot_key = us.port_to_slot[cleaned]
            return cleaned, slot_key
        if "." in cleaned:
            owner, sid = cleaned.split(".", 1)
            candidate: SlotKey = (owner, sid)
            if self.world.has_slot(candidate):
                port_id = us.slot_to_port.get(candidate, cleaned)
                return port_id, candidate
        raise DeviceFault(
            "PositionUnknown",
            f"Unknown slot {cleaned!r}",
            "specify a declared slot from list_slots",
        )

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("ValidateSession is already closed")

    def _closed_response(
        self,
        request: OperationRequest,
        operation_id: str,
        attempt_id: str,
        start_wall: float,
    ) -> OperationResponse:
        return OperationResponse(
            ok=False,
            operation=request.operation,
            operation_id=operation_id,
            attempt_id=attempt_id,
            session_id=self.session_id,
            client_request_id=request.client_request_id,
            error=OperationError(
                code="SESSION_CLOSED",
                message="Validation session is closed",
                http_status=410,
                retryable=False,
            ),
            lifecycle=LifecycleFlags(request_received=True, receipt_sent=True),
            sim_time_s=float(self._cli_session.time_s),
            wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
            transport_delivered=True,
        )

    def _resolve_move_duration_s(self, params: Mapping[str, Any]) -> float:
        raw_dur = params.get("duration_s")
        if raw_dur is not None:
            if isinstance(raw_dur, bool) or not isinstance(raw_dur, (int, float)) or not isfinite(raw_dur) or raw_dur < 0.0:
                raise ValueError(f"duration_s must be a finite nonnegative number, got {raw_dur!r}")
            return float(raw_dur)
        if self._scenario is not None:
            return float(self._scenario.transport_duration_s) if self._scenario.use_timed_transport else 0.0
        return self._parameter_snapshot["handoff_duration_s"]

    # ------------------------------------------------------------------ public API

    def public_snapshot(self) -> dict[str, Any]:
        """Return only public state, without hidden settings or faults."""
        with self._cli_session.lock:
            snap = self._cli_session.public_snapshot()
            snap["session_id"] = self.session_id
            snap["parameter_snapshot_digest"] = self._parameter_snapshot_digest
            snap["closed"] = self._closed
            return snap

    def execute_operation(
        self,
        request: OperationRequest,
        *,
        use_native_cli_request_id: bool = False,
    ) -> OperationResponse:
        """Execute a unified operation against the live LabWorld / Core instance."""
        start_wall = time.perf_counter()
        with self._cli_session.lock:
            op_id, att_id = self._next_ids(request)
            if self._closed or self._cli_session.sealed:
                return self._closed_response(request, op_id, att_id, start_wall)

            op = request.operation
            params = request.params or {}

            if op == "move_carrier":
                return self._execute_move_carrier(
                    request,
                    op_id=op_id,
                    att_id=att_id,
                    start_wall=start_wall,
                    use_native_cli_request_id=use_native_cli_request_id,
                )

            if op == "advance_time":
                raw_dur = params.get("duration_s", params.get("duration"))
                if raw_dur is None:
                    return self._error_response(
                        request,
                        op_id,
                        att_id,
                        start_wall,
                        OperationError(
                            code="INVALID_ARGUMENT",
                            message="advance_time requires duration_s",
                            http_status=400,
                            retryable=False,
                        ),
                    )
                try:
                    new_time = self.advance_time(float(raw_dur))
                except Exception as exc:
                    return self._error_response(request, op_id, att_id, start_wall, _map_world_exception(exc))
                return OperationResponse(
                    ok=True,
                    operation=op,
                    operation_id=op_id,
                    attempt_id=att_id,
                    session_id=self.session_id,
                    client_request_id=request.client_request_id,
                    result={"time_s": new_time, "advanced_s": float(raw_dur)},
                    lifecycle=LifecycleFlags(
                        request_received=True,
                        action_started=True,
                        action_effective=True,
                        action_completed=True,
                        receipt_sent=True,
                    ),
                    sim_time_s=new_time,
                    wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                    transport_delivered=True,
                )

            tokens = self._build_cli_tokens(request)
            if tokens is None:
                return self._error_response(
                    request,
                    op_id,
                    att_id,
                    start_wall,
                    OperationError(
                        code="UNSUPPORTED_OPERATION",
                        message=f"Unsupported operation: {op!r}",
                        http_status=400,
                        retryable=False,
                    ),
                )
            if isinstance(tokens, OperationError):
                return self._error_response(request, op_id, att_id, start_wall, tokens)

            return self._execute_via_core(
                request,
                tokens,
                op_id=op_id,
                att_id=att_id,
                start_wall=start_wall,
                use_native_cli_request_id=use_native_cli_request_id,
            )

    def _execute_move_carrier(
        self,
        request: OperationRequest,
        *,
        op_id: str,
        att_id: str,
        start_wall: float,
        use_native_cli_request_id: bool,
    ) -> OperationResponse:
        params = request.params or {}
        carrier = params.get("carrier") or params.get("carrier_id")
        target_ref = params.get("to") or params.get("target_slot") or params.get("slot")
        if not isinstance(carrier, str) or not carrier.strip():
            return self._error_response(
                request,
                op_id,
                att_id,
                start_wall,
                OperationError(
                    code="INVALID_ARGUMENT",
                    message="move_carrier requires non-empty 'carrier'",
                    http_status=400,
                    retryable=False,
                ),
            )
        if not target_ref:
            return self._error_response(
                request,
                op_id,
                att_id,
                start_wall,
                OperationError(
                    code="INVALID_ARGUMENT",
                    message="move_carrier requires 'to' target slot",
                    http_status=400,
                    retryable=False,
                ),
            )

        try:
            duration_s = self._resolve_move_duration_s(params)
        except ValueError as exc:
            return self._error_response(request, op_id, att_id, start_wall, _map_world_exception(exc))

        if duration_s <= 0.0:
            to_str = (
                f"{target_ref[0]}.{target_ref[1]}"
                if isinstance(target_ref, (list, tuple)) and len(target_ref) == 2
                else str(target_ref)
            )
            tokens = ["call", "world", "move_carrier", "--carrier", carrier.strip(), "--to", to_str]
            return self._execute_via_core(
                request,
                tokens,
                op_id=op_id,
                att_id=att_id,
                start_wall=start_wall,
                use_native_cli_request_id=use_native_cli_request_id,
            )

        # Timed move_carrier path via LabWorld.move_carrier_timed advancing UnifiedLabClock.
        caller = request.caller or "scheduler"
        cache_key = (
            (caller, request.client_request_id)
            if (use_native_cli_request_id and request.client_request_id)
            else None
        )
        canonical_payload = canonical_json({
            "operation": "move_carrier",
            "carrier": carrier.strip(),
            "to": list(target_ref) if isinstance(target_ref, (list, tuple)) else str(target_ref),
            "duration_s": duration_s,
        })
        if cache_key is not None and cache_key in self._timed_request_cache:
            prior_identity, prior_resp = self._timed_request_cache[cache_key]
            if prior_identity != canonical_payload:
                return self._error_response(
                    request,
                    op_id,
                    att_id,
                    start_wall,
                    OperationError(
                        code="DUPLICATE_REQUEST",
                        message="Request ID already belongs to another request",
                        http_status=409,
                        retryable=False,
                    ),
                )
            return OperationResponse(
                ok=prior_resp.ok,
                operation=prior_resp.operation,
                operation_id=prior_resp.operation_id,
                attempt_id=att_id,
                session_id=self.session_id,
                client_request_id=request.client_request_id,
                result=deepcopy(prior_resp.result),
                error=prior_resp.error,
                lifecycle=prior_resp.lifecycle,
                sim_time_s=self.sim_time_s,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport_delivered=True,
                duplicate_of=prior_resp.operation_id,
            )

        try:
            pid, target_slot = self._resolve_slot_key(target_ref)
            us = self._cli_session.unified_session
            snap_before = self._cli_session.public_snapshot()
            carrier_clean = carrier.strip()
            if carrier_clean not in snap_before["carriers"]:
                raise SlotError(
                    "CarrierMissing",
                    f"Unknown carrier {carrier_clean!r}",
                    "use a carrier ID from list_carriers",
                )
            c_before = snap_before["carriers"][carrier_clean]
            if target_slot[0] not in us.adapters and c_before["format"] not in snap_before["slots"][pid]["accepts"]:
                raise DeviceFault(
                    "WrongFormat",
                    f"Slot {pid!r} does not accept carrier {carrier_clean!r} format {c_before['format']!r}",
                    "choose a format-compatible slot",
                )
            target_time_us = self.world.time_us + to_microseconds(duration_s)
            self._cli_session.require_time_target(target_time_us)
            self._cli_session.require_budget({"actions": 1, "moves": 1})

            transport_id = str(params.get("transport_id", "validate_transport"))
            timed_receipt = self.world.move_carrier_timed(
                carrier_clean,
                target_slot,
                duration_s=duration_s,
                transport_id=transport_id,
            )
            self._cli_session.sync_unified_time_us(self.world.time_us)
            self._cli_session.charge({"actions": 1, "moves": 1})
            self._cli_session.spent["time_s"] = self._cli_session.time_s

            snap_after = self._cli_session.public_snapshot()
            c_after = snap_after["carriers"][carrier_clean]
            result_data = {
                "carrier": carrier_clean,
                "format": c_after["format"],
                "from_slot": [timed_receipt.receipt.source_slot[0], timed_receipt.receipt.source_slot[1]],
                "from_port": us.slot_to_port.get(timed_receipt.receipt.source_slot),
                "to_slot": [timed_receipt.receipt.target_slot[0], timed_receipt.receipt.target_slot[1]],
                "to_port": pid,
                "confirmed": c_after["confirmed"],
                "requires_manual_position_confirmation": c_after["requires_manual_position_confirmation"],
                "timed": True,
                "started_s": timed_receipt.started_s,
                "arrived_s": timed_receipt.arrived_s,
                "duration_s": timed_receipt.duration_s,
                "transport_id": timed_receipt.transport_id,
            }
            resp = OperationResponse(
                ok=True,
                operation="move_carrier",
                operation_id=op_id,
                attempt_id=att_id,
                session_id=self.session_id,
                client_request_id=request.client_request_id,
                result=result_data,
                lifecycle=LifecycleFlags(
                    request_received=True,
                    action_started=True,
                    action_effective=True,
                    action_completed=True,
                    receipt_sent=True,
                ),
                sim_time_s=self.sim_time_s,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport_delivered=True,
            )
        except Exception as exc:
            self._cli_session.sync_unified_time_us(self.world.time_us)
            resp = self._error_response(request, op_id, att_id, start_wall, _map_world_exception(exc))

        if cache_key is not None:
            self._timed_request_cache[cache_key] = (canonical_payload, resp)
        return resp

    def _build_cli_tokens(self, request: OperationRequest) -> list[str] | OperationError | None:
        op = request.operation
        params = request.params or {}
        if op in ("open_tray", "close_tray"):
            device = request.target_device or params.get("device") or "reader"
            return ["call", str(device), op]
        if op in ("open_door", "close_door"):
            device = request.target_device or params.get("device") or "kbf"
            return ["call", str(device), op]
        if op == "set_door_fractions":
            device = request.target_device or params.get("device") or "kbf"
            outer = params.get("outer", params.get("outer_open_fraction"))
            glass = params.get("glass", params.get("glass_open_fraction"))
            if outer is None or glass is None:
                return OperationError(
                    code="INVALID_ARGUMENT",
                    message="set_door_fractions requires both 'outer' and 'glass' fractions",
                    http_status=400,
                    retryable=False,
                )
            return ["call", str(device), "set_door_fractions", "--outer", str(outer), "--glass", str(glass)]
        if op == "confirm_carrier_slot":
            carrier = params.get("carrier") or params.get("carrier_id")
            slot = params.get("slot") or params.get("to") or params.get("target_slot")
            if not carrier or not slot:
                return OperationError(
                    code="INVALID_ARGUMENT",
                    message="confirm_carrier_slot requires 'carrier' and 'slot'",
                    http_status=400,
                    retryable=False,
                )
            slot_str = (
                f"{slot[0]}.{slot[1]}"
                if isinstance(slot, (list, tuple)) and len(slot) == 2
                else str(slot)
            )
            return ["call", "world", "confirm_carrier_slot", "--carrier", str(carrier), "--slot", slot_str]
        if op == "read_state":
            target = request.target_device or params.get("device") or "world"
            fields = params.get("fields")
            extra = [str(f) for f in fields] if isinstance(fields, (list, tuple)) else []
            return ["read", str(target), *extra]
        if op == "list_devices":
            return ["list", "--kind", "devices"]
        if op == "list_carriers":
            return ["list", "--kind", "carriers"]
        if op == "list_slots":
            return ["list", "--kind", "slots"]
        if op == "describe_device":
            target = request.target_device or params.get("device") or "world"
            action = params.get("action")
            return ["describe", str(target), *([str(action)] if action else [])]
        return None

    def _execute_via_core(
        self,
        request: OperationRequest,
        tokens: list[str],
        *,
        op_id: str,
        att_id: str,
        start_wall: float,
        use_native_cli_request_id: bool,
    ) -> OperationResponse:
        cmd_tokens = list(tokens)
        # Strictly pass --request-id ONLY when explicitly enabled by the adapter's idempotency policy.
        if use_native_cli_request_id and request.client_request_id:
            cmd_tokens.extend(["--request-id", str(request.client_request_id)])

        caller = request.caller or "scheduler"
        receipt = Core.execute(self._cli_session, cmd_tokens, interface="cli", caller=caller)
        self._cli_session.sync_unified_time_us(self.world.time_us)
        payload = receipt.to_dict()

        if receipt.ok:
            result = payload.get("result", {})
            if not isinstance(result, dict):
                result = {"value": result}
            return OperationResponse(
                ok=True,
                operation=request.operation,
                operation_id=op_id,
                attempt_id=att_id,
                session_id=self.session_id,
                client_request_id=request.client_request_id,
                result=deepcopy(result),
                lifecycle=LifecycleFlags(
                    request_received=True,
                    action_started=True,
                    action_effective=True,
                    action_completed=True,
                    receipt_sent=True,
                ),
                sim_time_s=self.sim_time_s,
                wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
                transport_delivered=True,
            )

        err = _map_cli_error(payload.get("error"))
        return self._error_response(request, op_id, att_id, start_wall, err)

    def _error_response(
        self,
        request: OperationRequest,
        op_id: str,
        att_id: str,
        start_wall: float,
        error: OperationError,
    ) -> OperationResponse:
        return OperationResponse(
            ok=False,
            operation=request.operation,
            operation_id=op_id,
            attempt_id=att_id,
            session_id=self.session_id,
            client_request_id=request.client_request_id,
            error=error,
            lifecycle=LifecycleFlags(request_received=True, receipt_sent=True),
            sim_time_s=self.sim_time_s,
            wall_time_ms=(time.perf_counter() - start_wall) * 1000.0,
            transport_delivered=True,
        )

    def mark_carrier_uncertain(
        self,
        carrier_id: str,
        candidate_slots: Sequence[str],
        *,
        reason: str = "injected_uncertain_state",
    ) -> dict[str, Any]:
        """Transition a carrier into recovery uncertain state via WorldSlotIndex and sync location."""
        with self._cli_session.lock:
            self._require_open()
            if carrier_id not in self.world.carriers:
                raise SlotError(
                    "CarrierMissing",
                    f"Unknown carrier {carrier_id!r}",
                    "use a registered carrier ID",
                )
            us = self._cli_session.unified_session
            resolved: list[SlotKey] = []
            for slot_ref in candidate_slots:
                _, sk = self._resolve_slot_key(slot_ref)
                if sk not in resolved:
                    resolved.append(sk)

            prev = self.slot_index.carrier_record(carrier_id)
            if prev.slot is not None and prev.slot[0] in self.world.devices and prev.slot not in resolved:
                # Preserve CarrierHost physical occupancy lock to uphold LabWorld invariants.
                resolved.insert(0, prev.slot)

            record = self.slot_index.set_recovery_uncertain(carrier_id, resolved, reason=reason)
            carrier = self.world.carriers[carrier_id]
            carrier._set_location(record.projected_location)

            return {
                "carrier": carrier_id,
                "state": record.state,
                "candidate_slots": [us.slot_to_port.get(s, f"{s[0]}.{s[1]}") for s in record.candidate_slots],
                "reason": record.reason,
                "sim_time_s": self.sim_time_s,
            }

    def block_slot(
        self,
        slot: str | Sequence[str],
        *,
        reason: str = "injected_slot_block",
    ) -> dict[str, Any]:
        """Persistently block a free slot in WorldSlotIndex."""
        with self._cli_session.lock:
            self._require_open()
            pid, slot_key = self._resolve_slot_key(slot)
            status = self.slot_index.block_slot(slot_key, reason=reason)
            return {
                "slot": pid,
                "blocked": bool(status.blocked),
                "block_reason": status.block_reason,
                "available": bool(status.available),
            }

    def clear_blocked_slot(self, slot: str | Sequence[str]) -> dict[str, Any]:
        """Clear a persistent slot block through LabWorld host verification."""
        with self._cli_session.lock:
            self._require_open()
            pid, slot_key = self._resolve_slot_key(slot)
            status = self.world.clear_blocked_slot(slot_key)
            return {
                "slot": pid,
                "blocked": bool(status.blocked),
                "block_reason": status.block_reason,
                "available": bool(status.available),
            }

    def advance_time(self, duration_s: float) -> float:
        """Advance UnifiedLabClock and WorldDeadlineScheduler monotonically by duration_s."""
        if isinstance(duration_s, bool) or not isinstance(duration_s, (int, float)) or not isfinite(duration_s) or duration_s < 0.0:
            raise ValueError(f"duration_s must be a finite nonnegative number, got {duration_s!r}")
        with self._cli_session.lock:
            self._require_open()
            target_us = self.world.time_us + to_microseconds(float(duration_s))
            if target_us > MAX_TIME_US:
                raise ValueError("duration_s exceeds representable simulation time")
            self.world.advance_by(float(duration_s))
            self._cli_session.sync_unified_time_us(self.world.time_us)
            self._cli_session.spent["time_s"] = self._cli_session.time_s
            return self.sim_time_s

    def export_native_action_log(self, path: Path | str) -> Path:
        """Write LabDojo's native evaluator JSONL action log to disk."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._cli_session.lock:
            self._cli_session.open_log("cli")
            content = self._cli_session.evaluator_jsonl()
        target.write_text(content, encoding="utf-8")
        return target

    def close(self) -> None:
        """Seal the underlying Session and clean up temporary scenario files."""
        with self._cli_session.lock:
            if self._closed:
                return
            try:
                self._cli_session.close(reason="disconnected", interface="cli")
            finally:
                self._closed = True
                self._tmpdir.cleanup()


__all__ = ["ValidateSession"]
