"""Committed material-flow accounting helpers for LabWorld sampling and synthesis adapters.

Records only actual committed liquid/component boundary crossings relative to tracked
``LabWorld`` carriers when ``world.material_version >= 2``. Never infers flows from
global conservation residuals and never mutates public device views.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from labdojo.simulator import sample_state
from labdojo.simulator.lab_world import LabWorld
from labdojo.simulator.labware import Well


def material_flows_enabled(world: LabWorld) -> bool:
    """Return True only when ``world`` enables v2+ material-flow accounting."""
    return int(getattr(world, "material_version", 1)) >= 2


def well_ref(carrier_id: str, well_name: str) -> str:
    """Format a canonical tracked carrier-well endpoint identifier."""
    return f"{carrier_id}:{well_name}"


def component_amounts(
    components: Mapping[str, Any] | None = None,
    *,
    dye_nmol: float = 0.0,
) -> dict[str, float]:
    """Extract positive native-unit component amounts, including ``sample_state.DYE``."""
    out: dict[str, float] = {}
    dye = float(dye_nmol)
    if dye > 0.0:
        out[sample_state.DYE] = dye
    for name, item in (components or {}).items():
        amt = float(item.amount) if hasattr(item, "amount") else float(item)
        if amt > 0.0:
            out[str(name)] = out.get(str(name), 0.0) + amt
    return out


def record_draw_outflow(
    world: LabWorld,
    *,
    device_id: str,
    job_id: str,
    kind: str,
    carrier_id: str,
    well_name: str,
    target: str,
    volume_ul: float,
    taken_components: Mapping[str, Any] | None = None,
    dye_nmol: float = 0.0,
    event_seqs: Iterable[int] = (),
) -> None:
    """Record a committed draw leaving a tracked carrier well."""
    if not material_flows_enabled(world):
        return
    comps = component_amounts(taken_components, dye_nmol=dye_nmol)
    vol = float(volume_ul)
    if vol <= 0.0 and not comps:
        return
    world.record_material_flow(
        device_id=device_id,
        job_id=job_id,
        kind=kind,
        source=well_ref(carrier_id, well_name),
        target=target,
        direction="out",
        volume_ul=vol,
        components=comps,
        event_seqs=event_seqs,
    )


def record_well_drain_outflow(
    world: LabWorld,
    *,
    device_id: str,
    job_id: str,
    kind: str,
    carrier_id: str,
    well_name: str,
    target: str,
    well: Well,
    event_seqs: Iterable[int] = (),
) -> None:
    """Record a committed full drain of a settled tracked carrier well."""
    if not material_flows_enabled(world):
        return
    record_draw_outflow(
        world,
        device_id=device_id,
        job_id=job_id,
        kind=kind,
        carrier_id=carrier_id,
        well_name=well_name,
        target=target,
        volume_ul=float(well.volume_ul),
        taken_components=well.components,
        dye_nmol=float(well.dye_nmol),
        event_seqs=event_seqs,
    )


def record_split_drain_outflows(
    world: LabWorld,
    *,
    device_id: str,
    job_id: str,
    carrier_id: str,
    well_name: str,
    well: Well,
    retained_kind: str,
    retained_target: str,
    retained_components: Mapping[str, float] | None,
    waste_kind: str,
    waste_target: str,
) -> None:
    """Record a committed flow-cell drain split between surface retention and waste without double counting."""
    if not material_flows_enabled(world):
        return
    total_comps = component_amounts(well.components, dye_nmol=float(well.dye_nmol))
    retained_pos: dict[str, float] = {}
    waste_comps = dict(total_comps)
    for name, raw_amt in (retained_components or {}).items():
        amt = float(raw_amt)
        if amt <= 0.0:
            continue
        avail = waste_comps.get(name, 0.0)
        actual_retained = min(amt, avail)
        if actual_retained > 0.0:
            retained_pos[name] = actual_retained
            rem = avail - actual_retained
            if rem > 0.0:
                waste_comps[name] = rem
            else:
                waste_comps.pop(name, None)
    src = well_ref(carrier_id, well_name)
    if retained_pos:
        world.record_material_flow(
            device_id=device_id,
            job_id=job_id,
            kind=retained_kind,
            source=src,
            target=retained_target,
            direction="out",
            volume_ul=0.0,
            components=retained_pos,
        )
    vol = float(well.volume_ul)
    if vol > 0.0 or waste_comps:
        world.record_material_flow(
            device_id=device_id,
            job_id=job_id,
            kind=waste_kind,
            source=src,
            target=waste_target,
            direction="out",
            volume_ul=vol,
            components=waste_comps,
        )


def record_external_inflow(
    world: LabWorld,
    *,
    device_id: str,
    job_id: str,
    kind: str,
    source: str,
    carrier_id: str,
    well_name: str,
    volume_ul: float,
    components: Mapping[str, Any] | None = None,
    dye_nmol: float = 0.0,
    event_seqs: Iterable[int] = (),
) -> None:
    """Record a committed external reagent/product input entering a tracked carrier well."""
    if not material_flows_enabled(world):
        return
    comps = component_amounts(components, dye_nmol=dye_nmol)
    vol = float(volume_ul)
    if vol <= 0.0 and not comps:
        return
    world.record_material_flow(
        device_id=device_id,
        job_id=job_id,
        kind=kind,
        source=source,
        target=well_ref(carrier_id, well_name),
        direction="in",
        volume_ul=vol,
        components=comps,
        event_seqs=event_seqs,
    )


__all__ = [
    "component_amounts",
    "material_flows_enabled",
    "record_draw_outflow",
    "record_external_inflow",
    "record_split_drain_outflows",
    "record_well_drain_outflow",
    "well_ref",
]
