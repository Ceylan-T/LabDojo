"""Public custody and interlocks shared by route discovery, dry runs and live calls."""

from __future__ import annotations

from .carrier_setup import (
    DEEP_DEVICE, DEEP_FORMAT, DEEP_PLATE, FIXTURES, HOMES, POCKETS, RACKS, entries, rack_formats, stop_kind,
)
from .transport import CARRIER_VERSION, DEEP_ACTIONS, INDEX_ACTIONS, PICK_ACTIONS, docking_enabled


def annotate(devices, carriers, *, version=CARRIER_VERSION):
    """Describe fixed ownership separately from current occupancy, derived from slots."""
    for rid, rack in RACKS.items():
        carriers[rid].update(kind="rack", staging=f"staging.{rid}",
                             members={item.seat: item.name for item in rack.inserts})
    for cid, (rid, seat, _) in HOMES.items():
        carriers[cid].update(kind="insert", rack=rid, home=f"{rid}.{seat}")
    carriers[DEEP_PLATE].update(kind="dedicated_plate", staging=f"staging.{DEEP_PLATE}")
    stop = stop_kind(version)
    for name, fixture in FIXTURES.items():
        arm = devices[name].get("station_arm")
        if not arm:
            continue
        devices[name]["handling"] = {
            "arm": arm, "gripper": fixture.gripper, "formats": [fixture.format],
            "rack_formats": rack_formats(fixture.format), stop: f"{stop}.{name}",
            "interface": f"exchange.{name}", "entries": entries(name),
        }


def matched_fixture(name, devices, *, version=CARRIER_VERSION):
    """Check the gripper installed on this arm, not a capability of all PF400s."""
    stop = stop_kind(version)
    spec = FIXTURES.get(name)
    station = devices.get(name, {})
    binding = station.get("handling", {})
    arm = binding.get("arm")
    mover = devices.get(arm, {})
    if not spec or not arm or not spec.gripper:
        return False
    return (station.get("asset") == name and station.get("station_arm") == arm
            and mover.get("asset") == "pf400_z750"
            and mover.get("fixture") == {"station": name, "gripper": spec.gripper, "format": spec.format}
            and binding.get("gripper") == spec.gripper and binding.get("formats") == [spec.format]
            and binding.get("rack_formats") == rack_formats(spec.format)
            and binding.get("interface") == f"exchange.{name}" and binding.get(stop) == f"{stop}.{name}"
            and binding.get("entries") == entries(name))


def _confirmed(state, cid, pid):
    carrier = state["carriers"].get(cid, {})
    port = state["slots"].get(pid, {})
    return (carrier.get("confirmed") and carrier.get("port_id") == pid
            and port.get("occupant") == cid and not port.get("blocked")
            and port.get("confirmed") and port.get("slot") == carrier.get("slot"))


def packed(state, rid):
    """An away, uncertain, misplaced or unconfirmed insert locks the outer transfer."""
    rack = RACKS[rid]
    return (state["carriers"][rid]["format"] == rack.format
            and all(_confirmed(state, item.name, f"{rid}.{item.seat}")
                    and state["carriers"][item.name]["format"] == item.format for item in rack.inserts))


def resolve_source(snapshot, text):
    if text in snapshot["carriers"]:
        if text in POCKETS:
            raise ValueError("Ambiguous carrier and rack pocket. Assign a distinct carrier ID")
        return text
    owner, sep, seat = text.partition(".")
    if sep and owner in RACKS:
        slot = snapshot["slots"].get(text, {})
        if (cid := slot.get("occupant")) in HOMES and HOMES[cid][:2] == (owner, seat) and _confirmed(snapshot, cid, text):
            return cid
        raise ValueError("Choose an occupied, confirmed rack pocket or use the item ID")
    raise ValueError("Unknown carrier. Check list --kind carriers")


def _idle(device):
    return device.get("state") == "idle" and not device.get("active_job")


def refusal(state, cid, mover, action, src, dst):
    """Return a public refusal for the physical leg, independent of command syntax."""
    carriers, devices, slots = state["carriers"], state["devices"], state["slots"]
    fmt = carriers[cid]["format"]
    if action == "move_carrier":
        if cid in HOMES:
            return "A loose item cannot travel on the ring"
        if cid in RACKS and not packed(state, cid):
            return "Return all items to their confirmed home pockets before moving the rack"
        return None
    version = state.get("task_version", CARRIER_VERSION)
    if (docking_enabled(state.get("layout_id"), version)
            and action in DEEP_ACTIONS | {"load_plate", "unload_plate"}):
        arm = devices[mover].get("station_arm")
        if not arm or not _idle(devices.get(arm, {})):
            return "The local station arm must be present and idle at the dock"
    if action in DEEP_ACTIONS:
        if mover != DEEP_DEVICE or cid != DEEP_PLATE or fmt != DEEP_FORMAT:
            return "Use the installed dedicated plate and loader"
        return None
    if action not in PICK_ACTIONS | INDEX_ACTIONS:
        return None
    if cid not in HOMES:
        return "Select a registered insert"
    rid, seat, expected = HOMES[cid]
    exchange = dst if action in ("pick_item", "unload_item") else src
    if not exchange.startswith("exchange."):
        return "A fixture needs its local exchange point"
    name = exchange.removeprefix("exchange.")
    station = devices.get(name, {})
    binding = station.get("handling", {})
    arm = binding.get("arm")
    fixture = FIXTURES.get(name)
    if not matched_fixture(name, devices, version=version) or mover != (arm if action in PICK_ACTIONS else name):
        return "No compatible gripper within reach of this exchange point"
    if (fmt != expected or fmt != fixture.format or fmt not in binding["formats"]
            or carriers[rid]["format"] != RACKS[rid].format
            or carriers[rid]["format"] not in binding["rack_formats"]
            or carriers[rid]["format"] not in rack_formats(fmt)):
        return "Incompatible insert, rack or fixture"
    stop = stop_kind(version)
    if not _idle(station) or not _idle(devices[arm]) or not _confirmed(state, rid, binding[stop]):
        return f"The original rack must be in the {stop} with the station and arm idle"
    home = f"{rid}.{seat}"
    if action == "pick_item":
        if src != home or not _confirmed(state, cid, home):
            return "Select the original occupied pocket"
    elif not slots[home]["available"] or slots[home]["occupant"] is not None:
        return "The original pocket is unavailable"
    if action == "return_item" and dst != home:
        return "Return the item to its original pocket"
    if action in INDEX_ACTIONS:
        target = dst if action == "load_item" else src
        if target not in binding["entries"] or slots[target]["owner"] != name:
            return "Select a configured device entry"
    return None
