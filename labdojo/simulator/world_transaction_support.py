"""Snapshot rollback and input checks shared by world liquid transactions."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from copy import copy, deepcopy
from dataclasses import dataclass
from math import isfinite
from typing import Any

from labdojo.simulator import lineage as lin
from labdojo.simulator.labware import Carrier, Plate, Well
from labdojo.simulator.station_protocol import DeviceFault
from labdojo.simulator.world_deadlines import SettlementEvent, _ActiveJobEntry
from labdojo.simulator.world_host_rollback import (
    execute_host_rollback_passes,
    reconcile_world_after_host_rollback,
)
from labdojo.simulator.world_slots import OCCUPIED, SlotError, SlotKey


def _check_nonempty_str(value: object, *, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty string without surrounding whitespace")
    return value


def _check_positive_finite(value: object, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (isfinite(value) and value > 0.0):
        raise ValueError(f"{name} must be a finite positive real number, got {value!r}")
    return float(value)


def _check_nonnegative_finite(value: object, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (isfinite(value) and value >= 0.0):
        raise ValueError(f"{name} must be a finite nonnegative real number, got {value!r}")
    return float(value)


def _copy_plain_public_value(value: object, *, path: str = "public") -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError(f"{path} cannot contain non-finite floats")
        return value
    if isinstance(value, list):
        return [_copy_plain_public_value(item, path=f"{path}[{idx}]") for idx, item in enumerate(value)]
    if isinstance(value, tuple):
        return tuple(_copy_plain_public_value(item, path=f"{path}[{idx}]") for idx, item in enumerate(value))
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(f"{path} keys must be strings")
            out[key] = _copy_plain_public_value(item, path=f"{path}.{key}")
        return out
    raise TypeError(f"{path} only accepts plain public values, got {type(value).__name__}")


def _normalize_public_params(params: Mapping[str, Any] | None) -> tuple[tuple[str, Any], ...]:
    if params is None:
        return ()
    if not isinstance(params, Mapping):
        raise TypeError("params must be a mapping or None")
    copied = _copy_plain_public_value(params, path="params")
    return tuple(sorted(copied.items()))


# ------------------------------------------------------------------ world snapshot & rollback


@dataclass
class _CarrierSnapEntry:
    carrier: Carrier
    plate: Plate
    wells: dict[str, Well]
    seal: str
    location: tuple[str, str | None]
    hidden_meta: dict[str, Any]


@dataclass
class _SchedulerSnapshot:
    now_us: int
    active: dict[str, _ActiveJobEntry]
    in_flight: dict[str, _ActiveJobEntry]
    terminal: dict[str, Any]
    terminal_events: dict[str, SettlementEvent]
    admission_seq: int
    settlement_seq: int
    advancing: bool
    refresh_pending: bool


@dataclass
class WorldTransactionSnapshot:
    """Complete atomic rollback snapshot covering clock, slots, carriers, scheduler, and lineage."""

    clock_snap: dict[str, Any]
    slot_index_snap: dict[str, Any]
    scheduler_snap: _SchedulerSnapshot
    carriers_snap: dict[str, _CarrierSnapEntry]
    plate_refs_snap: dict[str, Plate]
    ambient_conditions: Callable[[], Any]
    slot_conditions: dict[SlotKey, Callable[[], Any]]
    device_conditions: dict[str, Any]
    lineage_mark: object
    public_receipts_len: int
    host_transactions_len: int
    material_flows_len: int
    carrier_seq: int
    theta_snap: dict[str, Any]


def _snapshot_scheduler(scheduler: Any) -> _SchedulerSnapshot:
    return _SchedulerSnapshot(
        now_us=scheduler._now_us,
        active={jid: copy(entry) for jid, entry in scheduler._active.items()},
        in_flight={jid: copy(entry) for jid, entry in scheduler._in_flight.items()},
        terminal=dict(scheduler._terminal),
        terminal_events=dict(scheduler._terminal_events),
        admission_seq=scheduler._admission_seq,
        settlement_seq=scheduler._settlement_seq,
        advancing=scheduler._advancing,
        refresh_pending=scheduler._refresh_pending,
    )


def _restore_scheduler(scheduler: Any, snap: _SchedulerSnapshot) -> None:
    scheduler._now_us = snap.now_us
    scheduler._active.clear()
    scheduler._active.update({jid: copy(entry) for jid, entry in snap.active.items()})
    scheduler._in_flight.clear()
    scheduler._in_flight.update({jid: copy(entry) for jid, entry in snap.in_flight.items()})
    scheduler._terminal.clear()
    scheduler._terminal.update(snap.terminal)
    scheduler._terminal_events.clear()
    scheduler._terminal_events.update(snap.terminal_events)
    scheduler._admission_seq = snap.admission_seq
    scheduler._settlement_seq = snap.settlement_seq
    scheduler._advancing = snap.advancing
    scheduler._refresh_pending = snap.refresh_pending


def _restore_slot_index(slot_index: Any, snap: Mapping[str, Any]) -> None:
    slot_index._slots.clear()
    slot_index._slots.update(snap["slots"])
    slot_index._carriers.clear()
    slot_index._carriers.update(snap["carriers"])
    slot_index._reservations.clear()
    slot_index._reservations.update(snap["reservations"])
    slot_index._source_locks.clear()
    slot_index._source_locks.update(snap["source_locks"])
    slot_index._uncertain_locks.clear()
    slot_index._uncertain_locks.update(snap["uncertain_locks"])
    slot_index._blocked_slots.clear()
    slot_index._blocked_slots.update(snap.get("blocked_slots", {}))
    slot_index._active_transfers.clear()
    slot_index._active_transfers.update(snap["active_transfers"])
    slot_index._transfer_history.clear()
    slot_index._transfer_history.update(snap["transfer_history"])
    slot_index._transfer_seq = int(snap["transfer_seq"])


def capture_world_snapshot(world: Any) -> WorldTransactionSnapshot:
    """Capture an exact pre-commit snapshot across all LabWorld subsystems."""
    log = world._lineage
    lineage_mark = None
    if log is not None:
        lineage_mark = log.checkpoint()
        log.pending = lineage_mark

    carriers_snap: dict[str, _CarrierSnapEntry] = {}
    for cid, carrier in world._carriers.items():
        carriers_snap[cid] = _CarrierSnapEntry(
            carrier=carrier,
            plate=carrier.plate,
            wells=dict(carrier.plate.wells),
            seal=carrier.plate.seal,
            location=carrier.location,
            hidden_meta=deepcopy(carrier._hidden_meta),
        )

    return WorldTransactionSnapshot(
        clock_snap=world._clock.snapshot(),
        slot_index_snap=world._slot_index.snapshot(),
        scheduler_snap=_snapshot_scheduler(world._scheduler),
        carriers_snap=carriers_snap,
        plate_refs_snap=dict(world._plate_refs),
        ambient_conditions=world._ambient_conditions,
        slot_conditions=dict(world._slot_conditions),
        device_conditions=dict(world._device_conditions),
        lineage_mark=lineage_mark,
        public_receipts_len=len(world._public_receipts),
        host_transactions_len=len(world._host_transactions),
        material_flows_len=len(world._material_flows),
        carrier_seq=world._carrier_seq,
        theta_snap=world._theta.snapshot(),
    )


def _wipe_aborted_carrier(
    carrier: Carrier,
    unregistered_location: tuple[str, None],
    *,
    injected_theta_ids: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Strip uncommitted sample_id tags, world-injected theta metadata, and reset location on an aborted Carrier."""
    for name, well in list(carrier.plate.wells.items()):
        if getattr(well, "sample_id", ""):
            carrier.plate.wells[name] = lin.tag(well, "")
    if carrier.id in injected_theta_ids:
        carrier._hidden_meta.pop("theta", None)
    carrier._set_location(unregistered_location)


def restore_world_snapshot(
    world: Any,
    snap: WorldTransactionSnapshot,
    *,
    aborted_new_carriers: Iterable[Carrier] = (),
    placed_new_hosts: Iterable[tuple[Any, str, str]] = (),
    unregistered_location: tuple[str, None] = ("bench", None),
) -> None:
    """Atomically roll back all unpublished increments since ``snap`` was captured.

    Preserves exact ``Plate`` object identity, restores ``Plate.wells`` and ``Plate.seal`` in-place,
    restores ``UnifiedLabClock`` metadata/conditions/dynamic attrs, rolls back ``WorldSlotIndex``
    and ``WorldDeadlineScheduler`` to the commit boundary, rolls back ``LineageLog`` (clearing
    ``pending`` while keeping internal ``_serial`` monotonic), reconciles CarrierHost slots via a
    unified three-state (confirmed_empty / confirmed_occupied / unobserved) recovery plan without
    duplicating carriers, borrowing impossible slots, deleting pre-existing carriers, or leaving
    dangling locks, and clears dangling uncommitted ``sample_id`` tags on aborted new carriers.
    """
    # 1. Roll back LineageLog and clear stale pending marker.
    log = world._lineage
    if log is not None and snap.lineage_mark is not None:
        log.rollback(snap.lineage_mark)
        log.pending = None

    # 2. Run unified three-state CarrierHost rollback passes (Pass A removal + Pass B zero-duplication re-seat).
    host_ctx = execute_host_rollback_passes(
        world,
        snap,
        aborted_new_carriers=aborted_new_carriers,
        placed_new_hosts=placed_new_hosts,
    )

    # 3. Clean any carriers newly created inside the aborted transaction (not in snap).
    injected_theta_ids = set(world._theta._carrier_injected_theta)
    seen_aborted: set[int] = set()
    for carrier in host_ctx.aborted_by_id.values():
        if id(carrier) not in seen_aborted:
            seen_aborted.add(id(carrier))
            _wipe_aborted_carrier(carrier, unregistered_location, injected_theta_ids=injected_theta_ids)

    # 4. Restore UnifiedLabClock (restores tracked Plate.wells, tracked.conditions, membership,
    #    hooks, hook ledgers, and prunes dynamic clock.__dict__ attributes).
    world._clock.restore(snap.clock_snap)

    # 5. Restore pre-existing carriers, Plate.wells (in-place), Plate.seal, hidden_meta, and locations.
    world._carriers.clear()
    world._plate_refs.clear()
    for cid, entry in snap.carriers_snap.items():
        entry.plate.wells.clear()
        entry.plate.wells.update(entry.wells)
        if entry.plate.seal != entry.seal:
            object.__setattr__(entry.plate, "seal", entry.seal)
        entry.carrier._hidden_meta.clear()
        entry.carrier._hidden_meta.update(deepcopy(entry.hidden_meta))
        entry.carrier._set_location(entry.location)
        world._carriers[cid] = entry.carrier
        world._plate_refs[cid] = snap.plate_refs_snap[cid]

    # 6. Restore WorldSlotIndex, WorldDeadlineScheduler, WorldThetaRegistry, condition providers, and ledgers.
    _restore_slot_index(world._slot_index, snap.slot_index_snap)
    _restore_scheduler(world._scheduler, snap.scheduler_snap)
    world._theta.restore(snap.theta_snap)
    world._ambient_conditions = snap.ambient_conditions
    world._slot_conditions.clear()
    world._slot_conditions.update(snap.slot_conditions)
    world._device_conditions.clear()
    world._device_conditions.update(snap.device_conditions)
    del world._public_receipts[snap.public_receipts_len:]
    del world._host_transactions[snap.host_transactions_len:]
    del world._material_flows[snap.material_flows_len:]
    world._carrier_seq = snap.carrier_seq

    # 7. Reconcile any host rollback/re-seat failures or unobserved slots against physical facts.
    reconcile_world_after_host_rollback(world, snap, host_ctx)


@contextmanager
def world_transaction(world: Any):
    """Context manager guaranteeing atomic rollback of all unpublished world increments on error."""
    snap = capture_world_snapshot(world)
    try:
        yield snap
    except BaseException:
        restore_world_snapshot(world, snap)
        raise
    else:
        if world._lineage is not None:
            world._lineage.pending = None


# ------------------------------------------------------------------ liquid pre-check helpers


def _check_carrier_accessible_for_liquid(
    world: Any, carrier_id: str, *, role: str, _internal_host: object | None = None,
) -> tuple[Carrier, SlotKey]:
    """Strictly public pre-check: carrier exists, is OCCUPIED, and its host slot is publicly accessible."""
    rec = world._slot_index.carrier_record(carrier_id)
    if rec.state != OCCUPIED or rec.slot is None:
        if rec.state == "in_transit":
            raise SlotError(
                "DeviceBusy",
                f"Carrier {rec.carrier_id!r} ({role}) is currently in transit and cannot be pipetted",
                "wait for the active transfer to finish before liquid handling",
            )
        raise SlotError(
            "CommandRejected",
            f"Carrier {rec.carrier_id!r} ({role}) is in state {rec.state!r} and must be confirmed before liquid handling",
            "confirm the carrier slot before liquid handling",
        )
    slot = rec.slot
    carrier = world._carriers[rec.carrier_id]
    dev_rec = world._device_records.get(slot[0])
    if dev_rec is not None:
        cap = dev_rec.capabilities.get(slot[1])
        if cap is None:
            raise DeviceFault(
                "PositionUnknown",
                f"{slot[0]} has no slot {slot[1]!r}",
                f"use one of {', '.join(dev_rec.capabilities)}",
            )
        pub = world._validated_device_public_view(slot[0], dev_rec.device)
        state = pub.get("state")
        if state == "faulted":
            raise DeviceFault(
                "DeviceFaulted",
                f"{slot[0]} is faulted and cannot access carrier {carrier.id} at {slot[1]}",
                "recover the device before liquid handling",
            )
        if state == "running" and not cap.allow_while_running:
            raise DeviceFault(
                "DeviceBusy",
                f"{slot[0]} is running and {slot[1]} does not allow access while running",
                "wait for the active job to finish or stop before liquid handling",
            )
        # An enclosed instrument can use its own head only on a confirmed plate.
        # An external request with the same instrument name has no such access.
        if _internal_host is dev_rec.device and dev_rec.is_carrier_host:
            internal_access = getattr(dev_rec.device, "_allows_internal_liquid_access", None)
            if callable(internal_access):
                if not internal_access(slot[1], carrier.id):
                    raise DeviceFault(
                        "CommandRejected",
                        f"Internal access to {slot[0]}.{slot[1]} cannot be confirmed",
                        "verify the seated carrier and close the instrument shield",
                    )
                return carrier, slot
        if cap.require_access_open and pub.get(cap.access_field) is not True:
            raise DeviceFault(
                "DoorClosed",
                f"{slot[0]} requires {cap.access_field}=True before accessing {slot[1]}",
                "open device access before liquid handling",
            )
    return carrier, slot


def _check_well_declared(carrier: Carrier, well_name: object, *, role: str) -> str:
    name = _check_nonempty_str(well_name, name=f"{role}_well")
    if name not in carrier.format_spec.well_names:
        raise ValueError(
            f"Well {name!r} is not declared for carrier {carrier.id!r} format {carrier.format!r}"
        )
    return name


def _clean_agent_label(label: object) -> str | None:
    if label is None or label == "":
        return None
    if not isinstance(label, str) or label != label.strip():
        raise ValueError("label must be a non-empty string without surrounding whitespace, or empty/None")
    if lin.SAMPLE_ID.fullmatch(label):
        raise ValueError("agent sample label cannot look like an internal sample_id")
    return label


# Preserve the serialized identities of the original transaction types and entry points.
for _export in (
    _CarrierSnapEntry,
    _SchedulerSnapshot,
    WorldTransactionSnapshot,
    capture_world_snapshot,
    restore_world_snapshot,
    world_transaction,
):
    _export.__module__ = "labdojo.simulator.world_transactions"
del _export
