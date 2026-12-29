"""Dedicated LabWorld v2 material-flow accounting helpers for conversion adapters.

Covers:
- Asset 61 (``ignite`` / ``WorldNanoAssemblrAdapter``): syringe feed handoffs,
  ``CARGO <-> CARGO_IN`` encapsulation identity conversion, start/end/prep/abort
  waste outflows, dilution handoffs, and collection tube product handoffs.
- Asset 69 (``hte_96well_reactor`` / ``WorldHte96ReactorAdapter``): synthesis
  species conversions (``compound_A``, ``reagent_R``, ``product_AB``,
  ``side_product_S``) during ``run_reaction`` and ``cool_down``, plus internal
  sample handoffs via ``sample_well_to_plate``.

All helpers are strictly evaluator-only, gated on ``world.material_version >= 2``,
derive amounts solely from committed operation events (never from global
conservation residuals), and preserve ``material_version == 1`` replay behavior.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from labdojo.simulator import sample_state as ss
from labdojo.simulator.lab_world import LabWorld, TransactionReceipt
from labdojo.simulator.labware import Carrier, Well
from labdojo.simulator.physchem.constants import CARGO, CARGO_IN
from labdojo.simulator.synthesis.constants import (
    A as SYNTH_A,
    AB as SYNTH_AB,
    R as SYNTH_R,
    S as SYNTH_S,
)

SYNTHESIS_CONVERSION_SPECIES: tuple[str, ...] = (SYNTH_A, SYNTH_R, SYNTH_AB, SYNTH_S)
_EPS = 1e-15


def _well_amounts(well: Well | None) -> dict[str, float]:
    if well is None:
        return {}
    amounts: dict[str, float] = {}
    if float(well.dye_nmol) > 0.0:
        amounts[ss.DYE] = float(well.dye_nmol)
    for name, item in well.components.items():
        amt = float(item.amount)
        if amt > 0.0:
            amounts[name] = amounts.get(name, 0.0) + amt
    return amounts


def _drawn_from_well(before: Well, after: Well) -> tuple[float, dict[str, float]]:
    vol = max(0.0, float(before.volume_ul) - float(after.volume_ul))
    b_map = _well_amounts(before)
    a_map = _well_amounts(after)
    comps: dict[str, float] = {}
    for name, b_amt in b_map.items():
        diff = b_amt - a_map.get(name, 0.0)
        if diff > _EPS:
            comps[name] = diff
    return (vol if vol > _EPS else 0.0), comps


def _added_to_well(before: Well | None, after: Well | None) -> tuple[float, dict[str, float]]:
    b_vol = float(before.volume_ul) if before is not None else 0.0
    a_vol = float(after.volume_ul) if after is not None else 0.0
    vol = max(0.0, a_vol - b_vol)
    b_map = _well_amounts(before)
    a_map = _well_amounts(after)
    comps: dict[str, float] = {}
    for name, a_amt in a_map.items():
        diff = a_amt - b_map.get(name, 0.0)
        if diff > _EPS:
            comps[name] = diff
    return (vol if vol > _EPS else 0.0), comps


def _sum_waste_entries(waste_entries: Sequence[tuple[str, Well]]) -> tuple[float, dict[str, float]]:
    vol = 0.0
    comps: dict[str, float] = {}
    for _, wwell in waste_entries:
        wvol = float(wwell.volume_ul)
        if wvol > 0.0:
            vol += wvol
        for name, amt in _well_amounts(wwell).items():
            comps[name] = comps.get(name, 0.0) + amt
    return (vol if vol > _EPS else 0.0), {k: v for k, v in comps.items() if v > _EPS}


def record_ignite_material_flows(
    world: LabWorld,
    *,
    device_id: str,
    job_id: str,
    op: str,
    status: str,
    before_wells: Mapping[str, tuple[Carrier, str, Well]],
    after_wells: Mapping[str, tuple[Carrier, str, Well]],
    waste_entries: Sequence[tuple[str, Well]],
    event_seq: int | None = None,
) -> None:
    """Record committed Ignite microfluidic material flows on ``world`` (v2 only).

    When ``event_seq`` is provided, ``event_seqs=(event_seq,)`` completely
    replaces that existing lineage event's material accounting (waste volume
    and waste component receipts) so no boundary crossing is double-counted.
    """
    if world.material_version < 2:
        return

    event_seqs: tuple[int, ...] = (event_seq,) if event_seq is not None else ()
    waste_node = f"{device_id}:waste"
    mixer_node = f"{device_id}:mixer"
    encap_node = f"{device_id}:encapsulation"

    # Prep operations (prime_lines / purge_bubbles): syringes directly to waste.
    if op in ("prime_lines", "purge_bubbles"):
        waste_kind = f"{op}_waste"
        for port in ("aqueous", "organic"):
            if port not in before_wells or port not in after_wells:
                continue
            carrier, wname, b_well = before_wells[port]
            _, _, a_well = after_wells[port]
            d_vol, d_comps = _drawn_from_well(b_well, a_well)
            if d_vol > 0.0 or d_comps:
                world.record_material_flow(
                    device_id=device_id,
                    job_id=job_id,
                    kind=waste_kind,
                    source=f"{carrier.id}:{wname}",
                    target=waste_node,
                    direction="out",
                    volume_ul=d_vol,
                    components=d_comps,
                    event_seqs=event_seqs,
                )
        return

    # Formulation run (start_run): check whether any product was collected.
    col_before_entry = before_wells.get("collection")
    col_after_entry = after_wells.get("collection")
    col_added_vol, col_added_comps = (
        _added_to_well(col_before_entry[2], col_after_entry[2])
        if col_before_entry is not None and col_after_entry is not None
        else (0.0, {})
    )

    # Cancelled / failed / zero-collection run: all drawn aqueous & organic went to waste.
    if col_added_vol <= 0.0 and not col_added_comps:
        waste_kind = "aborted_run_waste" if status in ("cancelled", "stopped", "failed") else "waste"
        for port in ("aqueous", "organic"):
            if port not in before_wells or port not in after_wells:
                continue
            carrier, wname, b_well = before_wells[port]
            _, _, a_well = after_wells[port]
            d_vol, d_comps = _drawn_from_well(b_well, a_well)
            if d_vol > 0.0 or d_comps:
                world.record_material_flow(
                    device_id=device_id,
                    job_id=job_id,
                    kind=waste_kind,
                    source=f"{carrier.id}:{wname}",
                    target=waste_node,
                    direction="out",
                    volume_ul=d_vol,
                    components=d_comps,
                    event_seqs=event_seqs,
                )
        return

    assert col_after_entry is not None
    col_carrier, col_wname, _ = col_after_entry
    col_target = f"{col_carrier.id}:{col_wname}"

    # 1. Syringe feed handoffs into the microfluidic mixer (internal).
    mixer_in_comps: dict[str, float] = {}
    for port in ("aqueous", "organic"):
        if port not in before_wells or port not in after_wells:
            continue
        carrier, wname, b_well = before_wells[port]
        _, _, a_well = after_wells[port]
        d_vol, d_comps = _drawn_from_well(b_well, a_well)
        for name, amt in d_comps.items():
            mixer_in_comps[name] = mixer_in_comps.get(name, 0.0) + amt
        if d_vol > 0.0 or d_comps:
            world.record_material_flow(
                device_id=device_id,
                job_id=job_id,
                kind="feed_handoff",
                source=f"{carrier.id}:{wname}",
                target=mixer_node,
                direction="internal",
                volume_ul=d_vol,
                components=d_comps,
                event_seqs=event_seqs,
            )

    # 2. Optional inline dilution buffer handoff into collection tube (internal).
    dil_vol = 0.0
    dil_comps: dict[str, float] = {}
    if "dilution" in before_wells and "dilution" in after_wells:
        dil_carrier, dil_wname, dil_b = before_wells["dilution"]
        _, _, dil_a = after_wells["dilution"]
        dil_vol, dil_comps = _drawn_from_well(dil_b, dil_a)
        if dil_vol > 0.0 or dil_comps:
            world.record_material_flow(
                device_id=device_id,
                job_id=job_id,
                kind="dilution_handoff",
                source=f"{dil_carrier.id}:{dil_wname}",
                target=col_target,
                direction="internal",
                volume_ul=dil_vol,
                components=dil_comps,
                event_seqs=event_seqs,
            )

    # 3. Isolate post-mixer kept product vs start/end waste.
    kept_vol = max(0.0, col_added_vol - dil_vol)
    kept_comps: dict[str, float] = {}
    for name, amt in col_added_comps.items():
        net = amt - dil_comps.get(name, 0.0)
        if net > _EPS:
            kept_comps[name] = net

    waste_vol, waste_comps = _sum_waste_entries(waste_entries)

    # 4. CARGO <-> CARGO_IN identity conversion in the mixer (out + in sharing job_id).
    in_cargo = mixer_in_comps.get(CARGO, 0.0)
    in_cargo_in = mixer_in_comps.get(CARGO_IN, 0.0)
    post_cargo = kept_comps.get(CARGO, 0.0) + waste_comps.get(CARGO, 0.0)
    post_cargo_in = kept_comps.get(CARGO_IN, 0.0) + waste_comps.get(CARGO_IN, 0.0)

    conv_out: dict[str, float] = {}
    conv_in: dict[str, float] = {}
    if in_cargo - post_cargo > _EPS:
        conv_out[CARGO] = in_cargo - post_cargo
    elif post_cargo - in_cargo > _EPS:
        conv_in[CARGO] = post_cargo - in_cargo
    if in_cargo_in - post_cargo_in > _EPS:
        conv_out[CARGO_IN] = in_cargo_in - post_cargo_in
    elif post_cargo_in - in_cargo_in > _EPS:
        conv_in[CARGO_IN] = post_cargo_in - in_cargo_in

    if conv_out:
        world.record_material_flow(
            device_id=device_id,
            job_id=job_id,
            kind="conversion_consume",
            source=mixer_node,
            target=encap_node,
            direction="out",
            components=conv_out,
            event_seqs=event_seqs,
        )
    if conv_in:
        world.record_material_flow(
            device_id=device_id,
            job_id=job_id,
            kind="conversion_produce",
            source=encap_node,
            target=mixer_node,
            direction="in",
            components=conv_in,
            event_seqs=event_seqs,
        )

    # 5. Start/end waste leaving tracked carrier inventory (out).
    if waste_vol > 0.0 or waste_comps:
        world.record_material_flow(
            device_id=device_id,
            job_id=job_id,
            kind="waste",
            source=mixer_node,
            target=waste_node,
            direction="out",
            volume_ul=waste_vol,
            components=waste_comps,
            event_seqs=event_seqs,
        )

    # 6. Product handoff from mixer into collection tube (internal).
    if kept_vol > _EPS or kept_comps:
        world.record_material_flow(
            device_id=device_id,
            job_id=job_id,
            kind="product_handoff",
            source=mixer_node,
            target=col_target,
            direction="internal",
            volume_ul=kept_vol if kept_vol > _EPS else 0.0,
            components=kept_comps,
            event_seqs=event_seqs,
        )


def record_hte96_conversion_flows(
    world: LabWorld,
    *,
    device_id: str,
    job_id: str,
    carrier_id: str,
    well_name: str,
    before_well: Well,
    after_well: Well,
    species: Sequence[str] = SYNTHESIS_CONVERSION_SPECIES,
) -> None:
    """Record per-well chemical species conversion for HTE96 jobs on ``world`` (v2 only)."""
    if world.material_version < 2:
        return

    consumed: dict[str, float] = {}
    produced: dict[str, float] = {}
    for sp_name in species:
        delta = float(after_well.amount(sp_name)) - float(before_well.amount(sp_name))
        if delta < -_EPS:
            consumed[sp_name] = -delta
        elif delta > _EPS:
            produced[sp_name] = delta

    if not consumed and not produced:
        return

    well_ref = f"{carrier_id}:{well_name}"
    rxn_node = f"{device_id}:reaction"
    if consumed:
        world.record_material_flow(
            device_id=device_id,
            job_id=job_id,
            kind="conversion_consume",
            source=well_ref,
            target=rxn_node,
            direction="out",
            components=consumed,
        )
    if produced:
        world.record_material_flow(
            device_id=device_id,
            job_id=job_id,
            kind="conversion_produce",
            source=rxn_node,
            target=well_ref,
            direction="in",
            components=produced,
        )


def record_hte96_sample_handoff(
    world: LabWorld,
    *,
    device_id: str,
    receipt: TransactionReceipt,
    dst_before: Well | None,
) -> None:
    """Record an internal handoff row for ``WorldHte96ReactorAdapter.sample_well_to_plate``.

    Never binds ``event_seqs`` because ``receipt`` comes from a host
    ``LabWorld.transfer_liquid`` transaction.
    """
    if world.material_version < 2 or receipt.status != "completed":
        return

    src_id, src_well = receipt.source
    dst_id, dst_well = receipt.target
    delivered_ul = max(0.0, float(receipt.delivered_volume_ul))
    transferred: dict[str, float] = {}
    for item in receipt.component_receipts:
        if item.role != "transferred":
            continue
        amt = float(item.amount)
        if amt > _EPS:
            transferred[item.component] = transferred.get(item.component, 0.0) + amt

    if not transferred and world.has_carrier(dst_id):
        dst_carrier = world.get_carrier(dst_id)
        dst_after = world.clock.view(dst_carrier.plate).get(dst_well)
        _, transferred = _added_to_well(dst_before, dst_after)

    if delivered_ul <= _EPS and not transferred:
        return

    job_id = (
        f"{device_id}:sample:ev-{receipt.event_seq}"
        if receipt.event_seq is not None
        else f"{device_id}:sample:{receipt.time_us}"
    )
    world.record_material_flow(
        device_id=device_id,
        job_id=job_id,
        kind="sample_handoff",
        source=f"{src_id}:{src_well}",
        target=f"{dst_id}:{dst_well}",
        direction="internal",
        volume_ul=delivered_ul if delivered_ul > _EPS else 0.0,
        components=transferred,
    )


__all__ = [
    "SYNTHESIS_CONVERSION_SPECIES",
    "record_hte96_conversion_flows",
    "record_hte96_sample_handoff",
    "record_ignite_material_flows",
]
