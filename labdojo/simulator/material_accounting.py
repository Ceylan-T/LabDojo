"""Host-only material accounting for declared device and clock boundaries.

Amounts are extensive and in the component's native unit. The simulator owns
material, the ledger only records physical events. There is no residual-to-flow
inference, including when a new or unrecognised clock hook runs.
"""

from __future__ import annotations

from collections.abc import Mapping
from math import fsum, isclose
from typing import Any

from labdojo.simulator import sample_state as ss
from labdojo.simulator.unified_lab_clock import _MATERIAL_LEDGER_KEY

# Reserved for internal clock settlement increments, kept out of user hook views.
CLOCK_ACCOUNT = _MATERIAL_LEDGER_KEY
LEDGER_CONSUMED_PREFIX = CLOCK_ACCOUNT + "/consumed/"
LEDGER_PRODUCED_PREFIX = CLOCK_ACCOUNT + "/produced/"
_LEDGER_SOURCES = frozenset((
    "physchem_inert_excipient_sorption", "domain_lnp_transfection",
    "domain_pellet_clock", "domain_culture_clock", CLOCK_ACCOUNT,
))


def growth_receipt(before: Any, after: Any) -> dict[str, float]:
    """Pair medium equivalents with new count at the existing growth rule.

    No credit is issued for unexplained creation, or for a change in any
    unrelated species. The independent total still detects unmatched edits.
    """
    if before is after:
        return {}
    from labdojo.simulator import sample_types
    consumed = before.amount(ss.MEDIUM) - after.amount(ss.MEDIUM)
    if consumed <= 0:
        return {}
    counts = {name: after.amount(name) - before.amount(name)
              for name in (ss.CELLS, sample_types.CELLS)}
    increases = {name: delta for name, delta in counts.items() if delta > 0}
    if not increases or not isclose(fsum(increases.values()), consumed, rel_tol=1e-12, abs_tol=1e-9):
        return {}
    return {ss.MEDIUM: -consumed, **increases}


def hook_receipt(hook_id: str, before: Any, after: Any) -> dict[str, float]:
    """Only the two explicitly supported pool changes have implicit receipts."""
    if hook_id == "domain_culture_clock":
        return growth_receipt(before, after)
    if hook_id == "domain_pellet_clock":
        from labdojo.simulator.cell_pelleting import POOLS
        shifts = {name: after.amount(name) - before.amount(name) for name in POOLS}
        if isclose(fsum(shifts.values()), 0.0, rel_tol=0.0, abs_tol=1e-9):
            return {k: v for k, v in shifts.items() if v}
    return {}


def clock_receipt(hook_id: str | None, before: Any, after: Any) -> dict[str, float]:
    """Map a built-in update (None) or a registered hook to internal ledger metrics."""
    changes = growth_receipt(before, after) if hook_id is None else hook_receipt(hook_id, before, after)
    kind = "redistribution" if hook_id == "domain_pellet_clock" else "growth"
    return clock_metrics(kind, changes) if changes else {}


def clock_flows(plate_id: str, ledger: Mapping[str, Any], time_us: int) -> list[dict[str, Any]]:
    """Convert per-well committed and projected counters into explicit flows.

    A clock account describes the interval since the plate entered this world.
    Re-reading a projection never posts it. At exit the final projection is kept.
    """
    rows: list[dict[str, Any]] = []
    for hook_id in sorted(ledger):
        for well, metrics in sorted(ledger[hook_id].items()):
            location = f"{plate_id}.{well}"

            def post(kind: str, counterparty: str, direction: str, values: dict[str, float]) -> None:
                if not values:
                    return
                src, dst = (counterparty, location) if direction == "in" else (location, counterparty)
                rows.append({
                    "device_id": "clock", "job_id": f"{hook_id}:{location}", "time_us": time_us,
                    "kind": kind, "source": src, "target": dst, "direction": direction,
                    "volume_ul": 0.0, "components": values, "event_seqs": (),
                })

            # A conversion hook may have a custom ID. Only its dedicated
            # counters represent material. Ordinary telemetry is never credit.
            for prefix, side, kind in ((LEDGER_CONSUMED_PREFIX, "out", "bench_reaction_consumed"),
                                       (LEDGER_PRODUCED_PREFIX, "in", "bench_reaction_produced")):
                post(kind, hook_id, side, {k[len(prefix):]: value for k, value in metrics.items()
                                           if k.startswith(prefix) and value > 0})
            if hook_id not in _LEDGER_SOURCES:
                continue
            if hook_id == "physchem_inert_excipient_sorption":
                # The signed net exchange is a check, not a third water transfer.
                for key, side in (("water_adsorbed_mg", "in"), ("water_released_mg", "out")):
                    if metrics.get(key, 0) > 0:
                        post("environment", "water_vapour", side, {"sorbed_water": metrics[key]})
            elif hook_id == "domain_lnp_transfection":
                amount = metrics.get("target_mrna_degraded_ng", 0.0)
                if amount > 0:
                    post("degradation", "degraded", "out", {"target_mrna": amount})
            else:
                for kind in ("growth", "redistribution"):
                    for side in ("out", "in"):
                        prefix = f"{kind}/{side}/"
                        amounts = {k[len(prefix):]: amount for k, amount in sorted(metrics.items())
                                   if k.startswith(prefix) and amount > 0}
                        post(kind, kind, side, amounts)
    return rows


def clock_metrics(kind: str, changes: Mapping[str, float]) -> dict[str, float]:
    return {f"{kind}/{'in' if delta > 0 else 'out'}/{name}": abs(delta)
            for name, delta in changes.items() if delta}


def flow_totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize tracked boundaries by direction, without mixing component units."""
    totals = {}
    for direction in ("in", "out", "internal"):
        selected = [row for row in rows if row["direction"] == direction]
        components: dict[str, list[float]] = {}
        for row in selected:
            for name, value in row["components"].items():
                components.setdefault(name, []).append(value)
        totals[direction] = {
            "volume_ul": fsum(row["volume_ul"] for row in selected),
            "components": {name: fsum(amounts) for name, amounts in sorted(components.items())},
        }
    return totals
