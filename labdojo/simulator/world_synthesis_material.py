"""Material-flow accounting and pure ReactionClock temperature helpers for ``world_synthesis_family_adapter``.

Scope (LW44-5, assets 85-90):
  - 85: ``antonpaar_monowave400`` (in-place reaction conversion + bench ReactionClock cooling/reaction)
  - 86: ``syrris_asiadiscovery`` (reservoir/loop inputs, chip reaction, flowpath holdup, waste, collection, prep)
  - 87: ``radleys_mya4`` (multi-zone in-place reaction conversion + bench ReactionClock cooling/reaction)
  - 88: ``biotage_selekt`` (mobile phase supply/waste, sample solvent waste, fraction collection, cartridge retention, prep)
  - 89: ``cem_libertyblue`` (reagent bottle waste, solid-phase peptide chain conversion, vessel residue, prep)
  - 90: ``cytiva_oligosynt`` (reagent bottle waste, solid-phase oligo chain conversion, prep)

Design invariants:
  - Read-only queries (``clock.view``, ``conservation_report``, ``truth``, ``inspect``,
    ``synthesis_carrier_temperature_c``) NEVER mutate carrier metadata, clock state, or material flows.
  - Bench ``ReactionClock`` temperature changes are stored strictly in ``UnifiedLabClock`` hook ledgers
    so read-only ``view()`` discards scratch deltas and rollbacks restore temperature atomically.
  - All ``LabWorld.record_material_flow`` rows come directly from actual simulator event deltas
    (relative to tracked carrier inventory) and activate only when ``world.material_version >= 2``.
  - ``event_seqs`` binds only the station's committed lineage event(s) whose entire material accounting
    is replaced by the job's recorded flows.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from math import ceil, exp
from typing import Any
from weakref import WeakKeyDictionary, WeakSet

from labdojo.simulator.absorbance_reader import Well
from labdojo.simulator.lab_world import LabWorld
from labdojo.simulator.labware import Carrier
from labdojo.simulator.synthesis.constants import (
    A as SYNTH_A,
    AB as SYNTH_AB,
    BENCH_TAU_S as SYNTH_BENCH_TAU_S,
    MAX_LENGTH as SYNTH_MAX_LENGTH,
    PEPTIDE_SIDE as SYNTH_PEPTIDE_SIDE,
    R as SYNTH_R,
    S as SYNTH_S,
    SMALL as SYNTH_SMALL,
    oligo as synth_oligo,
    peptide as synth_peptide,
    react as synth_react,
)
from labdojo.simulator.unified_lab_clock import HookPiece

# Internal hook-ledger keys kept alongside the existing delta metrics.
LEDGER_TEMP_DELTA_C: str = "_reaction_temp_delta_c"
from labdojo.simulator.material_accounting import LEDGER_CONSUMED_PREFIX, LEDGER_PRODUCED_PREFIX

_ZERO_TOL: float = 1e-15
_STOICH_TOL: float = 1e-6

_PEPTIDE_SPECIES: frozenset[str] = frozenset(
    (SYNTH_PEPTIDE_SIDE, *(synth_peptide(k) for k in range(SYNTH_MAX_LENGTH + 1)))
)
_OLIGO_SPECIES: frozenset[str] = frozenset(
    (
        *(synth_oligo(k) for k in range(1, SYNTH_MAX_LENGTH + 1)),
        *(synth_oligo(k, True) for k in range(1, SYNTH_MAX_LENGTH)),
    )
)

# Weak tracking so read-only helpers like synthesis_carrier_temperature_c(carrier)
# can resolve committed hook-ledger temperature deltas without storing references on Carrier.
_SYNTHESIS_HOOK_WORLDS: WeakSet[LabWorld] = WeakSet()
_SYNTHESIS_WORLD_HOOK_IDS: WeakKeyDictionary[LabWorld, list[str]] = WeakKeyDictionary()


# ------------------------------------------------------------------ pure ReactionClock temperature helpers


def register_synthesis_hook_world(world: LabWorld, hook_id: str) -> None:
    """Register ``world`` and ``hook_id`` weakly for read-only temperature and bench-flow lookup."""
    _SYNTHESIS_HOOK_WORLDS.add(world)
    ids = _SYNTHESIS_WORLD_HOOK_IDS.setdefault(world, [])
    if hook_id not in ids:
        ids.append(hook_id)


def _find_owner_world(carrier: Carrier) -> tuple[LabWorld, tuple[str, ...]] | None:
    cid = carrier.id
    for world in list(_SYNTHESIS_HOOK_WORLDS):
        if world.has_carrier(cid) and world.get_carrier(cid) is carrier:
            hook_ids = tuple(_SYNTHESIS_WORLD_HOOK_IDS.get(world, ()))
            return world, hook_ids
    return None


def committed_hook_temp_delta(
    world: LabWorld | None,
    carrier: Carrier,
    hook_id: str,
    well_name: str = "A1",
) -> float:
    """Read committed cumulative temperature delta from ``world.clock.hook_ledger`` (pure read-only)."""
    if world is None or carrier.plate.id not in world.clock.tracked():
        return 0.0
    by_hook = world.clock.hook_ledger(carrier.plate).get(hook_id)
    if not by_hook:
        return 0.0
    by_well = by_hook.get(well_name)
    if not by_well:
        return 0.0
    return float(by_well.get(LEDGER_TEMP_DELTA_C, 0.0))


def committed_reaction_temperature_c(
    carrier: Carrier,
    *,
    world: LabWorld | None = None,
    hook_id: str | None = None,
    default: float | None = None,
) -> float | None:
    """Read committed evaluator-side synthesis liquid temperature with zero side effects."""
    raw = carrier.hidden_meta.get("reaction_temperature_c")
    if raw is not None:
        base = float(raw)
        offset = float(carrier.hidden_meta.get("_reaction_temp_ledger_offset", 0.0))
        resolved_world = world
        hook_ids: tuple[str, ...] = (hook_id,) if hook_id is not None else ()
        if resolved_world is None:
            owner = _find_owner_world(carrier)
            if owner is not None:
                resolved_world, owner_hooks = owner
                if not hook_ids:
                    hook_ids = owner_hooks
        elif not hook_ids:
            hook_ids = tuple(_SYNTHESIS_WORLD_HOOK_IDS.get(resolved_world, ()))
        delta = 0.0
        if resolved_world is not None and hook_ids:
            delta = sum(committed_hook_temp_delta(resolved_world, carrier, hid, "A1") for hid in hook_ids)
        return base + (delta - offset)
    w = carrier.plate.wells.get("A1")
    if w is not None and w.temperature_c is not None:
        return float(w.temperature_c)
    return default


def set_reaction_temperature_c(
    carrier: Carrier,
    value: float | None,
    *,
    world: LabWorld | None = None,
    hook_id: str | None = None,
) -> None:
    """Write a new committed base temperature on ``carrier._hidden_meta`` anchored to current hook ledger."""
    if value is None:
        carrier._hidden_meta.pop("reaction_temperature_c", None)
        carrier._hidden_meta.pop("_reaction_temp_ledger_offset", None)
        return
    resolved_world = world
    hook_ids: tuple[str, ...] = (hook_id,) if hook_id is not None else ()
    if resolved_world is None:
        owner = _find_owner_world(carrier)
        if owner is not None:
            resolved_world, owner_hooks = owner
            if not hook_ids:
                hook_ids = owner_hooks
    elif not hook_ids:
        hook_ids = tuple(_SYNTHESIS_WORLD_HOOK_IDS.get(resolved_world, ()))
    offset = 0.0
    if resolved_world is not None and hook_ids:
        offset = sum(committed_hook_temp_delta(resolved_world, carrier, hid, "A1") for hid in hook_ids)
    carrier._hidden_meta["reaction_temperature_c"] = float(value)
    carrier._hidden_meta["_reaction_temp_ledger_offset"] = float(offset)


def integrate_bench_reaction_pieces(
    well: Well,
    pieces: tuple[HookPiece, ...],
    start_temperature: float | None,
) -> tuple[Well, float | None, dict[str, float], dict[str, float]]:
    """Purely integrate bench cooling and ``synth_react`` over ``pieces`` without mutating external state.

    Returns ``(updated_well, final_temperature, consumed_small, produced_small)``.
    """
    current = well
    temperature = start_temperature
    for piece in pieces:
        if piece.duration_s <= 0.0 or piece.conditions.temperature_c is None:
            continue
        surroundings_c = float(piece.conditions.temperature_c)
        start = surroundings_c if temperature is None else float(temperature)
        n_steps = 1 if start == surroundings_c else max(1, ceil(piece.duration_s / 60.0))
        h = piece.duration_s / n_steps
        temp = start
        for _ in range(n_steps):
            after = surroundings_c + (temp - surroundings_c) * exp(-h / SYNTH_BENCH_TAU_S)
            current = synth_react(current, h, (temp + after) / 2.0)
            temp = after
        if abs(temp - surroundings_c) < 1e-6:
            temp = surroundings_c
        temperature = temp

    consumed, produced = _small_molecule_conversion_pair(well, current)
    _assert_small_stoichiometry(consumed, produced, context="clock")
    return current, temperature, consumed, produced


# ------------------------------------------------------------------ job accounting snapshot & recording


@dataclass(frozen=True)
class SynthesisJobAccountingSnapshot:
    """Pre-settlement snapshot of station carriers, ledger, residue, and lineage index."""

    prev_lineage_len: int
    tray_wells: dict[str, tuple[str, Well]]
    ledger_before: dict[str, Any]
    prior_residue: dict[str, float]


def _station_residue_copy(station: Any, asset_id: str) -> dict[str, float]:
    if not getattr(station, "official_ops", False):
        return {}
    if asset_id == "syrris_asiadiscovery":
        raw = getattr(station, "_reactor_residue", {})
    elif asset_id == "biotage_selekt":
        raw = getattr(station, "_column_residue", {})
    elif asset_id == "cem_libertyblue":
        raw = getattr(station, "_vessel_residue", {})
    else:
        raw = {}
    return {str(k): float(v) for k, v in raw.items() if float(v) > 0.0}


def capture_synthesis_job_snapshot(adapter: Any) -> SynthesisJobAccountingSnapshot:
    """Capture pre-settlement state right before ``station.on_event`` or ``station.cancel``."""
    world: LabWorld = adapter._require_world()
    prev_lineage_len = len(world.lineage.events) if world.lineage is not None else 0
    tray_wells: dict[str, tuple[str, Well]] = {}
    for slot_id in adapter._slot_ids:
        cid = world.occupant((adapter._device_id, slot_id))
        if cid is not None and world.has_carrier(cid):
            well = world.get_carrier(cid).plate.wells.get("A1", Well(0.0, 0.0))
            tray_wells[slot_id] = (cid, well)
    return SynthesisJobAccountingSnapshot(
        prev_lineage_len=prev_lineage_len,
        tray_wells=tray_wells,
        ledger_before=deepcopy(adapter._bridge.ledger),
        prior_residue=_station_residue_copy(adapter._station, adapter._asset_id),
    )


def record_synthesis_job_material_flows(
    adapter: Any,
    snapshot: SynthesisJobAccountingSnapshot,
    *,
    world_job_id: str,
    command: str,
) -> None:
    """Emit exact ``world.record_material_flow`` rows for one committed synthesis job (v2+)."""
    world: LabWorld = adapter._require_world()
    if world.material_version < 2:
        return

    job_seqs = _collect_job_lineage_seqs(world, adapter._device_id, adapter._station.LINEAGE_OP, snapshot.prev_lineage_len)
    ledger_delta = _diff_bridge_ledger(snapshot.ledger_before, adapter._bridge.ledger)
    asset_id: str = adapter._asset_id

    if asset_id in ("antonpaar_monowave400", "radleys_mya4"):
        _record_in_place_reactor_flows(adapter, snapshot, world_job_id=world_job_id, job_seqs=job_seqs)
    elif asset_id == "syrris_asiadiscovery":
        _record_asia_flows(
            adapter, snapshot, ledger_delta, world_job_id=world_job_id, command=command, job_seqs=job_seqs
        )
    elif asset_id == "biotage_selekt":
        _record_selekt_flows(
            adapter, snapshot, ledger_delta, world_job_id=world_job_id, command=command, job_seqs=job_seqs
        )
    elif asset_id == "cem_libertyblue":
        _record_libertyblue_flows(
            adapter, snapshot, ledger_delta, world_job_id=world_job_id, command=command, job_seqs=job_seqs
        )
    elif asset_id == "cytiva_oligosynt":
        _record_oligosynt_flows(
            adapter, snapshot, ledger_delta, world_job_id=world_job_id, command=command, job_seqs=job_seqs
        )


# ------------------------------------------------------------------ shared numeric helpers


def _positive_map(values: Mapping[str, float], *, tol: float = _ZERO_TOL) -> dict[str, float]:
    return {str(k): float(v) for k, v in sorted(values.items()) if float(v) > tol}


def _well_amounts(well: Well) -> dict[str, float]:
    return {name: float(item.amount) for name, item in well.components.items() if float(item.amount) > 0.0}


def _add_maps(*maps: Mapping[str, float]) -> dict[str, float]:
    out: dict[str, float] = {}
    for mp in maps:
        for k, v in mp.items():
            val = float(v)
            if val:
                out[k] = out.get(k, 0.0) + val
    return out


def _small_molecule_conversion_pair(before: Well, after: Well) -> tuple[dict[str, float], dict[str, float]]:
    consumed: dict[str, float] = {}
    produced: dict[str, float] = {}
    for name in SYNTH_SMALL:
        diff = float(after.amount(name)) - float(before.amount(name))
        if diff < -_ZERO_TOL:
            consumed[name] = -diff
        elif diff > _ZERO_TOL:
            produced[name] = diff
    return consumed, produced


def _assert_small_stoichiometry(
    consumed: Mapping[str, float],
    produced: Mapping[str, float],
    *,
    context: str,
) -> None:
    a_out = float(consumed.get(SYNTH_A, 0.0))
    r_out = float(consumed.get(SYNTH_R, 0.0))
    ab_out = float(consumed.get(SYNTH_AB, 0.0))
    ab_in = float(produced.get(SYNTH_AB, 0.0))
    s_in = float(produced.get(SYNTH_S, 0.0))
    if abs(a_out - r_out) > _STOICH_TOL * max(1.0, a_out, r_out):
        raise AssertionError(f"Reaction stoichiometry mismatch ({context}): A_out={a_out}, R_out={r_out}")
    if abs((a_out + ab_out) - (ab_in + s_in)) > _STOICH_TOL * max(1.0, a_out + ab_out, ab_in + s_in):
        raise AssertionError(
            f"Reaction backbone mismatch ({context}): A_out+AB_out={a_out + ab_out}, AB_in+S_in={ab_in + s_in}"
        )


def _collect_job_lineage_seqs(
    world: LabWorld,
    device_id: str,
    lineage_op: str,
    prev_len: int,
) -> tuple[int, ...]:
    if world.lineage is None:
        return ()
    new_events = world.lineage.events[prev_len:]
    return tuple(ev.seq for ev in new_events if ev.instrument == device_id and ev.op == lineage_op)


def _diff_bridge_ledger(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for acct in ("waste", "system", "cartridge", "supplied"):
        b_map = before.get(acct, {})
        a_map = after.get(acct, {})
        delta: dict[str, float] = {}
        for key in set(b_map) | set(a_map):
            diff = float(a_map.get(key, 0.0)) - float(b_map.get(key, 0.0))
            if abs(diff) > 0.0:
                delta[str(key)] = diff
        out[acct] = delta
    return out


def _split_ledger_liquid_and_comps(bucket: Mapping[str, float]) -> tuple[float, dict[str, float]]:
    liquid_ul = float(bucket.get("liquid_ul", 0.0))
    comps = {k: float(v) for k, v in bucket.items() if k != "liquid_ul" and abs(float(v)) > 0.0}
    return liquid_ul, comps


def _current_tray_wells(adapter: Any) -> dict[str, tuple[str, Well]]:
    world: LabWorld = adapter._require_world()
    out: dict[str, tuple[str, Well]] = {}
    for slot_id in adapter._slot_ids:
        cid = world.occupant((adapter._device_id, slot_id))
        if cid is not None and world.has_carrier(cid):
            out[slot_id] = (cid, world.get_carrier(cid).plate.wells.get("A1", Well(0.0, 0.0)))
    return out


def _record_prep_internal_waste(
    world: LabWorld,
    *,
    device_id: str,
    world_job_id: str,
    kind: str,
    source: str,
    supplied_ul: float,
    washed_comps: Mapping[str, float],
    job_seqs: tuple[int, ...],
) -> None:
    vol = max(0.0, float(supplied_ul))
    comps = _positive_map(washed_comps)
    if vol <= _ZERO_TOL and not comps:
        return
    world.record_material_flow(
        device_id=device_id,
        job_id=world_job_id,
        kind=kind,
        source=source,
        target=f"{device_id}:waste",
        direction="internal",
        volume_ul=vol,
        components=comps,
        event_seqs=job_seqs,
    )


# ------------------------------------------------------------------ 85 Monowave & 87 Mya 4


def _record_in_place_reactor_flows(
    adapter: Any,
    snapshot: SynthesisJobAccountingSnapshot,
    *,
    world_job_id: str,
    job_seqs: tuple[int, ...],
) -> None:
    world: LabWorld = adapter._require_world()
    device_id: str = adapter._device_id
    after_tray = _current_tray_wells(adapter)
    seq_bound = False
    for slot_id, (cid, before_well) in sorted(snapshot.tray_wells.items()):
        after_entry = after_tray.get(slot_id)
        if after_entry is None or after_entry[0] != cid:
            continue
        after_well = after_entry[1]
        consumed, produced = _small_molecule_conversion_pair(before_well, after_well)
        if not consumed and not produced:
            continue
        _assert_small_stoichiometry(consumed, produced, context=f"{device_id}:{cid}")
        bind = job_seqs if not seq_bound else ()
        if consumed:
            world.record_material_flow(
                device_id=device_id,
                job_id=world_job_id,
                kind="reaction_consumed",
                source=cid,
                target=f"{device_id}:reaction",
                direction="out",
                components=consumed,
                event_seqs=bind,
            )
            seq_bound = True
        if produced:
            world.record_material_flow(
                device_id=device_id,
                job_id=world_job_id,
                kind="reaction_produced",
                source=f"{device_id}:reaction",
                target=cid,
                direction="in",
                components=produced,
                event_seqs=job_seqs if not seq_bound else (),
            )
            seq_bound = True


# ------------------------------------------------------------------ 86 Syrris Asia Discovery


def _record_asia_flows(
    adapter: Any,
    snapshot: SynthesisJobAccountingSnapshot,
    ledger_delta: Mapping[str, Mapping[str, float]],
    *,
    world_job_id: str,
    command: str,
    job_seqs: tuple[int, ...],
) -> None:
    world: LabWorld = adapter._require_world()
    device_id: str = adapter._device_id
    supplied_ul, _ = _split_ledger_liquid_and_comps(ledger_delta["supplied"])
    waste_ul, waste_comps_raw = _split_ledger_liquid_and_comps(ledger_delta["waste"])
    _, sys_delta = _split_ledger_liquid_and_comps(ledger_delta["system"])

    if command == "prime_pumps":
        _record_prep_internal_waste(
            world,
            device_id=device_id,
            world_job_id=world_job_id,
            kind="prime_waste",
            source=f"{device_id}:supply",
            supplied_ul=supplied_ul,
            washed_comps={},
            job_seqs=job_seqs,
        )
        return
    if command == "flush_reactor":
        _record_prep_internal_waste(
            world,
            device_id=device_id,
            world_job_id=world_job_id,
            kind="flush_waste",
            source=f"{device_id}:holdup",
            supplied_ul=supplied_ul,
            washed_comps=waste_comps_raw,
            job_seqs=job_seqs,
        )
        return

    after_tray = _current_tray_wells(adapter)
    input_slots = ("reservoir_a", "reservoir_b", "loop_a", "loop_b")
    drawn_ul = 0.0
    drawn_comps: dict[str, float] = {}
    for slot_id in input_slots:
        before_entry = snapshot.tray_wells.get(slot_id)
        after_entry = after_tray.get(slot_id)
        if before_entry is None or after_entry is None or before_entry[0] != after_entry[0]:
            continue
        b_well, a_well = before_entry[1], after_entry[1]
        vol_drawn = float(b_well.volume_ul) - float(a_well.volume_ul)
        if vol_drawn > _ZERO_TOL:
            drawn_ul += vol_drawn
        for comp in set(b_well.components) | set(a_well.components):
            diff = float(b_well.amount(comp)) - float(a_well.amount(comp))
            if diff > _ZERO_TOL:
                drawn_comps[comp] = drawn_comps.get(comp, 0.0) + diff

    collected_total_ul = 0.0
    collected_total_comps: dict[str, float] = {}
    collected_entries: list[tuple[str, float, dict[str, float]]] = []
    for slot_id, (cid, a_well) in sorted(after_tray.items()):
        if slot_id in input_slots:
            continue
        before_entry = snapshot.tray_wells.get(slot_id)
        b_well = before_entry[1] if (before_entry is not None and before_entry[0] == cid) else Well(0.0, 0.0)
        vol_added = float(a_well.volume_ul) - float(b_well.volume_ul)
        comp_added: dict[str, float] = {}
        for comp in set(b_well.components) | set(a_well.components):
            diff = float(a_well.amount(comp)) - float(b_well.amount(comp))
            if diff > _ZERO_TOL:
                comp_added[comp] = diff
                collected_total_comps[comp] = collected_total_comps.get(comp, 0.0) + diff
        if vol_added > _ZERO_TOL or comp_added:
            pos_vol = max(0.0, vol_added)
            collected_total_ul += pos_vol
            collected_entries.append((cid, pos_vol, comp_added))

    # Align only pure IEEE-754 Euler-loop summation rounding between (drawn_a+drawn_b+loops - collected)
    # and ledger_waste_ul (strictly bounded by 1e-9 relative; never masks real volume discrepancies).
    carrier_waste_ul = max(0.0, drawn_ul - collected_total_ul)
    if abs(carrier_waste_ul - waste_ul) <= 1e-9 * max(1.0, drawn_ul):
        effective_waste_ul = carrier_waste_ul
    else:
        effective_waste_ul = max(0.0, waste_ul)

    prior_residue = _positive_map(snapshot.prior_residue)
    holdup_after_raw: dict[str, float] = {}
    for comp in set(prior_residue) | set(sys_delta):
        val = float(prior_residue.get(comp, 0.0)) + float(sys_delta.get(comp, 0.0))
        if val > _ZERO_TOL:
            holdup_after_raw[comp] = val

    waste_comps = _positive_map(waste_comps_raw)
    rxn_consumed: dict[str, float] = {}
    rxn_produced: dict[str, float] = {}
    for name in SYNTH_SMALL:
        total_in = float(drawn_comps.get(name, 0.0)) + float(prior_residue.get(name, 0.0))
        total_out = (
            float(collected_total_comps.get(name, 0.0))
            + float(waste_comps.get(name, 0.0))
            + float(holdup_after_raw.get(name, 0.0))
        )
        diff = total_out - total_in
        if diff < -_ZERO_TOL:
            rxn_consumed[name] = -diff
        elif diff > _ZERO_TOL:
            rxn_produced[name] = diff

    if rxn_consumed or rxn_produced:
        _assert_small_stoichiometry(rxn_consumed, rxn_produced, context=f"{device_id}:{world_job_id}")

    seq_bound = False

    if prior_residue:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="carryover_release",
            source=f"{device_id}:holdup",
            target=f"{device_id}:flowpath",
            direction="in",
            components=prior_residue,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    if rxn_consumed:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="reaction_consumed",
            source=f"{device_id}:chip",
            target=f"{device_id}:reaction",
            direction="out",
            components=rxn_consumed,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    if rxn_produced:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="reaction_produced",
            source=f"{device_id}:reaction",
            target=f"{device_id}:chip",
            direction="in",
            components=rxn_produced,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    if effective_waste_ul > _ZERO_TOL or waste_comps:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="flow_waste",
            source=f"{device_id}:flowpath",
            target=f"{device_id}:waste",
            direction="out",
            volume_ul=effective_waste_ul,
            components=waste_comps,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    if holdup_after_raw:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="flowpath_holdup",
            source=f"{device_id}:flowpath",
            target=f"{device_id}:holdup",
            direction="out",
            components=holdup_after_raw,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    for cid, vol_added, comp_added in collected_entries:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="flow_collection",
            source=f"{device_id}:flowpath",
            target=cid,
            direction="internal",
            volume_ul=vol_added,
            components=comp_added,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True


# ------------------------------------------------------------------ 88 Biotage Selekt


def _record_selekt_flows(
    adapter: Any,
    snapshot: SynthesisJobAccountingSnapshot,
    ledger_delta: Mapping[str, Mapping[str, float]],
    *,
    world_job_id: str,
    command: str,
    job_seqs: tuple[int, ...],
) -> None:
    world: LabWorld = adapter._require_world()
    device_id: str = adapter._device_id
    supplied_ul, _ = _split_ledger_liquid_and_comps(ledger_delta["supplied"])
    _, waste_comps_raw = _split_ledger_liquid_and_comps(ledger_delta["waste"])
    _, cartridge_delta = _split_ledger_liquid_and_comps(ledger_delta["cartridge"])

    if command == "prime_lines":
        _record_prep_internal_waste(
            world,
            device_id=device_id,
            world_job_id=world_job_id,
            kind="prime_waste",
            source=f"{device_id}:mobile_phase",
            supplied_ul=supplied_ul,
            washed_comps={},
            job_seqs=job_seqs,
        )
        return
    if command == "flush_column":
        _record_prep_internal_waste(
            world,
            device_id=device_id,
            world_job_id=world_job_id,
            kind="flush_waste",
            source=f"{device_id}:cartridge",
            supplied_ul=supplied_ul,
            washed_comps=waste_comps_raw,
            job_seqs=job_seqs,
        )
        return

    after_tray = _current_tray_wells(adapter)
    sample_before = snapshot.tray_wells.get("sample")
    sample_after = after_tray.get("sample")
    sample_load_ul = 0.0
    if sample_before is not None and sample_after is not None and sample_before[0] == sample_after[0]:
        sample_load_ul = max(0.0, float(sample_before[1].volume_ul) - float(sample_after[1].volume_ul))

    collected_ul = 0.0
    fraction_entries: list[tuple[str, float, dict[str, float]]] = []
    for slot_id, (cid, a_well) in sorted(after_tray.items()):
        if slot_id == "sample":
            continue
        before_entry = snapshot.tray_wells.get(slot_id)
        b_well = before_entry[1] if (before_entry is not None and before_entry[0] == cid) else Well(0.0, 0.0)
        vol_added = max(0.0, float(a_well.volume_ul) - float(b_well.volume_ul))
        comp_added: dict[str, float] = {}
        for comp in set(b_well.components) | set(a_well.components):
            diff = float(a_well.amount(comp)) - float(b_well.amount(comp))
            if diff > _ZERO_TOL:
                comp_added[comp] = diff
        if vol_added > _ZERO_TOL or comp_added:
            collected_ul += vol_added
            fraction_entries.append((cid, vol_added, comp_added))

    uncollected_eluent_ul = max(0.0, float(supplied_ul) - collected_ul)
    prior_residue = _positive_map(snapshot.prior_residue)
    retained_comps: dict[str, float] = {}
    for comp in set(prior_residue) | set(cartridge_delta):
        rem = float(prior_residue.get(comp, 0.0)) + float(cartridge_delta.get(comp, 0.0))
        if rem > _ZERO_TOL:
            retained_comps[comp] = rem
    waste_comps = _positive_map(waste_comps_raw)

    seq_bound = False

    if prior_residue:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="carryover_release",
            source=f"{device_id}:cartridge",
            target=f"{device_id}:flowpath",
            direction="in",
            components=prior_residue,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    if collected_ul > _ZERO_TOL:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="mobile_phase_collected",
            source=f"{device_id}:mobile_phase",
            target=f"{device_id}:fractions",
            direction="in",
            volume_ul=collected_ul,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    if sample_load_ul > _ZERO_TOL or waste_comps:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="chromatography_waste",
            source=f"{device_id}:flowpath",
            target=f"{device_id}:waste",
            direction="out",
            volume_ul=sample_load_ul,
            components=waste_comps,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    if retained_comps:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="cartridge_retention",
            source=f"{device_id}:flowpath",
            target=f"{device_id}:cartridge",
            direction="out",
            components=retained_comps,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    if uncollected_eluent_ul > _ZERO_TOL:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="mobile_phase_waste",
            source=f"{device_id}:mobile_phase",
            target=f"{device_id}:waste",
            direction="internal",
            volume_ul=uncollected_eluent_ul,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    for cid, vol_added, comp_added in fraction_entries:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="fraction_collection",
            source=f"{device_id}:flowpath",
            target=cid,
            direction="internal",
            volume_ul=vol_added,
            components=comp_added,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True


# ------------------------------------------------------------------ 89 CEM Liberty Blue


def _record_libertyblue_flows(
    adapter: Any,
    snapshot: SynthesisJobAccountingSnapshot,
    ledger_delta: Mapping[str, Mapping[str, float]],
    *,
    world_job_id: str,
    command: str,
    job_seqs: tuple[int, ...],
) -> None:
    world: LabWorld = adapter._require_world()
    device_id: str = adapter._device_id
    supplied_ul, _ = _split_ledger_liquid_and_comps(ledger_delta["supplied"])
    _, waste_comps_raw = _split_ledger_liquid_and_comps(ledger_delta["waste"])
    _, sys_delta = _split_ledger_liquid_and_comps(ledger_delta["system"])

    if command == "prime_reagents":
        _record_prep_internal_waste(
            world,
            device_id=device_id,
            world_job_id=world_job_id,
            kind="prime_waste",
            source=f"{device_id}:supply",
            supplied_ul=supplied_ul,
            washed_comps={},
            job_seqs=job_seqs,
        )
        return
    if command == "clean_vessel":
        _record_prep_internal_waste(
            world,
            device_id=device_id,
            world_job_id=world_job_id,
            kind="clean_waste",
            source=f"{device_id}:vessel_residue",
            supplied_ul=supplied_ul,
            washed_comps=waste_comps_raw,
            job_seqs=job_seqs,
        )
        return
    if command != "start_synthesis":
        return

    after_tray = _current_tray_wells(adapter)
    seq_bound = False

    # 1. Per-bottle reagent consumption to waste.
    for slot_id in sorted(snapshot.tray_wells):
        if slot_id == "reaction_vessel":
            continue
        cid, b_well = snapshot.tray_wells[slot_id]
        after_entry = after_tray.get(slot_id)
        if after_entry is None or after_entry[0] != cid:
            continue
        a_well = after_entry[1]
        vol_used = max(0.0, float(b_well.volume_ul) - float(a_well.volume_ul))
        comps_used: dict[str, float] = {}
        for comp in set(b_well.components) | set(a_well.components):
            diff = float(b_well.amount(comp)) - float(a_well.amount(comp))
            if diff > _ZERO_TOL:
                comps_used[comp] = diff
        if vol_used > _ZERO_TOL or comps_used:
            world.record_material_flow(
                device_id=device_id,
                job_id=world_job_id,
                kind="reagent_waste",
                source=cid,
                target=f"{device_id}:waste",
                direction="out",
                volume_ul=vol_used,
                components=comps_used,
                event_seqs=job_seqs if not seq_bound else (),
            )
            seq_bound = True

    # 2. Solid-phase peptide chain conversion (and official_ops wall carryover/retention) in reaction_vessel.
    rv_before = snapshot.tray_wells.get("reaction_vessel")
    rv_after = after_tray.get("reaction_vessel")
    if rv_before is None or rv_after is None or rv_before[0] != rv_after[0]:
        return
    rv_id, b_well = rv_before
    a_well = rv_after[1]

    # In official_ops, carryover/retention applies iff done > 0 (reflected by non-empty sys_delta).
    carryover_applied = _positive_map(snapshot.prior_residue) if (getattr(adapter._station, "official_ops", False) and sys_delta) else {}
    retained: dict[str, float] = {}
    if getattr(adapter._station, "official_ops", False) and sys_delta:
        for comp in set(carryover_applied) | set(sys_delta):
            rem = float(carryover_applied.get(comp, 0.0)) + float(sys_delta.get(comp, 0.0))
            if rem > _ZERO_TOL:
                retained[comp] = rem

    spps_consumed: dict[str, float] = {}
    spps_produced: dict[str, float] = {}
    all_species = (set(b_well.components) | set(a_well.components) | set(carryover_applied) | set(retained)) & _PEPTIDE_SPECIES
    for comp in sorted(all_species):
        before_amt = float(b_well.amount(comp))
        # Recover pre-wall-retention / post-synthesis amount: final = post_rxn + carryover - retained.
        post_rxn_amt = float(a_well.amount(comp)) + float(retained.get(comp, 0.0)) - float(carryover_applied.get(comp, 0.0))
        diff = post_rxn_amt - before_amt
        if diff < -_ZERO_TOL:
            spps_consumed[comp] = -diff
        elif diff > _ZERO_TOL:
            spps_produced[comp] = diff

    if spps_consumed or spps_produced:
        sum_out = sum(spps_consumed.values())
        sum_in = sum(spps_produced.values())
        if abs(sum_out - sum_in) > _STOICH_TOL * max(1.0, sum_out, sum_in):
            raise AssertionError(
                f"Liberty Blue peptide site mismatch ({device_id}:{world_job_id}): out={sum_out}, in={sum_in}"
            )

    if spps_consumed:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="spps_consumed",
            source=rv_id,
            target=f"{device_id}:spps",
            direction="out",
            components=spps_consumed,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    if spps_produced:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="spps_produced",
            source=f"{device_id}:spps",
            target=rv_id,
            direction="in",
            components=spps_produced,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    if carryover_applied:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="carryover_release",
            source=f"{device_id}:vessel_residue",
            target=rv_id,
            direction="in",
            components=carryover_applied,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    if retained:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="vessel_residue_retained",
            source=rv_id,
            target=f"{device_id}:vessel_residue",
            direction="out",
            components=retained,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True


# ------------------------------------------------------------------ 90 Cytiva AKTA oligosynt


def _record_oligosynt_flows(
    adapter: Any,
    snapshot: SynthesisJobAccountingSnapshot,
    ledger_delta: Mapping[str, Mapping[str, float]],
    *,
    world_job_id: str,
    command: str,
    job_seqs: tuple[int, ...],
) -> None:
    world: LabWorld = adapter._require_world()
    device_id: str = adapter._device_id
    supplied_ul, _ = _split_ledger_liquid_and_comps(ledger_delta["supplied"])

    if command == "prime_amidites":
        _record_prep_internal_waste(
            world,
            device_id=device_id,
            world_job_id=world_job_id,
            kind="prime_waste",
            source=f"{device_id}:supply",
            supplied_ul=supplied_ul,
            washed_comps={},
            job_seqs=job_seqs,
        )
        return
    if command == "flush_acetonitrile":
        _record_prep_internal_waste(
            world,
            device_id=device_id,
            world_job_id=world_job_id,
            kind="flush_waste",
            source=f"{device_id}:supply",
            supplied_ul=supplied_ul,
            washed_comps={},
            job_seqs=job_seqs,
        )
        return
    if command != "start_synthesis":
        return

    after_tray = _current_tray_wells(adapter)
    seq_bound = False

    # 1. Per-bottle reagent consumption to waste.
    for slot_id in sorted(snapshot.tray_wells):
        if slot_id == "column":
            continue
        cid, b_well = snapshot.tray_wells[slot_id]
        after_entry = after_tray.get(slot_id)
        if after_entry is None or after_entry[0] != cid:
            continue
        a_well = after_entry[1]
        vol_used = max(0.0, float(b_well.volume_ul) - float(a_well.volume_ul))
        comps_used: dict[str, float] = {}
        for comp in set(b_well.components) | set(a_well.components):
            diff = float(b_well.amount(comp)) - float(a_well.amount(comp))
            if diff > _ZERO_TOL:
                comps_used[comp] = diff
        if vol_used > _ZERO_TOL or comps_used:
            world.record_material_flow(
                device_id=device_id,
                job_id=world_job_id,
                kind="reagent_waste",
                source=cid,
                target=f"{device_id}:waste",
                direction="out",
                volume_ul=vol_used,
                components=comps_used,
                event_seqs=job_seqs if not seq_bound else (),
            )
            seq_bound = True

    # 2. Solid-phase oligomer chain conversion in column.
    col_before = snapshot.tray_wells.get("column")
    col_after = after_tray.get("column")
    if col_before is None or col_after is None or col_before[0] != col_after[0]:
        return
    col_id, b_well = col_before
    a_well = col_after[1]

    oligo_consumed: dict[str, float] = {}
    oligo_produced: dict[str, float] = {}
    all_species = (set(b_well.components) | set(a_well.components)) & _OLIGO_SPECIES
    for comp in sorted(all_species):
        diff = float(a_well.amount(comp)) - float(b_well.amount(comp))
        if diff < -_ZERO_TOL:
            oligo_consumed[comp] = -diff
        elif diff > _ZERO_TOL:
            oligo_produced[comp] = diff

    if oligo_consumed or oligo_produced:
        sum_out = sum(oligo_consumed.values())
        sum_in = sum(oligo_produced.values())
        if abs(sum_out - sum_in) > _STOICH_TOL * max(1.0, sum_out, sum_in):
            raise AssertionError(
                f"Oligosynt chain site mismatch ({device_id}:{world_job_id}): out={sum_out}, in={sum_in}"
            )

    if oligo_consumed:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="oligo_consumed",
            source=col_id,
            target=f"{device_id}:oligo_synthesis",
            direction="out",
            components=oligo_consumed,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True

    if oligo_produced:
        world.record_material_flow(
            device_id=device_id,
            job_id=world_job_id,
            kind="oligo_produced",
            source=f"{device_id}:oligo_synthesis",
            target=col_id,
            direction="in",
            components=oligo_produced,
            event_seqs=job_seqs if not seq_bound else (),
        )
        seq_bound = True


__all__ = [
    "LEDGER_CONSUMED_PREFIX",
    "LEDGER_PRODUCED_PREFIX",
    "LEDGER_TEMP_DELTA_C",
    "SynthesisJobAccountingSnapshot",
    "capture_synthesis_job_snapshot",
    "committed_hook_temp_delta",
    "committed_reaction_temperature_c",
    "integrate_bench_reaction_pieces",
    "record_synthesis_job_material_flows",
    "register_synthesis_hook_world",
    "set_reaction_temperature_c",
]
