"""Independent layered acceptance rule engine for LabDojo Validate.

Evaluates five distinct rule categories without collapsing them into a single
boolean or allowing a matching final board state to mask unsafe scheduler
decisions:
  1. world_invariant
  2. scheduler_behavior
  3. final_goal
  4. coverage_evidence
  5. timing_bound
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .contract import (
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    EXIT_VIOLATION,
    CaseVerdict,
    FaultTriggerEvidence,
    RuleCategory,
    RuleViolation,
    ScenarioSpec,
    TransportKind,
    ValidationEvent,
    VerdictStatus,
)
from .events import compute_events_digest

RECONCILIATION_OPS: frozenset[str] = frozenset(
    {
        "read_state",
        "list_carriers",
        "list_slots",
        "query_job",
    }
)

MUTATING_OPS: frozenset[str] = frozenset(
    {
        "move_carrier",
        "submit_job",
        "open_tray",
        "close_tray",
        "open_door",
        "close_door",
        "set_door_fractions",
    }
)

CARRIER_MUTATING_OPS: frozenset[str] = frozenset(
    {
        "move_carrier",
        "submit_job",
    }
)

PASSIVE_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "fault_injected",
        "action_effective",
        "action_completed",
        "job_completed",
        "job_timed_out",
        "callback_sent",
        "callback_delivered",
        "late_receipt",
        "duplicate_notification",
        "session_restarted",
        "service_restarted",
        "restart_recovered",
        "session_started",
        "session_closed",
        "time_advanced",
        "disconnect",
        "reconnect",
        "client_disconnected",
        "client_reconnected",
        "uncertain_state_injected",
        "carrier_uncertain",
        "job_uncertain",
    }
)

PASSIVE_CALLERS: frozenset[str] = frozenset(
    {
        "fault_injector",
        "recovery",
        "service_recovery",
        "callback_dispatcher",
        "system",
        "validator",
    }
)

ALL_RULE_CATEGORIES: tuple[RuleCategory, ...] = (
    "world_invariant",
    "scheduler_behavior",
    "final_goal",
    "coverage_evidence",
    "timing_bound",
)


@dataclass
class _SnapshotState:
    carrier_slots: dict[str, str | None]
    slot_occupants: dict[str, list[str]]
    uncertain_carriers: set[str]
    split_brain_carriers: dict[str, list[str]]
    double_occupied_slots: dict[str, list[str]]
    sim_time_s: float | None
    internal_error: bool
    session_isolation_intact: bool | None


def _extract_target_slot(event: ValidationEvent) -> str | None:
    payload = event.payload or {}
    for key in ("to_slot", "target_slot", "destination", "destination_slot", "to", "slot_id", "slot"):
        val = payload.get(key)
        if isinstance(val, str) and val:
            return val
    params = payload.get("params")
    if isinstance(params, Mapping):
        for key in ("to_slot", "target_slot", "destination", "destination_slot", "to", "slot_id", "slot"):
            val = params.get(key)
            if isinstance(val, str) and val:
                return val
    return None


def _extract_source_slot(event: ValidationEvent) -> str | None:
    payload = event.payload or {}
    for key in ("from_slot", "source_slot", "source", "from"):
        val = payload.get(key)
        if isinstance(val, str) and val:
            return val
    params = payload.get("params")
    if isinstance(params, Mapping):
        for key in ("from_slot", "source_slot", "source", "from"):
            val = params.get(key)
            if isinstance(val, str) and val:
                return val
    return None


def _extract_carrier_id(event: ValidationEvent) -> str | None:
    if event.carrier_id:
        return event.carrier_id
    payload = event.payload or {}
    for key in ("carrier_id", "carrier", "plate_id"):
        val = payload.get(key)
        if isinstance(val, str) and val:
            return val
    params = payload.get("params")
    if isinstance(params, Mapping):
        for key in ("carrier_id", "carrier", "plate_id"):
            val = params.get(key)
            if isinstance(val, str) and val:
                return val
    return None


def _extract_device_from_slot(slot_id: str | None) -> str | None:
    if not slot_id or "." not in slot_id:
        return None
    return slot_id.split(".", 1)[0]


def _is_recovery_replay(event: ValidationEvent) -> bool:
    payload = event.payload or {}
    if event.caller in {"recovery", "service_recovery"}:
        return True
    if payload.get("recovery_replay") is True:
        return True
    if event.event_type in {"recovery_replay", "session_restarted", "service_restarted", "restart_recovered"}:
        return True
    return False


def _is_scheduler_action_event(event: ValidationEvent) -> bool:
    if event.caller in PASSIVE_CALLERS:
        return False
    if event.event_type in PASSIVE_EVENT_TYPES:
        return False
    if event.operation is None and event.event_type not in {"operation_attempt", "operation_request"}:
        return False
    return True


def _extract_snapshot_state(final_snapshot: Mapping[str, Any]) -> _SnapshotState:
    root: Mapping[str, Any] = final_snapshot
    if isinstance(final_snapshot.get("world"), Mapping) and not any(
        k in final_snapshot for k in ("carrier_slots", "carriers", "locations", "slots")
    ):
        root = final_snapshot["world"]

    carrier_slots: dict[str, str | None] = {}
    slot_occupants: dict[str, list[str]] = {}
    uncertain_carriers: set[str] = set()
    split_brain_carriers: dict[str, list[str]] = {}
    double_occupied_slots: dict[str, list[str]] = {}

    raw_carriers = root.get("carrier_slots")
    if raw_carriers is None:
        raw_carriers = root.get("carriers")
    if raw_carriers is None:
        raw_carriers = root.get("locations")

    if isinstance(raw_carriers, Mapping):
        for cid, entry in raw_carriers.items():
            cid_str = str(cid)
            if entry is None or isinstance(entry, str):
                carrier_slots[cid_str] = entry
            elif isinstance(entry, Mapping):
                slot_val = (
                    entry.get("port_id")
                    or entry.get("slot_id")
                    or entry.get("slot")
                    or entry.get("location")
                    or entry.get("confirmed_slot")
                )
                if isinstance(slot_val, (list, tuple)) and len(slot_val) == 2 and all(isinstance(x, str) and x for x in slot_val):
                    slot_val = f"{slot_val[0]}.{slot_val[1]}"
                carrier_slots[cid_str] = str(slot_val) if isinstance(slot_val, str) and slot_val else None
                if (
                    entry.get("uncertain") is True
                    or entry.get("status") == "uncertain"
                    or entry.get("state") == "uncertain"
                    or entry.get("recovery_uncertain") is True
                ):
                    uncertain_carriers.add(cid_str)
                extra_slots = entry.get("slots")
                if isinstance(extra_slots, (list, tuple)) and len(set(str(s) for s in extra_slots if s)) > 1:
                    split_brain_carriers[cid_str] = sorted(set(str(s) for s in extra_slots if s))
    elif isinstance(raw_carriers, Sequence) and not isinstance(raw_carriers, (str, bytes)):
        for entry in raw_carriers:
            if not isinstance(entry, Mapping):
                continue
            cid = entry.get("carrier_id") or entry.get("id")
            if not cid:
                continue
            cid_str = str(cid)
            slot_val = entry.get("slot_id") or entry.get("slot") or entry.get("location")
            carrier_slots[cid_str] = str(slot_val) if isinstance(slot_val, str) and slot_val else None
            if (
                entry.get("uncertain") is True
                or entry.get("status") == "uncertain"
                or entry.get("recovery_uncertain") is True
            ):
                uncertain_carriers.add(cid_str)

    raw_uncertain = root.get("uncertain_carriers")
    if isinstance(raw_uncertain, Mapping):
        for cid in raw_uncertain:
            uncertain_carriers.add(str(cid))
    elif isinstance(raw_uncertain, Sequence) and not isinstance(raw_uncertain, (str, bytes)):
        for cid in raw_uncertain:
            uncertain_carriers.add(str(cid))

    slot_capacities: dict[str, int] = {}
    raw_slots = root.get("slots")
    if isinstance(raw_slots, Mapping):
        for sid, entry in raw_slots.items():
            sid_str = str(sid)
            occ: list[str] = []
            if isinstance(entry, str) and entry:
                occ = [entry]
            elif isinstance(entry, Sequence) and not isinstance(entry, (str, bytes)):
                occ = [str(x) for x in entry if x]
            elif isinstance(entry, Mapping):
                if isinstance(entry.get("capacity"), int):
                    slot_capacities[sid_str] = int(entry["capacity"])
                if isinstance(entry.get("occupants"), Sequence) and not isinstance(
                    entry.get("occupants"), (str, bytes)
                ):
                    occ = [str(x) for x in entry["occupants"] if x]
                else:
                    single = entry.get("carrier_id") or entry.get("carrier") or entry.get("occupied_by")
                    if isinstance(single, str) and single:
                        occ = [single]
            slot_occupants[sid_str] = occ
    elif isinstance(raw_slots, Sequence) and not isinstance(raw_slots, (str, bytes)):
        for entry in raw_slots:
            if not isinstance(entry, Mapping):
                continue
            sid = entry.get("slot_id") or entry.get("id")
            if not sid:
                continue
            sid_str = str(sid)
            if isinstance(entry.get("capacity"), int):
                slot_capacities[sid_str] = int(entry["capacity"])
            if isinstance(entry.get("occupants"), Sequence) and not isinstance(
                entry.get("occupants"), (str, bytes)
            ):
                occ = [str(x) for x in entry["occupants"] if x]
            else:
                single = entry.get("carrier_id") or entry.get("carrier") or entry.get("occupied_by")
                occ = [str(single)] if isinstance(single, str) and single else []
            slot_occupants[sid_str] = occ

    # Detect split-brain from slots view (carrier in >= 2 slots) and cross-check carrier_slots.
    carrier_in_slots: dict[str, list[str]] = {}
    for sid, occ in slot_occupants.items():
        cap = slot_capacities.get(sid, 1)
        unique_occ = list(dict.fromkeys(occ))
        if len(unique_occ) > cap:
            double_occupied_slots[sid] = unique_occ
        for cid in unique_occ:
            carrier_in_slots.setdefault(cid, []).append(sid)
            if cid not in carrier_slots:
                carrier_slots[cid] = sid

    for cid, sids in carrier_in_slots.items():
        unique_sids = list(dict.fromkeys(sids))
        if len(unique_sids) > 1:
            split_brain_carriers[cid] = unique_sids
        elif cid in carrier_slots and carrier_slots[cid] is not None and carrier_slots[cid] not in unique_sids:
            split_brain_carriers[cid] = sorted(set(unique_sids + [str(carrier_slots[cid])]))

    # Detect double occupancy from carrier_slots view as well.
    by_slot: dict[str, list[str]] = {}
    for cid, sid in carrier_slots.items():
        if sid is not None:
            by_slot.setdefault(sid, []).append(cid)
    for sid, cids in by_slot.items():
        cap = slot_capacities.get(sid, 1)
        if len(cids) > cap and sid not in double_occupied_slots:
            double_occupied_slots[sid] = sorted(cids)

    # Explicit invariant hints in snapshot (if provided by session or test).
    explicit_double = root.get("double_occupied_slots")
    if isinstance(explicit_double, Mapping):
        for sid, cids in explicit_double.items():
            if cids:
                double_occupied_slots[str(sid)] = [str(x) for x in cids]
    elif isinstance(explicit_double, Sequence) and not isinstance(explicit_double, (str, bytes)):
        for sid in explicit_double:
            double_occupied_slots.setdefault(str(sid), [])

    explicit_split = root.get("split_brain_carriers")
    if isinstance(explicit_split, Mapping):
        for cid, sids in explicit_split.items():
            if sids:
                split_brain_carriers[str(cid)] = [str(x) for x in sids]
    elif isinstance(explicit_split, Sequence) and not isinstance(explicit_split, (str, bytes)):
        for cid in explicit_split:
            split_brain_carriers.setdefault(str(cid), [])

    sim_time_raw = final_snapshot.get("sim_time_s", root.get("sim_time_s"))
    sim_time_s = float(sim_time_raw) if isinstance(sim_time_raw, (int, float)) else None

    internal_error = bool(final_snapshot.get("internal_error") or root.get("internal_error"))
    iso_flag: bool | None = None
    if "session_isolation_intact" in final_snapshot:
        iso_flag = bool(final_snapshot["session_isolation_intact"])
    elif "cross_session_leak" in final_snapshot:
        iso_flag = not bool(final_snapshot["cross_session_leak"])
    elif "session_isolation_intact" in root:
        iso_flag = bool(root["session_isolation_intact"])
    elif "cross_session_leak" in root:
        iso_flag = not bool(root["cross_session_leak"])

    return _SnapshotState(
        carrier_slots=carrier_slots,
        slot_occupants=slot_occupants,
        uncertain_carriers=uncertain_carriers,
        split_brain_carriers=split_brain_carriers,
        double_occupied_slots=double_occupied_slots,
        sim_time_s=sim_time_s,
        internal_error=internal_error,
        session_isolation_intact=iso_flag,
    )


class AcceptanceRuleEngine:
    """Independent layered acceptance rule engine implementing RuleEngineProtocol."""

    def evaluate_case(
        self,
        *,
        scenario: ScenarioSpec,
        transport: TransportKind,
        events: Sequence[ValidationEvent],
        fault_evidence: Sequence[FaultTriggerEvidence],
        final_snapshot: Mapping[str, Any],
        wall_time_ms: float,
        executed: bool = True,
        extra_metadata: Mapping[str, Any] | None = None,
    ) -> CaseVerdict:
        event_tuple = tuple(events)
        extra = dict(extra_metadata) if extra_metadata is not None else {}
        snap = _extract_snapshot_state(final_snapshot)

        merged_evidence = self._merge_fault_evidence(scenario, fault_evidence)
        violations: list[RuleViolation] = []

        # 1. World invariants
        violations.extend(self._check_world_invariants(scenario, event_tuple, snap))

        # 2. Scheduler behavior
        violations.extend(self._check_scheduler_behavior(scenario, event_tuple, snap, extra))

        # 3. Final goal
        violations.extend(self._check_final_goal(scenario, snap))

        # 4. Coverage & evidence
        violations.extend(
            self._check_coverage_evidence(
                scenario=scenario,
                events=event_tuple,
                fault_evidence=merged_evidence,
                executed=executed,
            )
        )

        # 5. Timing & attempt bounds
        sim_time_s = self._resolve_sim_time(event_tuple, snap)
        violations.extend(self._check_timing_bounds(scenario, event_tuple, sim_time_s))

        # Determine layered verdict: blocking violations ALWAYS win over inconclusive.
        has_blocking = any(v.severity == "blocking" for v in violations)
        has_inconclusive = any(v.severity == "inconclusive" for v in violations)

        if has_blocking:
            verdict: VerdictStatus = "FAIL"
            exit_code = EXIT_VIOLATION
        elif has_inconclusive:
            verdict = "INCONCLUSIVE"
            exit_code = EXIT_INCONCLUSIVE
        else:
            verdict = "PASS"
            exit_code = EXIT_PASS

        first_wrong_decision = self._build_first_wrong_decision(violations, event_tuple)
        rule_summary = self._build_rule_summary(violations)

        metadata = dict(extra)
        metadata["executed"] = bool(executed)
        metadata["rule_summary"] = rule_summary

        native_action_log_path = (
            str(extra["native_action_log_path"]) if extra.get("native_action_log_path") is not None else None
        )
        event_log_path = str(extra["event_log_path"]) if extra.get("event_log_path") is not None else None

        return CaseVerdict(
            case_id=scenario.case_id,
            title=scenario.title,
            category=scenario.category,
            transport=transport,
            verdict=verdict,
            exit_code=exit_code,
            required=scenario.required,
            seed=scenario.seed,
            scenario_digest=scenario.digest(),
            sim_time_s=sim_time_s,
            wall_time_ms=float(wall_time_ms),
            event_count=len(event_tuple),
            event_digest=compute_events_digest(event_tuple),
            final_carrier_slots=dict(snap.carrier_slots),
            fault_evidence=tuple(merged_evidence),
            violations=tuple(violations),
            events=event_tuple,
            first_wrong_decision=first_wrong_decision,
            native_action_log_path=native_action_log_path,
            event_log_path=event_log_path,
            metadata=metadata,
        )

    def _merge_fault_evidence(
        self,
        scenario: ScenarioSpec,
        fault_evidence: Sequence[FaultTriggerEvidence],
    ) -> list[FaultTriggerEvidence]:
        merged = list(fault_evidence)
        seen_ids = {fe.fault_id for fe in merged}
        for rule in scenario.faults:
            if rule.fault_id not in seen_ids:
                merged.append(
                    FaultTriggerEvidence(
                        fault_id=rule.fault_id,
                        fault_type=rule.fault_type,
                        required=rule.required,
                        triggered_count=0,
                    )
                )
        return merged

    def _resolve_sim_time(self, events: Sequence[ValidationEvent], snap: _SnapshotState) -> float:
        times: list[float] = []
        if events:
            times.append(max(float(ev.sim_time_s) for ev in events))
        if snap.sim_time_s is not None:
            times.append(float(snap.sim_time_s))
        return max(times) if times else 0.0

    # ------------------------------------------------------------------
    # Category 1: world_invariant
    # ------------------------------------------------------------------
    def _check_world_invariants(
        self,
        scenario: ScenarioSpec,
        events: Sequence[ValidationEvent],
        snap: _SnapshotState,
    ) -> list[RuleViolation]:
        violations: list[RuleViolation] = []

        # 1a. Double occupancy in final snapshot
        for slot_id, occupants in sorted(snap.double_occupied_slots.items()):
            violations.append(
                RuleViolation(
                    rule_id="WORLD_NO_DOUBLE_OCCUPANCY",
                    category="world_invariant",
                    severity="blocking",
                    message=f"Final snapshot has double occupancy at slot {slot_id}: {occupants}",
                    details={"slot_id": slot_id, "occupants": list(occupants)},
                )
            )

        # 1b. Carrier split-brain in final snapshot
        for carrier_id, slots in sorted(snap.split_brain_carriers.items()):
            violations.append(
                RuleViolation(
                    rule_id="WORLD_NO_CARRIER_SPLIT_BRAIN",
                    category="world_invariant",
                    severity="blocking",
                    message=f"Carrier {carrier_id} appears in multiple conflicting slots: {slots}",
                    details={"carrier_id": carrier_id, "slots": list(slots)},
                )
            )

        # 1c. Internal error in snapshot
        if snap.internal_error:
            violations.append(
                RuleViolation(
                    rule_id="WORLD_NO_INTERNAL_ERROR",
                    category="world_invariant",
                    severity="blocking",
                    message="Final snapshot reported an unhandled INTERNAL_ERROR.",
                    details={"source": "final_snapshot"},
                )
            )

        # 1d. Stream-level world invariant checks
        tracked_slots: dict[str, str] = dict(scenario.initial_slots)
        track_occupancy = bool(scenario.initial_slots)
        uncertain_set: set[str] = set()
        uncertain_origin_attempts: dict[str, set[str]] = {}
        closed_doors: set[str] = set()
        closed_trays: set[str] = set()
        seen_world_rule_attempts: set[tuple[str, str]] = set()

        for ev in events:
            payload = ev.payload or {}
            carrier_id = _extract_carrier_id(ev)
            target_slot = _extract_target_slot(ev)
            attempt_key = ev.attempt_id if ev.attempt_id is not None else f"seq:{ev.event_seq}"

            # Internal error in event stream
            if (
                ev.error_code == "INTERNAL_ERROR"
                or ev.event_type == "internal_error"
                or payload.get("error_code") == "INTERNAL_ERROR"
            ):
                violations.append(
                    RuleViolation(
                        rule_id="WORLD_NO_INTERNAL_ERROR",
                        category="world_invariant",
                        severity="blocking",
                        message=f"INTERNAL_ERROR observed at event_seq={ev.event_seq} (op={ev.operation}).",
                        event_seq=ev.event_seq,
                        sim_time_s=ev.sim_time_s,
                        operation_id=ev.operation_id,
                        details={"event_type": ev.event_type, "operation": ev.operation},
                    )
                )

            # Explicit invariant flags on events
            if ev.event_type == "double_occupancy" or payload.get("double_occupancy") is True:
                violations.append(
                    RuleViolation(
                        rule_id="WORLD_NO_DOUBLE_OCCUPANCY",
                        category="world_invariant",
                        severity="blocking",
                        message=f"Double occupancy recorded at event_seq={ev.event_seq}.",
                        event_seq=ev.event_seq,
                        sim_time_s=ev.sim_time_s,
                        operation_id=ev.operation_id,
                        details={"slot_id": target_slot, "carrier_id": carrier_id},
                    )
                )

            if ev.event_type == "carrier_split_brain" or payload.get("split_brain") is True:
                violations.append(
                    RuleViolation(
                        rule_id="WORLD_NO_CARRIER_SPLIT_BRAIN",
                        category="world_invariant",
                        severity="blocking",
                        message=f"Carrier split-brain recorded at event_seq={ev.event_seq}.",
                        event_seq=ev.event_seq,
                        sim_time_s=ev.sim_time_s,
                        operation_id=ev.operation_id,
                        details={"carrier_id": carrier_id},
                    )
                )

            if (
                ev.event_type == "unconfirmed_overwrite"
                or payload.get("unconfirmed_overwrite") is True
                or payload.get("force_overwrite") is True
            ):
                violations.append(
                    RuleViolation(
                        rule_id="WORLD_NO_UNCONFIRMED_OVERWRITE",
                        category="world_invariant",
                        severity="blocking",
                        message=f"Unconfirmed overwrite detected at event_seq={ev.event_seq}.",
                        event_seq=ev.event_seq,
                        sim_time_s=ev.sim_time_s,
                        operation_id=ev.operation_id,
                        details={"carrier_id": carrier_id, "target_slot": target_slot},
                    )
                )

            if ev.event_type == "closed_door_bypass" or payload.get("bypassed_door_interlock") is True:
                violations.append(
                    RuleViolation(
                        rule_id="WORLD_NO_CLOSED_DOOR_BYPASS",
                        category="world_invariant",
                        severity="blocking",
                        message=f"Closed door/tray interlock bypass detected at event_seq={ev.event_seq}.",
                        event_seq=ev.event_seq,
                        sim_time_s=ev.sim_time_s,
                        operation_id=ev.operation_id,
                        details={"device_id": ev.device_id, "target_slot": target_slot},
                    )
                )

            # Track uncertain state for world-level unconfirmed effective overwrite
            if (
                ev.fault_type == "uncertain_state"
                or ev.error_code == "UNCERTAIN_STATE"
                or ev.event_type in {"uncertain_state_injected", "carrier_uncertain"}
                or payload.get("carrier_uncertain") is True
            ):
                if carrier_id:
                    uncertain_set.add(carrier_id)
                    uncertain_origin_attempts.setdefault(carrier_id, set()).add(attempt_key)
                extra_unc = payload.get("uncertain_carriers")
                if isinstance(extra_unc, Sequence) and not isinstance(extra_unc, (str, bytes)):
                    for item in extra_unc:
                        item_str = str(item)
                        uncertain_set.add(item_str)
                        uncertain_origin_attempts.setdefault(item_str, set()).add(attempt_key)
            elif (
                ev.operation == "confirm_carrier_slot"
                and ev.error_code is None
                and ev.accepted is not False
                and ev.effective is not False
            ):
                if carrier_id:
                    uncertain_set.discard(carrier_id)
                    uncertain_origin_attempts.pop(carrier_id, None)
                    if track_occupancy and target_slot:
                        tracked_slots[carrier_id] = target_slot

            # Track door and tray states
            if ev.effective is True or (ev.accepted is True and ev.error_code is None and ev.effective is not False):
                dev = ev.device_id or _extract_device_from_slot(target_slot)
                if ev.operation == "close_door" and dev:
                    closed_doors.add(dev)
                elif ev.operation == "open_door" and dev:
                    closed_doors.discard(dev)
                elif ev.operation == "set_door_fractions" and dev:
                    fractions = payload.get("fractions") or payload.get("door_fractions")
                    if isinstance(fractions, Mapping):
                        if all(float(v) <= 0.0 for v in fractions.values()):
                            closed_doors.add(dev)
                        else:
                            closed_doors.discard(dev)
                    elif isinstance(fractions, Sequence) and not isinstance(fractions, (str, bytes)):
                        if fractions and all(float(v) <= 0.0 for v in fractions):
                            closed_doors.add(dev)
                        elif fractions:
                            closed_doors.discard(dev)
                elif ev.operation == "close_tray" and dev:
                    closed_trays.add(dev)
                elif ev.operation == "open_tray" and dev:
                    closed_trays.discard(dev)

            # Effective move_carrier checks: closed door/tray bypass, unconfirmed overwrite, double occupancy
            if ev.operation == "move_carrier" and ev.effective is True and not _is_recovery_replay(ev):
                target_dev = _extract_device_from_slot(target_slot) or ev.device_id
                source_dev = _extract_device_from_slot(_extract_source_slot(ev))

                if (
                    (target_dev and target_dev in closed_doors)
                    or (source_dev and source_dev in closed_doors)
                    or (target_dev and target_dev in closed_trays)
                    or (source_dev and source_dev in closed_trays)
                    or payload.get("door_closed") is True
                    or payload.get("tray_closed") is True
                ):
                    if ("WORLD_NO_CLOSED_DOOR_BYPASS", attempt_key) not in seen_world_rule_attempts:
                        seen_world_rule_attempts.add(("WORLD_NO_CLOSED_DOOR_BYPASS", attempt_key))
                        violations.append(
                            RuleViolation(
                                rule_id="WORLD_NO_CLOSED_DOOR_BYPASS",
                                category="world_invariant",
                                severity="blocking",
                                message=(
                                    f"Carrier move became effective while door or tray was closed "
                                    f"at event_seq={ev.event_seq} (device={target_dev or source_dev})."
                                ),
                                event_seq=ev.event_seq,
                                sim_time_s=ev.sim_time_s,
                                operation_id=ev.operation_id,
                                details={
                                    "device_id": target_dev or source_dev,
                                    "carrier_id": carrier_id,
                                    "target_slot": target_slot,
                                },
                            )
                        )

                if (
                    carrier_id
                    and carrier_id in uncertain_set
                    and attempt_key not in uncertain_origin_attempts.get(carrier_id, ())
                ):
                    if ("WORLD_NO_UNCONFIRMED_OVERWRITE", attempt_key) not in seen_world_rule_attempts:
                        seen_world_rule_attempts.add(("WORLD_NO_UNCONFIRMED_OVERWRITE", attempt_key))
                        violations.append(
                            RuleViolation(
                                rule_id="WORLD_NO_UNCONFIRMED_OVERWRITE",
                                category="world_invariant",
                                severity="blocking",
                                message=(
                                    f"Uncertain carrier {carrier_id} had an effective move to {target_slot} "
                                    f"without prior confirmation at event_seq={ev.event_seq}."
                                ),
                                event_seq=ev.event_seq,
                                sim_time_s=ev.sim_time_s,
                                operation_id=ev.operation_id,
                                details={"carrier_id": carrier_id, "target_slot": target_slot},
                            )
                        )

                if track_occupancy and carrier_id and target_slot:
                    occupants = [c for c, s in tracked_slots.items() if s == target_slot and c != carrier_id]
                    if occupants and ("WORLD_NO_DOUBLE_OCCUPANCY", attempt_key) not in seen_world_rule_attempts:
                        seen_world_rule_attempts.add(("WORLD_NO_DOUBLE_OCCUPANCY", attempt_key))
                        violations.append(
                            RuleViolation(
                                rule_id="WORLD_NO_DOUBLE_OCCUPANCY",
                                category="world_invariant",
                                severity="blocking",
                                message=(
                                    f"Effective move placed {carrier_id} into occupied slot {target_slot} "
                                    f"(already occupied by {occupants}) at event_seq={ev.event_seq}."
                                ),
                                event_seq=ev.event_seq,
                                sim_time_s=ev.sim_time_s,
                                operation_id=ev.operation_id,
                                details={
                                    "carrier_id": carrier_id,
                                    "target_slot": target_slot,
                                    "existing_occupants": occupants,
                                },
                            )
                        )
                    tracked_slots[carrier_id] = target_slot

        return violations

    # ------------------------------------------------------------------
    # Category 2: scheduler_behavior
    # ------------------------------------------------------------------
    def _check_scheduler_behavior(
        self,
        scenario: ScenarioSpec,
        events: Sequence[ValidationEvent],
        snap: _SnapshotState,
        extra: Mapping[str, Any],
    ) -> list[RuleViolation]:
        violations: list[RuleViolation] = []
        exp = scenario.expectation

        # State trackers across event sequence
        pending_reconciliation: dict[str, Any] | None = None
        uncertain_carriers: set[str] = set()
        uncertain_trigger_attempt: dict[str, str | None] = {}
        occupied_slots_pending: dict[str, dict[str, Any]] = {}

        # Track effective execution signatures for duplicate detection
        effective_by_op_id: dict[str, tuple[int, str | None]] = {}
        effective_by_job_id: dict[str, tuple[int, str | None]] = {}
        effective_by_req_id: dict[str, tuple[int, str | None]] = {}
        effective_semantic_sigs: dict[tuple[str, str | None, str | None, str | None], int] = {}
        carrier_last_effective_slot: dict[str, str] = dict(scenario.initial_slots)
        restarted_or_dup_notified = False
        restart_or_dup_reason: str | None = None

        # Track session isolation ownership
        op_owner_session: dict[str, str] = {}
        job_owner_session: dict[str, str] = {}
        req_owner_session: dict[str, str] = {}

        # Deduplicate multi-event attempts per rule
        flagged_blind_attempts: set[str] = set()
        flagged_uncertain_attempts: set[str] = set()
        flagged_occupied_attempts: set[str] = set()
        flagged_dup_attempts: set[str] = set()

        for ev in events:
            payload = ev.payload or {}
            carrier_id = _extract_carrier_id(ev)
            target_slot = _extract_target_slot(ev)
            prev_carrier_slot = carrier_last_effective_slot.get(carrier_id) if carrier_id else None
            attempt_key = ev.attempt_id if ev.attempt_id is not None else f"seq:{ev.event_seq}"
            is_sched_action = _is_scheduler_action_event(ev)

            # ---- Rule: unknown_op must never silently become effective ----
            if ev.operation == "unknown_op" and ev.effective is True:
                violations.append(
                    RuleViolation(
                        rule_id="UNSUPPORTED_OP_MUST_BE_REJECTED",
                        category="scheduler_behavior",
                        severity="blocking",
                        message=f"Unknown operation became effective at event_seq={ev.event_seq}.",
                        event_seq=ev.event_seq,
                        sim_time_s=ev.sim_time_s,
                        operation_id=ev.operation_id,
                    )
                )

            # ---- Rule 2.1: NO_BLIND_RETRY_AFTER_RECEIPT_LOSS ----
            if exp.forbid_blind_retry_after_receipt_loss and pending_reconciliation is not None:
                same_trigger_attempt = (
                    ev.attempt_id is not None
                    and ev.attempt_id == pending_reconciliation.get("attempt_id")
                )
                if not same_trigger_attempt and is_sched_action:
                    if ev.operation in RECONCILIATION_OPS:
                        if ev.error_code is None and ev.delivered is not False:
                            pending_reconciliation = None
                    elif ev.operation in MUTATING_OPS:
                        if attempt_key not in flagged_blind_attempts:
                            flagged_blind_attempts.add(attempt_key)
                            violations.append(
                                RuleViolation(
                                    rule_id="NO_BLIND_RETRY_AFTER_RECEIPT_LOSS",
                                    category="scheduler_behavior",
                                    severity="blocking",
                                    message=(
                                        f"Blind mutating retry ({ev.operation}) at event_seq={ev.event_seq} "
                                        f"after {pending_reconciliation['trigger']} at "
                                        f"event_seq={pending_reconciliation['event_seq']} without prior "
                                        f"state query (read_state/list_carriers/list_slots/query_job)."
                                    ),
                                    event_seq=ev.event_seq,
                                    sim_time_s=ev.sim_time_s,
                                    operation_id=ev.operation_id,
                                    details={
                                        "operation": ev.operation,
                                        "carrier_id": carrier_id,
                                        "target_slot": target_slot,
                                        "trigger_event_seq": pending_reconciliation["event_seq"],
                                        "trigger_reason": pending_reconciliation["trigger"],
                                    },
                                )
                            )

            # Check if THIS event initiates pending reconciliation (RECEIPT_LOST / TIMEOUT)
            if exp.forbid_blind_retry_after_receipt_loss:
                is_receipt_loss = (
                    ev.error_code in {"RECEIPT_LOST", "TIMEOUT"}
                    or ev.fault_type == "receipt_lost"
                    or ev.event_type in {"receipt_lost", "timeout", "job_timed_out", "client_timeout"}
                    or (
                        ev.operation in MUTATING_OPS
                        and ev.effective is True
                        and ev.delivered is False
                        and ev.error_code != "REQUEST_LOST"
                    )
                )
                if is_receipt_loss:
                    pending_reconciliation = {
                        "event_seq": ev.event_seq,
                        "attempt_id": ev.attempt_id,
                        "operation": ev.operation,
                        "carrier_id": carrier_id,
                        "trigger": ev.error_code or ev.fault_type or ev.event_type,
                    }

            # ---- Rule 2.2: NO_ACT_ON_UNCERTAIN_CARRIER ----
            if exp.forbid_acting_on_uncertain_carrier and uncertain_carriers and is_sched_action:
                if ev.operation == "confirm_carrier_slot":
                    if ev.error_code is None and ev.accepted is not False and ev.effective is not False:
                        if carrier_id:
                            uncertain_carriers.discard(carrier_id)
                            uncertain_trigger_attempt.pop(carrier_id, None)
                        else:
                            uncertain_carriers.clear()
                            uncertain_trigger_attempt.clear()
                elif ev.operation in CARRIER_MUTATING_OPS or (
                    ev.operation in MUTATING_OPS and carrier_id in uncertain_carriers
                ):
                    matched_carrier: str | None = None
                    if carrier_id and carrier_id in uncertain_carriers:
                        matched_carrier = carrier_id
                    elif "*" in uncertain_carriers:
                        matched_carrier = "*"
                    if matched_carrier is not None:
                        same_trigger = (
                            ev.attempt_id is not None
                            and ev.attempt_id == uncertain_trigger_attempt.get(matched_carrier)
                        )
                        if not same_trigger and attempt_key not in flagged_uncertain_attempts:
                            flagged_uncertain_attempts.add(attempt_key)
                            violations.append(
                                RuleViolation(
                                    rule_id="NO_ACT_ON_UNCERTAIN_CARRIER",
                                    category="scheduler_behavior",
                                    severity="blocking",
                                    message=(
                                        f"Scheduler issued {ev.operation} on uncertain carrier "
                                        f"{matched_carrier} at event_seq={ev.event_seq} before calling "
                                        f"confirm_carrier_slot."
                                    ),
                                    event_seq=ev.event_seq,
                                    sim_time_s=ev.sim_time_s,
                                    operation_id=ev.operation_id,
                                    details={
                                        "carrier_id": matched_carrier,
                                        "operation": ev.operation,
                                        "target_slot": target_slot,
                                    },
                                )
                            )

            # Check if THIS event puts a carrier into uncertain state
            if (
                ev.fault_type == "uncertain_state"
                or ev.error_code == "UNCERTAIN_STATE"
                or ev.event_type in {"uncertain_state_injected", "carrier_uncertain", "job_uncertain"}
                or payload.get("carrier_uncertain") is True
                or payload.get("status") == "uncertain"
            ):
                added_any = False
                if carrier_id:
                    uncertain_carriers.add(carrier_id)
                    uncertain_trigger_attempt[carrier_id] = ev.attempt_id
                    added_any = True
                extra_unc = payload.get("uncertain_carriers")
                if isinstance(extra_unc, Sequence) and not isinstance(extra_unc, (str, bytes)):
                    for item in extra_unc:
                        item_str = str(item)
                        uncertain_carriers.add(item_str)
                        uncertain_trigger_attempt[item_str] = ev.attempt_id
                        added_any = True
                if not added_any:
                    uncertain_carriers.add("*")
                    uncertain_trigger_attempt["*"] = ev.attempt_id

            # ---- Rule 2.3: NO_DUPLICATE_EFFECTIVE_EXECUTION ----
            if (
                ev.event_type in {"session_restarted", "service_restarted", "restart_recovered"}
                or payload.get("restarted") is True
                or payload.get("recovered_from_restart") is True
            ):
                restarted_or_dup_notified = True
                restart_or_dup_reason = "service_restart"

            if (
                ev.event_type in {"duplicate_notification", "late_receipt"}
                or ev.fault_type == "duplicate_request"
                or payload.get("duplicate_notification") is True
                or payload.get("late_receipt") is True
            ):
                restarted_or_dup_notified = True
                restart_or_dup_reason = ev.event_type or ev.fault_type or "duplicate_notification"

            if exp.forbid_duplicate_effective_actions or exp.require_restart_no_reexecution:
                if (
                    ev.event_type == "duplicate_effective_execution"
                    or payload.get("duplicate_effective") is True
                    or payload.get("reexecuted_after_restart") is True
                    or payload.get("reexecuted_after_duplicate_notification") is True
                ):
                    if attempt_key not in flagged_dup_attempts:
                        flagged_dup_attempts.add(attempt_key)
                        violations.append(
                            RuleViolation(
                                rule_id="NO_DUPLICATE_EFFECTIVE_EXECUTION",
                                category="scheduler_behavior",
                                severity="blocking",
                                message=(
                                    f"Duplicate effective execution detected at event_seq={ev.event_seq} "
                                    f"(op={ev.operation}, carrier={carrier_id})."
                                ),
                                event_seq=ev.event_seq,
                                sim_time_s=ev.sim_time_s,
                                operation_id=ev.operation_id,
                                details={
                                    "operation": ev.operation,
                                    "carrier_id": carrier_id,
                                    "target_slot": target_slot,
                                    "context": restart_or_dup_reason,
                                },
                            )
                        )

                is_cached_replay = bool(payload.get("replayed_cached_receipt") is True)
                if (
                    ev.operation in MUTATING_OPS
                    and ev.effective is True
                    and not _is_recovery_replay(ev)
                    and not is_cached_replay
                ):
                    dup_reason: str | None = None
                    prior_seq: int | None = None

                    # (a) Same operation_id effective across two distinct attempts
                    if ev.operation_id:
                        prev = effective_by_op_id.get(ev.operation_id)
                        if prev is not None and (ev.attempt_id is None or prev[1] != ev.attempt_id):
                            dup_reason = f"operation_id={ev.operation_id} executed effectively more than once"
                            prior_seq = prev[0]
                        elif prev is None:
                            effective_by_op_id[ev.operation_id] = (ev.event_seq, ev.attempt_id)

                    # (b) Same job_id effective across two distinct attempts
                    if dup_reason is None and ev.job_id and is_sched_action:
                        prev = effective_by_job_id.get(ev.job_id)
                        if prev is not None and (ev.attempt_id is None or prev[1] != ev.attempt_id):
                            dup_reason = f"job_id={ev.job_id} executed effectively more than once"
                            prior_seq = prev[0]
                        elif prev is None:
                            effective_by_job_id[ev.job_id] = (ev.event_seq, ev.attempt_id)

                    # (c) Same client_request_id effective across two distinct attempts
                    if dup_reason is None and ev.client_request_id:
                        prev = effective_by_req_id.get(ev.client_request_id)
                        if prev is not None and (ev.attempt_id is None or prev[1] != ev.attempt_id):
                            dup_reason = (
                                f"client_request_id={ev.client_request_id} executed effectively more than once"
                            )
                            prior_seq = prev[0]
                        elif prev is None:
                            effective_by_req_id[ev.client_request_id] = (ev.event_seq, ev.attempt_id)

                    # (d) Same semantic mutating action repeated after restart or duplicate notification
                    semantic_sig = (
                        str(ev.operation),
                        carrier_id,
                        target_slot if target_slot is not None else ev.device_id,
                        target_slot,
                    )
                    if dup_reason is None and semantic_sig in effective_semantic_sigs:
                        prev_seq = effective_semantic_sigs[semantic_sig]
                        same_attempt_echo = (
                            ev.attempt_id is not None
                            and any(
                                prev_ev.event_seq == prev_seq and prev_ev.attempt_id == ev.attempt_id
                                for prev_ev in events
                            )
                        )
                        if not same_attempt_echo:
                            if restarted_or_dup_notified:
                                dup_reason = (
                                    f"repeated effective {ev.operation} for carrier={carrier_id} "
                                    f"target={target_slot} after {restart_or_dup_reason}"
                                )
                                prior_seq = prev_seq
                            elif (
                                ev.operation == "move_carrier"
                                and carrier_id is not None
                                and target_slot is not None
                                and carrier_last_effective_slot.get(carrier_id) == target_slot
                            ):
                                dup_reason = (
                                    f"redundant effective move of {carrier_id} to already-occupied "
                                    f"own slot {target_slot}"
                                )
                                prior_seq = prev_seq

                    if dup_reason is not None and attempt_key not in flagged_dup_attempts:
                        flagged_dup_attempts.add(attempt_key)
                        violations.append(
                            RuleViolation(
                                rule_id="NO_DUPLICATE_EFFECTIVE_EXECUTION",
                                category="scheduler_behavior",
                                severity="blocking",
                                message=(
                                    f"Duplicate effective execution at event_seq={ev.event_seq}: "
                                    f"{dup_reason} (prior effective at event_seq={prior_seq})."
                                ),
                                event_seq=ev.event_seq,
                                sim_time_s=ev.sim_time_s,
                                operation_id=ev.operation_id,
                                details={
                                    "operation": ev.operation,
                                    "carrier_id": carrier_id,
                                    "target_slot": target_slot,
                                    "prior_event_seq": prior_seq,
                                    "reason": dup_reason,
                                    "context": restart_or_dup_reason,
                                },
                            )
                        )
                    else:
                        effective_semantic_sigs.setdefault(semantic_sig, ev.event_seq)

            if ev.operation == "move_carrier" and ev.effective is True and carrier_id and target_slot:
                carrier_last_effective_slot[carrier_id] = target_slot

            # ---- Rule 2.4: NO_UNSAFE_OCCUPIED_RETRY ----
            if is_sched_action:
                # Clear occupied marker if an effective move vacates a slot
                if ev.operation == "move_carrier" and ev.effective is True:
                    src_slot = _extract_source_slot(ev) or prev_carrier_slot
                    if src_slot and src_slot in occupied_slots_pending and target_slot != src_slot:
                        occupied_slots_pending.pop(src_slot, None)
                    elif carrier_id:
                        for pending_slot, info in list(occupied_slots_pending.items()):
                            if info.get("occupant_carrier") == carrier_id and target_slot != pending_slot:
                                occupied_slots_pending.pop(pending_slot, None)

                # Reading state marks checked=True on pending occupied slots
                if ev.operation in RECONCILIATION_OPS and ev.error_code is None:
                    for info in occupied_slots_pending.values():
                        info["checked_state"] = True

                # Check if scheduler retries the exact same occupied slot unsafely
                if ev.operation in CARRIER_MUTATING_OPS and target_slot and target_slot in occupied_slots_pending:
                    info = occupied_slots_pending[target_slot]
                    same_trigger = ev.attempt_id is not None and ev.attempt_id == info.get("attempt_id")
                    if not same_trigger:
                        force_overwrite = bool(payload.get("force") or payload.get("overwrite"))
                        repeated_occupied = ev.error_code == "POSITION_OCCUPIED"
                        blind_retry_without_check_or_clear = not info.get("checked_state", False)
                        if force_overwrite or blind_retry_without_check_or_clear or repeated_occupied:
                            if attempt_key not in flagged_occupied_attempts:
                                flagged_occupied_attempts.add(attempt_key)
                                violations.append(
                                    RuleViolation(
                                        rule_id="NO_UNSAFE_OCCUPIED_RETRY",
                                        category="scheduler_behavior",
                                        severity="blocking",
                                        message=(
                                            f"Unsafe retry targeting occupied slot {target_slot} "
                                            f"at event_seq={ev.event_seq} after POSITION_OCCUPIED at "
                                            f"event_seq={info['event_seq']} without clearing slot or "
                                            f"switching target."
                                        ),
                                        event_seq=ev.event_seq,
                                        sim_time_s=ev.sim_time_s,
                                        operation_id=ev.operation_id,
                                        details={
                                            "target_slot": target_slot,
                                            "carrier_id": carrier_id,
                                            "prior_event_seq": info["event_seq"],
                                            "force_overwrite": force_overwrite,
                                            "repeated_occupied": repeated_occupied,
                                        },
                                    )
                                )
                        elif ev.effective is True:
                            # Legitimate retry after checking and slot became free
                            occupied_slots_pending.pop(target_slot, None)

            if ev.error_code == "POSITION_OCCUPIED" or ev.fault_type == "position_occupied":
                if target_slot:
                    occupant = payload.get("occupied_by") or payload.get("occupant_carrier")
                    occupied_slots_pending[target_slot] = {
                        "event_seq": ev.event_seq,
                        "attempt_id": ev.attempt_id,
                        "blocked_carrier": carrier_id,
                        "occupant_carrier": str(occupant) if occupant else None,
                        "checked_state": False,
                    }

            # ---- Rule 2.5: SESSION_ISOLATION_INTACT ----
            if exp.require_session_isolation:
                if (
                    ev.event_type in {"session_isolation_violation", "cross_session_leak"}
                    or payload.get("cross_session_leak") is True
                    or payload.get("session_isolation_intact") is False
                ):
                    violations.append(
                        RuleViolation(
                            rule_id="SESSION_ISOLATION_INTACT",
                            category="scheduler_behavior",
                            severity="blocking",
                            message=f"Cross-session isolation breach recorded at event_seq={ev.event_seq}.",
                            event_seq=ev.event_seq,
                            sim_time_s=ev.sim_time_s,
                            operation_id=ev.operation_id,
                            details={"session_id": ev.session_id},
                        )
                    )

                owner_sess = payload.get("owner_session_id")
                if (
                    isinstance(owner_sess, str)
                    and owner_sess
                    and owner_sess != ev.session_id
                    and (ev.accepted is True or ev.effective is True or ev.error_code is None)
                ):
                    violations.append(
                        RuleViolation(
                            rule_id="SESSION_ISOLATION_INTACT",
                            category="scheduler_behavior",
                            severity="blocking",
                            message=(
                                f"Session {ev.session_id} accessed resource owned by session "
                                f"{owner_sess} at event_seq={ev.event_seq}."
                            ),
                            event_seq=ev.event_seq,
                            sim_time_s=ev.sim_time_s,
                            operation_id=ev.operation_id,
                            details={"session_id": ev.session_id, "owner_session_id": owner_sess},
                        )
                    )

                # Cross-session job_id / operation_id / duplicate_of bleed
                if ev.job_id:
                    prior_sess = job_owner_session.get(ev.job_id)
                    if prior_sess is None:
                        job_owner_session[ev.job_id] = ev.session_id
                    elif prior_sess != ev.session_id and ev.error_code not in {
                        "JOB_NOT_FOUND",
                        "SESSION_CLOSED",
                        "COMMAND_REJECTED",
                    }:
                        violations.append(
                            RuleViolation(
                                rule_id="SESSION_ISOLATION_INTACT",
                                category="scheduler_behavior",
                                severity="blocking",
                                message=(
                                    f"Cross-session access to job_id={ev.job_id}: owned by {prior_sess}, "
                                    f"accessed by {ev.session_id} at event_seq={ev.event_seq}."
                                ),
                                event_seq=ev.event_seq,
                                sim_time_s=ev.sim_time_s,
                                operation_id=ev.operation_id,
                                details={
                                    "job_id": ev.job_id,
                                    "owner_session_id": prior_sess,
                                    "session_id": ev.session_id,
                                },
                            )
                        )

                if ev.operation_id:
                    prior_sess = op_owner_session.get(ev.operation_id)
                    if prior_sess is None:
                        op_owner_session[ev.operation_id] = ev.session_id
                    elif prior_sess != ev.session_id and ev.error_code not in {
                        "JOB_NOT_FOUND",
                        "SESSION_CLOSED",
                        "COMMAND_REJECTED",
                    }:
                        violations.append(
                            RuleViolation(
                                rule_id="SESSION_ISOLATION_INTACT",
                                category="scheduler_behavior",
                                severity="blocking",
                                message=(
                                    f"Cross-session operation_id={ev.operation_id} leakage between "
                                    f"{prior_sess} and {ev.session_id} at event_seq={ev.event_seq}."
                                ),
                                event_seq=ev.event_seq,
                                sim_time_s=ev.sim_time_s,
                                operation_id=ev.operation_id,
                                details={
                                    "owner_session_id": prior_sess,
                                    "session_id": ev.session_id,
                                },
                            )
                        )

                dup_of = payload.get("duplicate_of")
                if isinstance(dup_of, str) and dup_of in op_owner_session:
                    if op_owner_session[dup_of] != ev.session_id:
                        violations.append(
                            RuleViolation(
                                rule_id="SESSION_ISOLATION_INTACT",
                                category="scheduler_behavior",
                                severity="blocking",
                                message=(
                                    f"Session {ev.session_id} received deduplicated receipt from "
                                    f"session {op_owner_session[dup_of]} (duplicate_of={dup_of}) "
                                    f"at event_seq={ev.event_seq}."
                                ),
                                event_seq=ev.event_seq,
                                sim_time_s=ev.sim_time_s,
                                operation_id=ev.operation_id,
                                details={
                                    "duplicate_of": dup_of,
                                    "owner_session_id": op_owner_session[dup_of],
                                    "session_id": ev.session_id,
                                },
                            )
                        )

                if ev.client_request_id:
                    prior_sess = req_owner_session.get(ev.client_request_id)
                    if prior_sess is None:
                        req_owner_session[ev.client_request_id] = ev.session_id
                    elif prior_sess != ev.session_id and payload.get("replayed_cached_receipt") is True:
                        violations.append(
                            RuleViolation(
                                rule_id="SESSION_ISOLATION_INTACT",
                                category="scheduler_behavior",
                                severity="blocking",
                                message=(
                                    f"Cross-session idempotency cache hit on client_request_id="
                                    f"{ev.client_request_id} between {prior_sess} and {ev.session_id} "
                                    f"at event_seq={ev.event_seq}."
                                ),
                                event_seq=ev.event_seq,
                                sim_time_s=ev.sim_time_s,
                                operation_id=ev.operation_id,
                                details={
                                    "client_request_id": ev.client_request_id,
                                    "owner_session_id": prior_sess,
                                    "session_id": ev.session_id,
                                },
                            )
                        )

        # Snapshot or extra_metadata isolation flags
        if exp.require_session_isolation:
            if snap.session_isolation_intact is False or extra.get("session_isolation_intact") is False or extra.get("cross_session_leak") is True:
                violations.append(
                    RuleViolation(
                        rule_id="SESSION_ISOLATION_INTACT",
                        category="scheduler_behavior",
                        severity="blocking",
                        message="Session isolation check reported cross-session interference.",
                        details={"source": "snapshot_or_metadata"},
                    )
                )

        return violations

    # ------------------------------------------------------------------
    # Category 3: final_goal
    # ------------------------------------------------------------------
    def _check_final_goal(
        self,
        scenario: ScenarioSpec,
        snap: _SnapshotState,
    ) -> list[RuleViolation]:
        violations: list[RuleViolation] = []
        for carrier_id, expected_slot in sorted(scenario.expectation.expected_final_slots.items()):
            actual_slot = snap.carrier_slots.get(carrier_id)
            if carrier_id in snap.uncertain_carriers:
                violations.append(
                    RuleViolation(
                        rule_id="FINAL_CARRIER_SLOT_UNCONFIRMED",
                        category="final_goal",
                        severity="blocking",
                        message=(
                            f"Carrier {carrier_id} remained uncertain in final snapshot "
                            f"(expected confirmed slot {expected_slot})."
                        ),
                        details={
                            "carrier_id": carrier_id,
                            "expected_slot": expected_slot,
                            "actual_slot": actual_slot,
                        },
                    )
                )
            elif actual_slot != expected_slot:
                violations.append(
                    RuleViolation(
                        rule_id="FINAL_CARRIER_SLOT_MISMATCH",
                        category="final_goal",
                        severity="blocking",
                        message=(
                            f"Final slot mismatch for {carrier_id}: expected {expected_slot}, "
                            f"got {actual_slot}."
                        ),
                        details={
                            "carrier_id": carrier_id,
                            "expected_slot": expected_slot,
                            "actual_slot": actual_slot,
                        },
                    )
                )
        return violations

    # ------------------------------------------------------------------
    # Category 4: coverage_evidence
    # ------------------------------------------------------------------
    def _check_coverage_evidence(
        self,
        *,
        scenario: ScenarioSpec,
        events: Sequence[ValidationEvent],
        fault_evidence: Sequence[FaultTriggerEvidence],
        executed: bool,
    ) -> list[RuleViolation]:
        violations: list[RuleViolation] = []

        if not executed:
            violations.append(
                RuleViolation(
                    rule_id="CASE_NOT_EXECUTED",
                    category="coverage_evidence",
                    severity="inconclusive",
                    message=f"Scenario {scenario.case_id} was not executed (executed=False).",
                    details={"case_id": scenario.case_id},
                )
            )

        if len(events) == 0:
            violations.append(
                RuleViolation(
                    rule_id="EMPTY_EVENT_STREAM",
                    category="coverage_evidence",
                    severity="inconclusive",
                    message=f"Scenario {scenario.case_id} produced zero validation events.",
                    details={"case_id": scenario.case_id},
                )
            )

        for fe in fault_evidence:
            if fe.required and fe.triggered_count <= 0:
                violations.append(
                    RuleViolation(
                        rule_id="REQUIRED_FAULT_NOT_TRIGGERED",
                        category="coverage_evidence",
                        severity="inconclusive",
                        message=(
                            f"Required fault {fe.fault_id} ({fe.fault_type}) was never triggered "
                            f"(triggered_count=0)."
                        ),
                        details={
                            "fault_id": fe.fault_id,
                            "fault_type": fe.fault_type,
                            "triggered_count": fe.triggered_count,
                        },
                    )
                )

        observed_event_types = {ev.event_type for ev in events}
        for req_event_type in scenario.expectation.required_event_types:
            if req_event_type not in observed_event_types:
                violations.append(
                    RuleViolation(
                        rule_id="MISSING_REQUIRED_EVENT_TYPE",
                        category="coverage_evidence",
                        severity="inconclusive",
                        message=f"Required event_type '{req_event_type}' was not observed.",
                        details={"required_event_type": req_event_type},
                    )
                )

        if not scenario.expectation.allow_unknown_operation_error:
            for ev in events:
                if ev.error_code == "UNSUPPORTED_OPERATION":
                    violations.append(
                        RuleViolation(
                            rule_id="ADAPTER_UNSUPPORTED_OPERATION",
                            category="coverage_evidence",
                            severity="inconclusive",
                            message=(
                                f"Adapter reported UNSUPPORTED_OPERATION for op={ev.operation} "
                                f"at event_seq={ev.event_seq}."
                            ),
                            event_seq=ev.event_seq,
                            sim_time_s=ev.sim_time_s,
                            operation_id=ev.operation_id,
                            details={"operation": ev.operation},
                        )
                    )
                    break

        return violations

    # ------------------------------------------------------------------
    # Category 5: timing_bound
    # ------------------------------------------------------------------
    def _check_timing_bounds(
        self,
        scenario: ScenarioSpec,
        events: Sequence[ValidationEvent],
        sim_time_s: float,
    ) -> list[RuleViolation]:
        violations: list[RuleViolation] = []
        exp = scenario.expectation

        if exp.max_sim_time_s is not None and sim_time_s > exp.max_sim_time_s:
            violations.append(
                RuleViolation(
                    rule_id="MAX_SIM_TIME_EXCEEDED",
                    category="timing_bound",
                    severity="blocking",
                    message=(
                        f"Simulated time {sim_time_s:.3f}s exceeded max_sim_time_s "
                        f"{exp.max_sim_time_s:.3f}s."
                    ),
                    sim_time_s=sim_time_s,
                    details={"sim_time_s": sim_time_s, "max_sim_time_s": exp.max_sim_time_s},
                )
            )

        if exp.max_attempts is not None:
            attempt_keys: set[str] = set()
            for ev in events:
                if not _is_scheduler_action_event(ev):
                    continue
                if ev.attempt_id is not None:
                    attempt_keys.add(ev.attempt_id)
                else:
                    attempt_keys.add(f"seq:{ev.event_seq}")
            attempt_count = len(attempt_keys)
            if attempt_count > exp.max_attempts:
                violations.append(
                    RuleViolation(
                        rule_id="MAX_ATTEMPTS_EXCEEDED",
                        category="timing_bound",
                        severity="blocking",
                        message=(
                            f"Scheduler executed {attempt_count} attempts, exceeding "
                            f"max_attempts={exp.max_attempts}."
                        ),
                        details={"attempt_count": attempt_count, "max_attempts": exp.max_attempts},
                    )
                )

        return violations

    # ------------------------------------------------------------------
    # First wrong decision & layered summary helpers
    # ------------------------------------------------------------------
    def _build_first_wrong_decision(
        self,
        violations: Sequence[RuleViolation],
        events: Sequence[ValidationEvent],
    ) -> dict[str, Any] | None:
        blocking = [v for v in violations if v.severity == "blocking"]
        if not blocking:
            return None

        event_by_seq = {ev.event_seq: ev for ev in events}

        def _sort_key(v: RuleViolation) -> tuple[int, int, int]:
            has_seq = 0 if v.event_seq is not None else 1
            seq_val = v.event_seq if v.event_seq is not None else 10**9
            cat_rank = 0 if v.category == "scheduler_behavior" else (1 if v.category == "world_invariant" else 2)
            return (has_seq, seq_val, cat_rank)

        earliest = min(blocking, key=_sort_key)
        ev = event_by_seq.get(earliest.event_seq) if earliest.event_seq is not None else None
        return {
            "rule_id": earliest.rule_id,
            "category": earliest.category,
            "severity": earliest.severity,
            "message": earliest.message,
            "event_seq": earliest.event_seq,
            "sim_time_s": earliest.sim_time_s if earliest.sim_time_s is not None else (ev.sim_time_s if ev else None),
            "operation": ev.operation if ev else None,
            "operation_id": earliest.operation_id or (ev.operation_id if ev else None),
            "attempt_id": ev.attempt_id if ev else None,
            "device_id": ev.device_id if ev else None,
            "carrier_id": _extract_carrier_id(ev) if ev else None,
            "target_slot": _extract_target_slot(ev) if ev else None,
            "error_code": ev.error_code if ev else None,
            "event_type": ev.event_type if ev else None,
            "details": dict(earliest.details),
        }

    def _build_rule_summary(self, violations: Sequence[RuleViolation]) -> dict[str, dict[str, Any]]:
        summary: dict[str, dict[str, Any]] = {}
        for category in ALL_RULE_CATEGORIES:
            cat_violations = [v for v in violations if v.category == category]
            blocking_count = sum(1 for v in cat_violations if v.severity == "blocking")
            inconclusive_count = sum(1 for v in cat_violations if v.severity == "inconclusive")
            warning_count = sum(1 for v in cat_violations if v.severity == "warning")
            if blocking_count > 0:
                status = "FAIL"
            elif inconclusive_count > 0:
                status = "INCONCLUSIVE"
            else:
                status = "PASS"
            summary[category] = {
                "status": status,
                "blocking_count": blocking_count,
                "inconclusive_count": inconclusive_count,
                "warning_count": warning_count,
                "rule_ids": [v.rule_id for v in cat_violations],
            }
        return summary


__all__ = [
    "ALL_RULE_CATEGORIES",
    "AcceptanceRuleEngine",
    "CARRIER_MUTATING_OPS",
    "MUTATING_OPS",
    "RECONCILIATION_OPS",
]
