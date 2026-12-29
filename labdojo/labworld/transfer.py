"""Translate one destination request into metered plate movements under the session lock."""
from labdojo.cli import unified_metered
from labdojo.cli.errors import UnsupportedAction
from labdojo.cli.unified_family_registry import make_exec_err
from labdojo.cli.units import to_microseconds, to_seconds
from labdojo.simulator.device_commands import ValidationError

from . import transport


def arguments(snapshot, tokens):
    if snapshot.get("transport_mode") not in ("auto", "direct"):
        raise UnsupportedAction("Destination transfers are disabled", "use lab path and call each listed device")
    if (len(tokens) != 3 or tokens[1] != "--to" or any(
            not word or len(word) > 1024 or word.startswith("-") or not word.isprintable()
            or any(char.isspace() for char in word) for word in (tokens[0], tokens[2]))):
        usage = transport.usage(snapshot.get("task_version"))
        noun = "a carrier" if usage == transport.CARRIER_USAGE else "a plate"
        raise ValidationError("arguments", f"Expected {noun} and one destination", usage)
    return {"carrier": tokens[0], "to": tokens[2]}


def _admit(snapshot, ledger, carrier, to):
    if snapshot.get("transport_mode") not in ("auto", "direct"):
        raise UnsupportedAction("Destination transfers are disabled", "check help lab")
    if transport.carriers_enabled(snapshot.get("layout_id"), snapshot.get("task_version")):
        from .carrier_rules import resolve_source
        try:
            carrier = resolve_source(snapshot, carrier)
        except ValueError as exc:
            raise ValidationError("carrier", str(exc), "use list --kind carriers") from None
    if carrier not in snapshot["carriers"]:
        raise ValidationError("carrier", "Unknown plate", "use list --kind plates")
    try:
        plan = transport.trip(snapshot, carrier, to)
    except ValueError as exc:
        raise ValidationError("to", str(exc), "use lab stations or specify an exact port") from None
    src, dst = plan["from"], plan["to"]
    item = snapshot["carriers"][carrier]
    if not src:
        noun = "Carrier" if item.get("kind") else "Plate"
        raise make_exec_err("CommandRejected", noun + " position is unconfirmed", "confirm the position first")
    if not plan["moves"] and src == dst:
        return plan
    if item.get("kind") == "rack":
        from .carrier_rules import packed
        if not packed(snapshot, carrier):
            raise make_exec_err("CommandRejected", "The rack has an absent or unconfirmed item",
                                "return each item to its original pocket with transfer ID --to home")
        if snapshot["slots"][dst]["owner"] in snapshot["devices"]:
            from .carrier_setup import stop_kind
            stop = stop_kind(snapshot["task_version"])
            raise make_exec_err("WrongFormat", f"An outer rack stops at the station {stop}",
                                f"use an explicit {stop} port or select an occupied rack pocket")
    port = snapshot["slots"][dst]
    if port["accepts"] and snapshot["carriers"][carrier]["format"] not in port["accepts"]:
        text = "Incompatible carrier format" if item.get("kind") else "Incompatible plate format"
        raise make_exec_err("WrongFormat", text, "use a compatible port")
    if plan["blocked"] == "no_route":
        raise make_exec_err("CommandRejected", f"No {plan['transport_mode']} route from {src} to {dst}",
                            "check lab stations and lab routes for installed entries")
    if port["occupant"] is not None:
        fix = "clear the destination or choose a free port"
        if dst.startswith("dock.") and transport.docking_enabled(snapshot.get("layout_id"), snapshot.get("task_version")):
            queue = "queue." + dst.removeprefix("dock.")
            if queue in snapshot["slots"] and transport.trip(snapshot, carrier, queue)["available"]:
                fix = f"clear the dock or wait off the lane at {queue}"
        raise make_exec_err("PositionOccupied", f"{dst} is occupied", fix)
    # Hold the same session lock across planning and execution. No budget is
    # reserved twice. Every completed hop still uses the native accounting.
    ledger.require_budget({"actions": plan["moves"], "moves": plan["moves"]})
    ledger.require_time_target(snapshot["time_us"] + to_microseconds(plan["duration_s"]))
    if not plan["available"]:
        for pid in (src, dst):
            slot = snapshot["slots"][pid]
            host = snapshot["devices"].get(slot["owner"])
            if host and (host["state"] != "idle" or host.get("active_job")):
                fault = "DeviceFaulted" if host["state"] == "faulted" else "DeviceBusy"
                raise make_exec_err(fault, f"{pid} is unavailable", "wait or recover before retrying")
            if slot["require_access_open"] and not slot["access_open"]:
                raise make_exec_err("CommandRejected", f"{pid} is closed", "open the port before transferring")
        raise make_exec_err("CommandRejected", "No available route", "check occupancy, access and mover status")
    return plan


def _result(plan, steps, elapsed_us):
    return {"carrier": plan["carrier"], "transport_mode": plan["transport_mode"], "from": plan["from"],
            "to": steps[-1]["to"] if steps else plan["from"], "steps": steps,
            "moves": len(steps), "duration_s": to_seconds(elapsed_us)}


def _next_hop(session, initial, carrier, hop):
    """Refresh an unhosted ring segment without projecting every instrument.

    Device entries, including doors and internal slots, keep the full public
    check. Only the immutable layout and format come from the initial plan.
    """
    us = session.unified_session
    ports = (hop["from"], hop["to"])
    if hop["device"] == "direct" or hop["action"] != "move_carrier" or any(
        initial["slots"][pid]["owner"] in us.adapters or initial["slots"][pid]["require_access_open"]
        for pid in ports
    ):
        return session.public_snapshot()
    mover = hop["device"]
    adapter = us.adapters[mover]
    state = adapter.inspect().get("state", "idle")
    if getattr(adapter, "active_job_id", None) is not None:
        state = "busy"
    device = {**initial["devices"][mover], "state": state}
    slots = {pid: {**initial["slots"][pid],
                   **unified_metered.slot_flags(us.world.slot_status(us.port_to_slot[pid]))}
             for pid in ports}
    def current(cid):
        record = us.slot_index.carrier_record(cid)
        return {**initial["carriers"][cid], "port_id": us.slot_to_port.get(record.slot),
                "slot": list(record.slot) if record.slot else None, "state": record.state,
                "confirmed": record.state == "occupied" and record.slot is not None,
                "uncertain": record.state == "uncertain"}

    item = current(carrier)
    subset = {carrier: item}
    if item.get("kind") == "rack":
        for pocket, cid in item["members"].items():
            pid = f"{carrier}.{pocket}"
            seat = us.port_to_slot[pid]
            slots[pid] = {**initial["slots"][pid], **unified_metered.slot_flags(us.world.slot_status(seat))}
            subset[cid] = current(cid)
    return {"time_us": us.world.time_us, "slots": slots, "carriers": subset, "devices": {mover: device},
            "layout_id": initial.get("layout_id"), "task_version": initial.get("task_version")}


def run(ledger, snapshot, args, *, live_out=None):
    """Execute or project identical routes. Only a live ledger can consult hardware state."""
    plan = _admit(snapshot, ledger, **args)
    initial = snapshot
    start = snapshot["time_us"]
    steps = []
    live = live_out is not None
    direct = plan["transport_mode"] == "direct"
    if direct:
        from . import direct as handoff
    for hop in plan["steps"]:
        # Recheck actual access and custody after each passage of simulated time.
        carrier = hop.get("carrier", plan["carrier"])
        hop_start = ledger.exact_time() if live else ledger.time_us
        try:
            if live and steps:
                snapshot = _next_hop(ledger, initial, carrier, hop)
            if snapshot["carriers"][carrier]["port_id"] != hop["from"]:
                if "kind" in snapshot["carriers"][carrier]:
                    raise make_exec_err("CommandRejected", "Carrier changed location", "check list --kind carriers")
                raise make_exec_err("CommandRejected", "Plate changed location", "check list --kind plates")
            if direct and hop["device"] == "direct":
                receipt = (handoff.execute(ledger, snapshot, carrier, hop["to"]) if live
                           else handoff.project(ledger, carrier, hop["to"]))
            else:
                op = (hop["device"], hop["action"], {"carrier": carrier, "to": hop["to"]})
                receipt = (unified_metered.execute(ledger, snapshot, *op) if live
                           else unified_metered.project(ledger, *op))
        except Exception:
            # Leave custody where the native operation stopped. A failed arrival
            # may have spent time without completing a handoff.
            if live and (steps or ledger.exact_time() > start):
                progress = _result(plan, steps, ledger.exact_time() - start)
                locations = ledger.public_snapshot()["carriers"]
                position = locations[plan["carrier"]]
                if "rack" in position:
                    rack = locations[position["rack"]]
                    progress.update(rack=position["rack"], rack_port=rack["port_id"] if rack["confirmed"] else None,
                                    failed_carrier=carrier)
                progress.update(destination=plan["to"], failed_step=len(steps) + 1,
                                failed_duration_s=to_seconds(ledger.exact_time() - hop_start),
                                to=position["port_id"] if position["confirmed"] else None)
                live_out["side_effects"] = {"transfer": progress}
            raise
        steps.append({**hop, "time_s": receipt["time_s"]})
    return _result(plan, steps, (ledger.exact_time() if live else ledger.time_us) - start)
