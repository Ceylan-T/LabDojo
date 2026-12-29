"""Installed synthetic fixtures for the connected ring.

A rack travels on the line. A station fixture can reach a rack at its own
stop and a single external exchange point. Only the device's loader reaches
the indexed seats behind that point. These are simulation bindings, not
claims of mechanical access, calibration or installed vendor hardware.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType

from labdojo.simulator.transfer_station import FORMATS, RACK_INSERTS

from .transport import CARRIER_VERSION, DOCK_VERSION

DEEP_FORMAT = "kf_96_deep_well"
DEEP_PLATE = "deep_plate"
DEEP_DEVICE = "kingfisher_flex"
DEEP_SLOTS = ("sample", "wash", "elution")


@dataclass(frozen=True)
class Insert:
    seat: str
    name: str
    format: str


@dataclass(frozen=True)
class Rack:
    format: str
    inserts: tuple[Insert, ...]


@dataclass(frozen=True)
class Fixture:
    gripper: str
    format: str
    slots: tuple[str, ...]


# Empty examples occupy real, distinct rack pockets. The line transports
# the outer object and does not transfer the contents of any container.
RACKS = MappingProxyType({
    "vial_rack": Rack("sbs_vial_rack_48", (Insert("A1", "vial_1", "vial_2ml"),
                                         Insert("A2", "vial_2", "vial_2ml"))),
    "tube_rack": Rack("sbs_tube_rack_24", (Insert("A1", "tube_1", "screw_cap_tube"),)),
    "pan_tray": Rack("sbs_pan_tray", (Insert("A1", "tga_pan_1", "tga_pan"),
                                    Insert("A2", "dsc_pan_1", "tzero_hermetic_pan"),
                                    Insert("A3", "dvs_pan_1", "dvs_pan"))),
    "capillary_rack": Rack("sbs_capillary_rack", (Insert("A01", "capillary_1", "mp_capillary"),)),
    "xrd_rack": Rack("sbs_xrd_rack", (Insert("A01", "xrd_holder_1", "xrd_holder"),)),
})

# A whitelisted receiving seat does not grant direct access to all internal
# slots of the same format. The station and arm IDs are resolved per instance.
FIXTURES = MappingProxyType({
    "tube_decapper": Fixture("tube_gripper", "screw_cap_tube", ("tube",)),
    "agilent_1260sfc": Fixture("vial_gripper", "vial_2ml", ("D1B-A1",)),
    "agilent_1290infinity": Fixture("vial_gripper", "vial_2ml", ("D1B-A1",)),
    "agilent_hplc1260": Fixture("vial_gripper", "vial_2ml", ("1",)),
    "biotage_extrahera": Fixture("vial_gripper", "vial_2ml", ("A:A1",)),
    "thermo_orbitrapexploris": Fixture("vial_gripper", "vial_2ml", ("B:A1",)),
    "mt_mp70": Fixture("capillary_gripper", "mp_capillary", ("1",)),
    "rigaku_xrd": Fixture("holder_gripper", "xrd_holder", ("1",)),
    "sms_dvs": Fixture("pan_gripper", "dvs_pan", ("1",)),
    "ta_dsc2500": Fixture("pan_gripper", "tzero_hermetic_pan", ("1",)),
    "ta_tga5500": Fixture("pan_gripper", "tga_pan", ("1",)),
})

HOMES = MappingProxyType({item.name: (rack_id, item.seat, item.format)
                          for rack_id, rack in RACKS.items() for item in rack.inserts})
# Every real pocket is addressable, even if not occupied at startup.
POCKETS = frozenset(f"{rid}.{seat}" for rid, rack in RACKS.items() for seat in FORMATS[rack.format].well_names)
STAGING = MappingProxyType({**{key: rack.format for key, rack in RACKS.items()}, DEEP_PLATE: DEEP_FORMAT})
LINE_FORMATS = tuple(dict.fromkeys(STAGING.values()))


def entries(station):
    slots = DEEP_SLOTS if station == DEEP_DEVICE else FIXTURES[station].slots
    return [f"{station}.{slot}" for slot in slots]


def rack_formats(item_format):
    return [fmt for fmt in LINE_FORMATS if item_format in RACK_INSERTS.get(fmt, ())]


def stop_kind(version):
    return "dock" if version >= DOCK_VERSION else "bay"


def configure_ports(ports, order, *, version=CARRIER_VERSION):
    """Through lanes carry all outer formats. A spur only accepts commissioned handoffs."""
    stop = stop_kind(version)
    for station in order:
        if version >= DOCK_VERSION:
            ports[f"lane.{station}"]["accepts"].extend(LINE_FORMATS)
            ports[f"queue.{station}"]["accepts"].extend(LINE_FORMATS)
        if version < DOCK_VERSION or station == "manual":
            ports[f"dock.{station}"]["accepts"].extend(LINE_FORMATS)
    for station, fixture in FIXTURES.items():
        ports[f"{stop}.{station}"]["accepts"].extend(rack_formats(fixture.format))
        ports[f"exchange.{station}"] = {"accepts": [fixture.format]}
    ports[f"{stop}.{DEEP_DEVICE}"]["accepts"].append(DEEP_FORMAT)
    for name, fmt in STAGING.items():
        ports[f"staging.{name}"] = {"accepts": [fmt]}


def assign_fixtures(inputs, bindings, ports, fail):
    """Compile local paths after the layout's ordinary metered arm bindings."""
    from .connected import installed, station_arm

    config = installed()
    assets = {d.device_id: d.asset for d in inputs.devices}
    kind = stop_kind(inputs.task_version)
    docked = kind == "dock"
    for station in (*FIXTURES, DEEP_DEVICE):
        arm = station_arm(config, station, devices=assets)
        stop = f"{kind}.{station}"
        origin = f"lane.{station}" if docked else f"dock.{station}"
        outer = bindings.get("maglev_line" if docked else arm, {})
        move = outer.get("routes", [])
        if (assets.get(station) != station or assets.get(arm) != "pf400_z750" or station in bindings
                or (docked and arm in bindings) or outer.get("action") != "move_carrier"
                or [origin, stop] not in move or [stop, origin] not in move
                or ports.get(stop) != (kind, station)):
            fail("InvalidConfig", f"Missing or invalid local arm binding at {station}")
        duration = outer["duration_s"]
        if station == DEEP_DEVICE:
            source, load, unload = stop, "load_special", "unload_special"
        else:
            fixture = FIXTURES[station]
            source, load, unload = f"exchange.{station}", "load_item", "unload_item"
            homes = [f"{rid}.{seat}" for rid, seat, fmt in HOMES.values()
                     if fmt == fixture.format and RACKS[rid].format in rack_formats(fmt)]
            if (not fixture.gripper or not homes or ports.get(source) != ("exchange", station)
                    or any(ports.get(pid) != tuple(pid.split(".", 1)) for pid in homes)):
                fail("InvalidConfig", f"Unresolved fixture at {station}")
            bindings[arm] = {
                "routes_by_action": {**({} if docked else {"move_carrier": move}),
                                     "pick_item": [[pid, source] for pid in homes],
                                     "return_item": [[source, pid] for pid in homes]},
                "duration_s": duration, "costs": outer["costs"],
                "fixture": {"station": station, "gripper": fixture.gripper, "format": fixture.format},
            }
        targets = entries(station)
        if not targets or any(ports.get(pid) != (station, pid.split(".", 1)[1]) for pid in targets):
            fail("InvalidConfig", f"Missing indexed location at {station}")
        bindings[station] = {
            "routes_by_action": {load: [[source, pid] for pid in targets],
                                 unload: [[pid, source] for pid in targets]},
            "duration_s": duration, "costs": {"moves": 1, "actions": 1}, "station_arm": arm,
        }
