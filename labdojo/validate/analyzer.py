"""Behavioral divergence analyzer for comparing baseline and candidate event streams."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .contract import DivergencePoint, ValidationEvent
from .events import redact_payload

_IGNORED_WRAPPER_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "session_started",
        "session_closed",
        "run_started",
        "run_finished",
        "artifact_written",
    }
)

_SEMANTIC_PARAM_KEYS: tuple[str, ...] = (
    "from_slot",
    "source_slot",
    "to_slot",
    "target_slot",
    "destination",
    "destination_slot",
    "slot_id",
    "slot",
    "carrier_id",
    "carrier",
    "fractions",
    "door_fractions",
    "duration_s",
    "force",
    "overwrite",
)


@dataclass(frozen=True)
class CanonicalDecisionStep:
    """Normalized decision step extracted from one or more correlated ValidationEvents."""

    step_index: int
    event_seq: int
    sim_time_s: float
    event_type: str
    operation: str | None
    device_id: str | None
    carrier_id: str | None
    target_slot: str | None
    semantic_params: dict[str, Any]
    accepted: bool | None
    effective: bool | None
    delivered: bool | None
    client_confirmed: bool | None
    fault_type: str | None
    error_code: str | None
    snapshot: dict[str, Any]


def _extract_semantic_params(payload: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    sources: list[Mapping[str, Any]] = [payload]
    nested = payload.get("params")
    if isinstance(nested, Mapping):
        sources.append(nested)
    for src in sources:
        for key in _SEMANTIC_PARAM_KEYS:
            if key in src and src[key] is not None and key not in out:
                val = src[key]
                out[key] = round(val, 6) if isinstance(val, float) else val
    return out


def _extract_target_slot(payload: Mapping[str, Any]) -> str | None:
    params = _extract_semantic_params(payload)
    for key in ("to_slot", "target_slot", "destination", "destination_slot", "slot_id", "slot"):
        val = params.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _extract_carrier_id(event: ValidationEvent) -> str | None:
    if event.carrier_id:
        return event.carrier_id
    params = _extract_semantic_params(event.payload)
    for key in ("carrier_id", "carrier"):
        val = params.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _merge_bool_flag(current: bool | None, incoming: bool | None) -> bool | None:
    if incoming is None:
        return current
    if current is None:
        return incoming
    # If an earlier sub-event had False and a later sub-event reached True, keep True;
    # for delivered, an explicit False on a later receipt_lost event overrides earlier None/True.
    return incoming


def _build_snapshot(
    *,
    event: ValidationEvent,
    operation: str | None,
    device_id: str | None,
    carrier_id: str | None,
    target_slot: str | None,
    semantic_params: Mapping[str, Any],
    accepted: bool | None,
    effective: bool | None,
    delivered: bool | None,
    client_confirmed: bool | None,
    fault_type: str | None,
    error_code: str | None,
) -> dict[str, Any]:
    return {
        "event_seq": event.event_seq,
        "sim_time_s": round(float(event.sim_time_s), 6),
        "event_type": event.event_type,
        "caller": event.caller,
        "transport": event.transport,
        "operation": operation,
        "operation_id": event.operation_id,
        "attempt_id": event.attempt_id,
        "device_id": device_id,
        "carrier_id": carrier_id,
        "target_slot": target_slot,
        "semantic_params": dict(semantic_params),
        "accepted": accepted,
        "effective": effective,
        "delivered": delivered,
        "client_confirmed": client_confirmed,
        "fault_type": fault_type,
        "error_code": error_code,
        "payload": redact_payload(event.payload),
    }


def extract_decision_steps(events: Sequence[ValidationEvent]) -> tuple[CanonicalDecisionStep, ...]:
    """Extract ordered canonical decision steps from a raw ValidationEvent stream.

    Harness wrapper events without operational semantics are filtered out.
    Multiple sub-events sharing the exact same non-None ``attempt_id`` are folded
    into a single canonical decision step so single-event and multi-event traces
    align deterministically.
    """
    grouped: list[list[ValidationEvent]] = []
    attempt_group_idx: dict[str, int] = {}

    for ev in events:
        if (
            ev.event_type in _IGNORED_WRAPPER_EVENT_TYPES
            and ev.operation is None
            and ev.fault_type is None
            and ev.error_code is None
        ):
            continue

        if ev.attempt_id is not None and ev.attempt_id in attempt_group_idx:
            grouped[attempt_group_idx[ev.attempt_id]].append(ev)
        else:
            if ev.attempt_id is not None:
                attempt_group_idx[ev.attempt_id] = len(grouped)
            grouped.append([ev])

    steps: list[CanonicalDecisionStep] = []
    for idx, bucket in enumerate(grouped, start=1):
        first = bucket[0]
        last = bucket[-1]
        operation: str | None = None
        device_id: str | None = None
        carrier_id: str | None = None
        target_slot: str | None = None
        semantic_params: dict[str, Any] = {}
        accepted: bool | None = None
        effective: bool | None = None
        delivered: bool | None = None
        client_confirmed: bool | None = None
        fault_type: str | None = None
        error_code: str | None = None
        event_type = last.event_type

        for ev in bucket:
            if ev.operation is not None and operation is None:
                operation = ev.operation
            if ev.device_id is not None and device_id is None:
                device_id = ev.device_id
            ev_carrier = _extract_carrier_id(ev)
            if ev_carrier is not None and carrier_id is None:
                carrier_id = ev_carrier
            ev_slot = _extract_target_slot(ev.payload)
            if ev_slot is not None and target_slot is None:
                target_slot = ev_slot
            for k, v in _extract_semantic_params(ev.payload).items():
                semantic_params.setdefault(k, v)
            accepted = _merge_bool_flag(accepted, ev.accepted)
            effective = _merge_bool_flag(effective, ev.effective)
            delivered = _merge_bool_flag(delivered, ev.delivered)
            client_confirmed = _merge_bool_flag(client_confirmed, ev.client_confirmed)
            if ev.fault_type is not None:
                fault_type = ev.fault_type
            if ev.error_code is not None:
                error_code = ev.error_code
            event_type = ev.event_type

        snapshot = _build_snapshot(
            event=first,
            operation=operation,
            device_id=device_id,
            carrier_id=carrier_id,
            target_slot=target_slot,
            semantic_params=semantic_params,
            accepted=accepted,
            effective=effective,
            delivered=delivered,
            client_confirmed=client_confirmed,
            fault_type=fault_type,
            error_code=error_code,
        )
        steps.append(
            CanonicalDecisionStep(
                step_index=idx,
                event_seq=first.event_seq,
                sim_time_s=round(float(first.sim_time_s), 6),
                event_type=event_type,
                operation=operation,
                device_id=device_id,
                carrier_id=carrier_id,
                target_slot=target_slot,
                semantic_params=semantic_params,
                accepted=accepted,
                effective=effective,
                delivered=delivered,
                client_confirmed=client_confirmed,
                fault_type=fault_type,
                error_code=error_code,
                snapshot=snapshot,
            )
        )

    return tuple(steps)


def _describe_step(step: CanonicalDecisionStep) -> str:
    label = step.operation or step.event_type
    parts: list[str] = [label]
    if step.carrier_id:
        parts.append(f"carrier={step.carrier_id}")
    if step.device_id:
        parts.append(f"device={step.device_id}")
    if step.target_slot:
        parts.append(f"target={step.target_slot}")
    if step.error_code:
        parts.append(f"error={step.error_code}")
    if step.fault_type:
        parts.append(f"fault={step.fault_type}")
    return f"{parts[0]} ({', '.join(parts[1:])})" if len(parts) > 1 else parts[0]


class BehaviorAnalyzer:
    """Precise first behavioral divergence locator implementing BehaviorAnalyzerProtocol."""

    def extract_steps(self, events: Sequence[ValidationEvent]) -> tuple[CanonicalDecisionStep, ...]:
        return extract_decision_steps(events)

    def find_first_divergence(
        self,
        *,
        case_id: str,
        baseline_events: Sequence[ValidationEvent],
        candidate_events: Sequence[ValidationEvent],
    ) -> DivergencePoint | None:
        base_steps = extract_decision_steps(baseline_events)
        cand_steps = extract_decision_steps(candidate_events)

        min_len = min(len(base_steps), len(cand_steps))
        for idx in range(min_len):
            b = base_steps[idx]
            c = cand_steps[idx]
            diff = self._compare_steps(case_id=case_id, baseline=b, candidate=c)
            if diff is not None:
                return diff

        if len(base_steps) == len(cand_steps):
            return None

        step_index = min_len + 1
        if len(cand_steps) > len(base_steps):
            extra_c = cand_steps[min_len]
            reason = (
                f"第 {step_index} 步候选版本多出额外决策 (Step {step_index} extra_candidate_step): "
                f"baseline 已结束, candidate 继续执行 {_describe_step(extra_c)}。"
            )
            return DivergencePoint(
                case_id=case_id,
                step_index=step_index,
                sim_time_s=extra_c.sim_time_s,
                divergence_kind="extra_candidate_step",
                reason=reason,
                baseline_event=None,
                candidate_event=dict(extra_c.snapshot),
            )

        missing_b = base_steps[min_len]
        reason = (
            f"第 {step_index} 步候选版本提前终止 (Step {step_index} missing_candidate_step): "
            f"baseline 继续执行 {_describe_step(missing_b)}, candidate 未执行后续步骤。"
        )
        return DivergencePoint(
            case_id=case_id,
            step_index=step_index,
            sim_time_s=missing_b.sim_time_s,
            divergence_kind="missing_candidate_step",
            reason=reason,
            baseline_event=dict(missing_b.snapshot),
            candidate_event=None,
        )

    def _compare_steps(
        self,
        *,
        case_id: str,
        baseline: CanonicalDecisionStep,
        candidate: CanonicalDecisionStep,
    ) -> DivergencePoint | None:
        step_index = baseline.step_index
        sim_time_s = candidate.sim_time_s if candidate.sim_time_s is not None else baseline.sim_time_s

        base_action = baseline.operation or baseline.event_type
        cand_action = candidate.operation or candidate.event_type
        if base_action != cand_action:
            reason = (
                f"第 {step_index} 步操作分歧 (Step {step_index} operation_mismatch): "
                f"baseline 执行 {_describe_step(baseline)}, candidate 改为执行 {_describe_step(candidate)}。"
            )
            return DivergencePoint(
                case_id=case_id,
                step_index=step_index,
                sim_time_s=sim_time_s,
                divergence_kind="operation_mismatch",
                reason=reason,
                baseline_event=dict(baseline.snapshot),
                candidate_event=dict(candidate.snapshot),
            )

        if baseline.carrier_id != candidate.carrier_id:
            reason = (
                f"第 {step_index} 步载具目标分歧 (Step {step_index} carrier_mismatch): "
                f"baseline 操作载具 {baseline.carrier_id}, candidate 操作载具 {candidate.carrier_id}。"
            )
            return DivergencePoint(
                case_id=case_id,
                step_index=step_index,
                sim_time_s=sim_time_s,
                divergence_kind="carrier_mismatch",
                reason=reason,
                baseline_event=dict(baseline.snapshot),
                candidate_event=dict(candidate.snapshot),
            )

        if baseline.device_id != candidate.device_id:
            reason = (
                f"第 {step_index} 步目标设备分歧 (Step {step_index} target_device_mismatch): "
                f"baseline 调用设备 {baseline.device_id}, candidate 调用设备 {candidate.device_id}。"
            )
            return DivergencePoint(
                case_id=case_id,
                step_index=step_index,
                sim_time_s=sim_time_s,
                divergence_kind="target_device_mismatch",
                reason=reason,
                baseline_event=dict(baseline.snapshot),
                candidate_event=dict(candidate.snapshot),
            )

        if baseline.target_slot != candidate.target_slot or baseline.semantic_params != candidate.semantic_params:
            reason = (
                f"第 {step_index} 步参数分歧 (Step {step_index} parameter_mismatch): "
                f"baseline 为 {_describe_step(baseline)} (params={baseline.semantic_params}), "
                f"candidate 为 {_describe_step(candidate)} (params={candidate.semantic_params})。"
            )
            return DivergencePoint(
                case_id=case_id,
                step_index=step_index,
                sim_time_s=sim_time_s,
                divergence_kind="parameter_mismatch",
                reason=reason,
                baseline_event=dict(baseline.snapshot),
                candidate_event=dict(candidate.snapshot),
            )

        base_lifecycle = (
            baseline.accepted,
            baseline.effective,
            baseline.delivered,
            baseline.client_confirmed,
        )
        cand_lifecycle = (
            candidate.accepted,
            candidate.effective,
            candidate.delivered,
            candidate.client_confirmed,
        )
        if base_lifecycle != cand_lifecycle:
            reason = (
                f"第 {step_index} 步生命周期结果分歧 (Step {step_index} lifecycle_outcome_mismatch): "
                f"baseline (accepted={baseline.accepted}, effective={baseline.effective}, "
                f"delivered={baseline.delivered}, confirmed={baseline.client_confirmed}), "
                f"candidate (accepted={candidate.accepted}, effective={candidate.effective}, "
                f"delivered={candidate.delivered}, confirmed={candidate.client_confirmed})。"
            )
            return DivergencePoint(
                case_id=case_id,
                step_index=step_index,
                sim_time_s=sim_time_s,
                divergence_kind="lifecycle_outcome_mismatch",
                reason=reason,
                baseline_event=dict(baseline.snapshot),
                candidate_event=dict(candidate.snapshot),
            )

        if baseline.error_code != candidate.error_code:
            reason = (
                f"第 {step_index} 步错误码分歧 (Step {step_index} error_code_mismatch): "
                f"baseline error_code={baseline.error_code}, candidate error_code={candidate.error_code}。"
            )
            return DivergencePoint(
                case_id=case_id,
                step_index=step_index,
                sim_time_s=sim_time_s,
                divergence_kind="error_code_mismatch",
                reason=reason,
                baseline_event=dict(baseline.snapshot),
                candidate_event=dict(candidate.snapshot),
            )

        if baseline.fault_type != candidate.fault_type:
            reason = (
                f"第 {step_index} 步故障上下文分歧 (Step {step_index} fault_context_mismatch): "
                f"baseline fault_type={baseline.fault_type}, candidate fault_type={candidate.fault_type}。"
            )
            return DivergencePoint(
                case_id=case_id,
                step_index=step_index,
                sim_time_s=sim_time_s,
                divergence_kind="fault_context_mismatch",
                reason=reason,
                baseline_event=dict(baseline.snapshot),
                candidate_event=dict(candidate.snapshot),
            )

        return None


__all__ = [
    "BehaviorAnalyzer",
    "CanonicalDecisionStep",
    "extract_decision_steps",
]
