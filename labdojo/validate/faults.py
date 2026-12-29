"""Deterministic, event-triggered and seeded fault injector for LabDojo Validate.

Supports all 8 canonical fault types with isolated ``random.Random(seed)`` RNG,
per-rule ``FaultTriggerEvidence`` accounting, and full JSON-serializable state
export/restore for service-restart recovery.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from math import isfinite
import random
from typing import Any

from .contract import (
    ALL_FAULT_TYPES,
    FaultRule,
    FaultTriggerEvidence,
    OperationError,
    OperationRequest,
)

PRE_EXECUTION_FAULT_TYPES: frozenset[str] = frozenset((
    "device_busy",
    "position_occupied",
    "device_offline",
    "request_lost",
))

POST_EXECUTION_FAULT_TYPES: frozenset[str] = frozenset((
    "receipt_lost",
    "response_delay",
    "duplicate_request",
    "uncertain_state",
))

_FAULT_ERROR_MAP: dict[str, tuple[str, int, bool, str]] = {
    "device_busy": ("DEVICE_BUSY", 409, True, "Injected transient device_busy fault"),
    "position_occupied": ("POSITION_OCCUPIED", 409, False, "Injected position_occupied fault"),
    "device_offline": ("DEVICE_OFFLINE", 503, True, "Injected device_offline fault"),
    "request_lost": ("REQUEST_LOST", 504, True, "Injected request_lost transport drop"),
    "receipt_lost": ("RECEIPT_LOST", 504, True, "Injected receipt_lost after execution"),
    "response_delay": ("TIMEOUT", 504, True, "Injected response_delay fault"),
    "duplicate_request": ("DUPLICATE_REQUEST", 409, False, "Injected duplicate_request fault"),
    "uncertain_state": ("UNCERTAIN_STATE", 409, False, "Injected uncertain_state fault"),
}


def _normalize_slot_value(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        return f"{raw[0]}.{raw[1]}"
    text = str(raw).strip()
    return text or None


def _extract_request_targets(request: OperationRequest) -> tuple[str, str | None, str | None, str | None]:
    params = request.params or {}
    op = request.operation
    device = request.target_device or (str(params["device"]) if params.get("device") is not None else None)
    slot = _normalize_slot_value(
        params.get("to") if params.get("to") is not None else (
            params.get("target_slot") if params.get("target_slot") is not None else params.get("slot")
        )
    )
    carrier_raw = params.get("carrier") if params.get("carrier") is not None else params.get("carrier_id")
    carrier = str(carrier_raw).strip() if carrier_raw is not None and str(carrier_raw).strip() else None
    return op, device, slot, carrier


def _rule_phase(rule: FaultRule) -> str:
    explicit = rule.params.get("phase") if isinstance(rule.params, Mapping) else None
    if explicit in ("pre", "post"):
        return str(explicit)
    if rule.fault_type in PRE_EXECUTION_FAULT_TYPES:
        return "pre"
    return "post"


def fault_rule_to_error(rule: FaultRule) -> OperationError:
    """Build a structured OperationError representing an injected FaultRule."""
    code, http_status, retryable, default_msg = _FAULT_ERROR_MAP[rule.fault_type]
    message = str(rule.params.get("message", default_msg))
    return OperationError(
        code=code,
        message=message,
        http_status=http_status,
        retryable=retryable,
        details={
            "fault_id": rule.fault_id,
            "fault_type": rule.fault_type,
            "params": deepcopy(rule.params),
        },
    )


class DeterministicFaultInjector:
    """Deterministic fault injector implementing FaultInjectorProtocol."""

    def __init__(
        self,
        rules: Sequence[FaultRule] = (),
        *,
        seed: int | str = 0,
    ) -> None:
        if isinstance(seed, bool) or not isinstance(seed, (int, str)):
            raise ValueError(f"seed must be int or str, got {type(seed).__name__}")
        validated: list[FaultRule] = []
        seen_ids: set[str] = set()
        for rule in rules:
            if not isinstance(rule, FaultRule):
                raise TypeError(f"Expected FaultRule, got {type(rule).__name__}")
            if not rule.fault_id or rule.fault_id != rule.fault_id.strip():
                raise ValueError(f"Invalid fault_id: {rule.fault_id!r}")
            if rule.fault_id in seen_ids:
                raise ValueError(f"Duplicate fault_id: {rule.fault_id!r}")
            if rule.fault_type not in ALL_FAULT_TYPES:
                raise ValueError(f"Unsupported fault_type: {rule.fault_type!r}")
            if rule.max_triggers < 0:
                raise ValueError(f"max_triggers must be >= 0 for {rule.fault_id!r}")
            if rule.trigger_on_call is not None and rule.trigger_on_call < 1:
                raise ValueError(f"trigger_on_call must be >= 1 for {rule.fault_id!r}")
            if rule.trigger_at_sim_time_s is not None and (
                not isfinite(rule.trigger_at_sim_time_s) or rule.trigger_at_sim_time_s < 0.0
            ):
                raise ValueError(f"trigger_at_sim_time_s must be finite and >= 0 for {rule.fault_id!r}")
            if rule.probability is not None and (
                not isfinite(rule.probability) or not (0.0 <= rule.probability <= 1.0)
            ):
                raise ValueError(f"probability must be in [0.0, 1.0] for {rule.fault_id!r}")
            seen_ids.add(rule.fault_id)
            validated.append(rule)

        self._rules: tuple[FaultRule, ...] = tuple(validated)
        self._rules_by_id: dict[str, FaultRule] = {r.fault_id: r for r in self._rules}
        self._seed: int | str = seed
        self._rng: random.Random = random.Random(seed)

        self._call_counts: dict[str, int] = {r.fault_id: 0 for r in self._rules}
        self._matched_counts: dict[str, int] = {r.fault_id: 0 for r in self._rules}
        self._triggered_counts: dict[str, int] = {r.fault_id: 0 for r in self._rules}
        self._trigger_event_seqs: dict[str, list[int]] = {r.fault_id: [] for r in self._rules}
        self._trigger_sim_times_s: dict[str, list[float]] = {r.fault_id: [] for r in self._rules}

    @property
    def seed(self) -> int | str:
        return self._seed

    @property
    def rules(self) -> tuple[FaultRule, ...]:
        return self._rules

    def _matches_target(self, rule: FaultRule, request: OperationRequest) -> bool:
        op, device, slot, carrier = _extract_request_targets(request)
        if rule.target_op is not None and op != rule.target_op:
            return False
        if rule.target_slot is not None and slot != rule.target_slot:
            return False
        if rule.target_carrier is not None and carrier != rule.target_carrier:
            return False
        if rule.target_device is not None:
            slot_owner = slot.split(".", 1)[0] if (slot and "." in slot) else None
            if device != rule.target_device and not (
                device in (None, "world") and slot_owner == rule.target_device
            ):
                return False
        return True

    def _match_phase(
        self,
        phase: str,
        request: OperationRequest,
        *,
        sim_time_s: float,
    ) -> FaultRule | None:
        if isinstance(sim_time_s, bool) or not isinstance(sim_time_s, (int, float)) or not isfinite(sim_time_s):
            raise ValueError(f"sim_time_s must be a finite number, got {sim_time_s!r}")

        for rule in self._rules:
            if _rule_phase(rule) != phase:
                continue
            fid = rule.fault_id
            if rule.max_triggers <= 0 or self._matched_counts[fid] >= rule.max_triggers:
                continue
            if not self._matches_target(rule, request):
                continue
            if rule.trigger_at_sim_time_s is not None and (float(sim_time_s) + 1e-12) < rule.trigger_at_sim_time_s:
                continue

            self._call_counts[fid] += 1
            call_num = self._call_counts[fid]

            if rule.trigger_on_call is not None:
                if call_num < rule.trigger_on_call:
                    continue
                if rule.max_triggers == 1 and rule.probability is None and call_num != rule.trigger_on_call:
                    continue

            if rule.probability is not None:
                draw = self._rng.random()
                if draw >= rule.probability:
                    continue

            self._matched_counts[fid] += 1
            return rule

        return None

    def match_pre_execution(
        self,
        request: OperationRequest,
        *,
        sim_time_s: float,
    ) -> FaultRule | None:
        """Evaluate pre-execution fault rules against an incoming OperationRequest."""
        return self._match_phase("pre", request, sim_time_s=sim_time_s)

    def match_post_execution(
        self,
        request: OperationRequest,
        *,
        sim_time_s: float,
    ) -> FaultRule | None:
        """Evaluate post-execution fault rules after an operation starts or takes effect."""
        return self._match_phase("post", request, sim_time_s=sim_time_s)

    def mark_triggered(self, fault_id: str, *, event_seq: int, sim_time_s: float) -> None:
        """Record observed trigger evidence for a fired fault rule."""
        if fault_id not in self._rules_by_id:
            raise KeyError(f"Unknown fault_id: {fault_id!r}")
        if isinstance(event_seq, bool) or not isinstance(event_seq, int) or event_seq < 0:
            raise ValueError(f"event_seq must be a nonnegative int, got {event_seq!r}")
        if isinstance(sim_time_s, bool) or not isinstance(sim_time_s, (int, float)) or not isfinite(sim_time_s):
            raise ValueError(f"sim_time_s must be finite, got {sim_time_s!r}")

        self._triggered_counts[fault_id] += 1
        if self._matched_counts[fault_id] < self._triggered_counts[fault_id]:
            self._matched_counts[fault_id] = self._triggered_counts[fault_id]
        self._trigger_event_seqs[fault_id].append(int(event_seq))
        self._trigger_sim_times_s[fault_id].append(float(sim_time_s))

    def evidence(self) -> tuple[FaultTriggerEvidence, ...]:
        """Return ordered FaultTriggerEvidence for every configured rule."""
        return tuple(
            FaultTriggerEvidence(
                fault_id=rule.fault_id,
                fault_type=rule.fault_type,
                required=rule.required,
                triggered_count=self._triggered_counts[rule.fault_id],
                trigger_event_seqs=tuple(self._trigger_event_seqs[rule.fault_id]),
                trigger_sim_times_s=tuple(self._trigger_sim_times_s[rule.fault_id]),
            )
            for rule in self._rules
        )

    def export_state(self) -> dict[str, Any]:
        """Export full JSON-serializable injector state for restart recovery."""
        rng_version, rng_internal, rng_gauss = self._rng.getstate()
        return {
            "seed": self._seed,
            "rng_state": [int(rng_version), [int(x) for x in rng_internal], rng_gauss],
            "rule_ids": [r.fault_id for r in self._rules],
            "call_counts": dict(self._call_counts),
            "matched_counts": dict(self._matched_counts),
            "triggered_counts": dict(self._triggered_counts),
            "trigger_event_seqs": {k: list(v) for k, v in self._trigger_event_seqs.items()},
            "trigger_sim_times_s": {k: list(v) for k, v in self._trigger_sim_times_s.items()},
        }

    def restore_state(self, state: Mapping[str, Any]) -> None:
        """Restore injector counters, trigger evidence, and isolated RNG state."""
        if not isinstance(state, Mapping):
            raise TypeError("state must be a mapping")
        expected_ids = [r.fault_id for r in self._rules]
        state_ids = list(state.get("rule_ids", expected_ids))
        if state_ids != expected_ids:
            raise ValueError(
                f"FaultInjector state rule_ids mismatch: expected {expected_ids!r}, got {state_ids!r}"
            )
        rng_raw = state.get("rng_state")
        if not isinstance(rng_raw, (list, tuple)) or len(rng_raw) != 3:
            raise ValueError("Invalid rng_state in fault injector snapshot")
        rng_version = int(rng_raw[0])
        rng_internal = tuple(int(x) for x in rng_raw[1])
        rng_gauss = rng_raw[2]

        restored_rng = random.Random(state.get("seed", self._seed))
        restored_rng.setstate((rng_version, rng_internal, rng_gauss))

        call_counts = state.get("call_counts", {})
        matched_counts = state.get("matched_counts", {})
        triggered_counts = state.get("triggered_counts", {})
        trigger_seqs = state.get("trigger_event_seqs", {})
        trigger_times = state.get("trigger_sim_times_s", {})

        new_call: dict[str, int] = {}
        new_matched: dict[str, int] = {}
        new_triggered: dict[str, int] = {}
        new_seqs: dict[str, list[int]] = {}
        new_times: dict[str, list[float]] = {}
        for fid in expected_ids:
            new_call[fid] = int(call_counts.get(fid, 0))
            new_matched[fid] = int(matched_counts.get(fid, 0))
            new_triggered[fid] = int(triggered_counts.get(fid, 0))
            new_seqs[fid] = [int(x) for x in trigger_seqs.get(fid, ())]
            new_times[fid] = [float(x) for x in trigger_times.get(fid, ())]

        self._seed = state.get("seed", self._seed)
        self._rng = restored_rng
        self._call_counts = new_call
        self._matched_counts = new_matched
        self._triggered_counts = new_triggered
        self._trigger_event_seqs = new_seqs
        self._trigger_sim_times_s = new_times


__all__ = [
    "DeterministicFaultInjector",
    "POST_EXECUTION_FAULT_TYPES",
    "PRE_EXECUTION_FAULT_TYPES",
    "fault_rule_to_error",
]
