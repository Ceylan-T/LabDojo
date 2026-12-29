"""合成载板的单次计时交接。只抽象中转，不开放设备内部板位。"""

from labdojo.labworld import route_plan
from labdojo.labworld.catalog import _inventory
from labdojo.simulator.device_commands import ValidationError

from labdojo.cli import unified_metered as metered
from labdojo.cli.errors import SessionSealed, UnsupportedAction
from labdojo.cli.unified_family_registry import make_exec_err

DIRECT_DURATION_S = 1.25
_DEVICE = "direct"
_ACTION = "move_carrier"


def _movers(inventory, port, side):
    """Only published pickup/drop-off edges confer access, even for aliased ports."""
    devices, ports = inventory["devices"], inventory["ports"]
    owner = ports[port]["owner"]
    if devices.get(owner, {}).get("asset") == "plate_hotel":
        return set()
    return {edge["device"] for edge in inventory["routes"].values()
            if edge["action"] == _ACTION and edge[side] == port and edge["device"] in devices
            and edge["from"] in ports and edge["to"] in ports and edge["from"] != edge["to"]}


def _connection(inventory, src, dst):
    # Edge availability also tests the intermediate dock's occupancy. Only the
    # endpoint equipment and the actual pickup and delivery slots participate.
    pickup = _movers(inventory, src, "from")
    delivery = _movers(inventory, dst, "to")
    if not pickup or not delivery:
        return False, False
    ready = all(any(inventory["devices"][name]["available"] for name in group)
                for group in (pickup, delivery))
    return True, ready


def preview(inventory, carrier, to, remaining):
    """Use the normal route preview's format, identity, accessibility and budget rules."""
    if not isinstance(carrier, str) or carrier not in inventory["carriers"]:
        raise ValueError("Unknown carrier")
    if not isinstance(to, str) or to not in inventory["ports"]:
        raise ValueError("Unknown destination port")
    item = inventory["carriers"][carrier]
    src, dst = item["port"], to
    routes = {}
    devices = {_DEVICE: {"available": True}}
    if inventory.get("docked"):
        # Preserve each endpoint loader, including two handoffs on the same dock.
        for key, edge in inventory["routes"].items():
            action = edge["action"]
            if action in ("unload_plate", "unload_special") and edge["from"] == item["port"]:
                src = edge["to"]
            elif action in ("load_plate", "load_special") and edge["to"] == to:
                dst = edge["from"]
            else:
                continue
            name = edge["device"]
            devices[name] = inventory["devices"][name]
            routes[key] = edge
    elif item.get("kind") == "dedicated_plate":
        # Archived v8 dedicated plates use the table in front of the instrument.
        from .transport import DEEP_ACTIONS
        for name, spec in inventory["dedicated"].items():
            if item["format"] not in spec["formats"]:
                continue
            if src in spec["entries"]:
                src = spec["bay"]
            if dst in spec["entries"]:
                dst = spec["bay"]
            devices[name] = inventory["devices"][name]
            routes.update({key: edge for key, edge in inventory["routes"].items()
                           if edge["device"] == name and edge["action"] in DEEP_ACTIONS})
    if src in inventory["ports"] and src != dst:
        allowed, ready = _connection(inventory, src, dst)
        if allowed:
            devices[_DEVICE]["available"] = ready
            routes[_DEVICE] = {"device": _DEVICE, "action": _ACTION, "from": src, "to": dst,
                               "duration_s": DIRECT_DURATION_S, "available": ready}
    # This single-edge view is local to the read-only planner. The installed
    # devices, bindings and session snapshots are never edited.
    view = {**inventory, "routes": routes, "devices": devices}
    return route_plan.preview(view, carrier, to, remaining)


def _admit(state, ledger, carrier, to):
    if state.get("transport_mode") != _DEVICE:
        raise UnsupportedAction("Direct transport is disabled", "check the session transport mode")
    if state.get("sealed"):
        raise SessionSealed()
    if not isinstance(carrier, str) or carrier not in state["carriers"]:
        raise ValidationError("carrier", "Unknown carrier", "use list --kind carriers")
    slots = state["slots"]
    if not isinstance(to, str) or to not in slots:
        raise ValidationError("to", "Unknown destination port", "use list --kind ports")
    item = state["carriers"][carrier]
    src = item["port_id"]
    if (not item["confirmed"] or item["uncertain"] or item["id"] != carrier
            or src not in slots or slots[src]["occupant"] != carrier or item["slot"] != slots[src]["slot"]):
        raise make_exec_err("CommandRejected", "Unconfirmed carrier", "confirm its position")
    if src == to:
        raise make_exec_err("CommandRejected", "Carrier already at destination", "choose a different port")
    for pid in (src, to):
        formats = slots[pid]["accepts"]
        if formats and item["format"] not in formats:
            raise make_exec_err("WrongFormat", "Carrier format not accepted", "use a compatible port")
    inventory = _inventory(state)
    if "handling" in inventory:
        from .carrier_rules import refusal
        reason = refusal(state, carrier, _DEVICE, _ACTION, src, to)
        if reason:
            raise make_exec_err("CommandRejected", reason, "check list --kind carriers")
    allowed, ready = _connection(inventory, src, to)
    if not allowed:
        raise make_exec_err("CommandRejected", "No direct handoff at this port", "check the published routes")
    if not ready:
        raise make_exec_err("DeviceBusy", "Handoff equipment unavailable", "wait or recover before retrying")
    if slots[to]["occupant"] is not None or not slots[to]["available"]:
        raise make_exec_err("PositionOccupied", "Destination is unavailable", "choose a free port")
    config = {"duration_s": DIRECT_DURATION_S, "costs": {"actions": 1, "moves": 1}}
    admission = metered.admit_ports(state, ledger, config, src, to)
    if not inventory["carriers"][carrier]["available"] or not inventory["ports"][to]["available"]:
        raise make_exec_err("CommandRejected", "Handoff port unavailable", "check access and active jobs")
    return admission


def execute(session, snapshot, carrier, to):
    if session.unified_session.public_manifest.get("transport_mode") != _DEVICE:
        raise UnsupportedAction("Direct transport is disabled", "check the session transport mode")
    admission = _admit(snapshot, session, carrier, to)
    return metered.execute_admitted(session, _DEVICE, _ACTION, {"carrier": carrier, "to": to}, admission)


def project(proj, carrier, to):
    admission = _admit(proj.state, proj, carrier, to)
    return metered.project_admitted(proj, _DEVICE, _ACTION, {"carrier": carrier, "to": to}, admission)
