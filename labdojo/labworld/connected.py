"""Expand the installed maglev workcell into an explicit, metered ring of stations.

Only the order of the existing docks is reused. Spacing, timing and extra arms
are synthetic. A position in front of a device is never an instrument slot.
"""

from __future__ import annotations

from pathlib import Path
import tomllib

from . import CONNECTED_LAYOUT_ID, FULL_LAYOUT_ID
from .transport import CARRIER_VERSION, DECK_VERSION, DOCK_VERSION, NAMED_VERSION, R1_VERSION

FLEX_ARM = "arm_opentrons_flex"

_LAYOUTS = Path(__file__).resolve().parent / "layouts"
_TRACK = _LAYOUTS / "maglev_line_multi_plate.toml"
_PLATE = "microplate_96"
_LINE = "maglev_line"
_FEEDER = "planar_motor_platform"
_HOTEL = "plate_hotel"
_HANDOFF = "bench.handoff"
_CHASSIS = ("liquid_handler_8ch", "liquid_handler_96", "acoustic_dispenser", "reagent_dispenser")
FLEX_STATIONS = ("flex", "liquid_handler_8ch", "liquid_handler_96")


def _require(condition, message):
    if not condition:
        from labdojo.cli.unified_world import UnifiedWorldConfigError
        raise UnifiedWorldConfigError("InvalidConfig", f"{CONNECTED_LAYOUT_ID} requires {message}")


def _read(file):
    with file.open("rb") as source:
        return tomllib.load(source)


def installed():
    return _read(_LAYOUTS / f"{CONNECTED_LAYOUT_ID}.toml")


def ring_order(config):
    """Walk the original outer lane from the hotel, inserting declared stations at each anchor."""
    line = _read(_TRACK)["devices"]["line"]["parameters"]
    lane, docks = line["outer_lane"], line["docks"]
    anchors, extra = config["anchors"], config["insert_after"]
    _require(set(anchors) == set(docks) and extra.keys() <= docks.keys(), "the installed docks")
    adjacent = {dock["approach"]: name for name, dock in docks.items()}
    _require(len(adjacent) == len(docks) and adjacent.keys() <= set(lane)
             and len(set(lane)) == len(lane), "unique rail approaches")
    start = lane.index(docks[line["initial_dock"]]["approach"])
    ordered = []
    for tile in lane[start:] + lane[:start]:
        if name := adjacent.get(tile):
            ordered.extend((anchors[name], *extra.get(name, ())))
    _require(len(set(ordered)) == len(ordered), "one stop per station")
    return tuple(ordered)


def station_arm(config, station, *, devices=()):
    if station == "flex" and FLEX_ARM in devices:
        return FLEX_ARM
    return config["arms"].get(station, f"arm_{station}")


def buffer(station):
    return _HANDOFF if station == _HOTEL else f"bay.{station}"


def handoff(station, version):
    """The hotel retains its own receiving port. Other v9 stations work at the mover."""
    if version >= DOCK_VERSION and station != _HOTEL:
        return f"dock.{station}"
    return buffer(station)


def _track(ports, order, version):
    """Bidirectional travel. A parked or queued mover must never be a through hop."""
    neighbours = zip(order, order[1:] + order[:1])
    if version < DOCK_VERSION:
        return [(f"dock.{a}", f"dock.{b}") for a, b in neighbours]
    pairs = [(f"lane.{a}", f"lane.{b}") for a, b in neighbours]
    for station in order:
        lane, queue = f"lane.{station}", f"queue.{station}"
        ports[lane] = {"accepts": [_PLATE]}
        ports[queue] = {"accepts": [_PLATE]}
        pairs.extend(((lane, queue), (lane, f"dock.{station}")))
    return pairs


# Overlay the frozen full-v2 table only in v6+. Explicit simulation contracts,
# not a claim of geometric reach. Consumables and private nests are not arm targets.
_DECKS = ("deck_1", "deck_2", "deck_3", "deck_4")
R1_EXCHANGES = {
    "hamilton_microlab_star": ("deck_handoff", _DECKS),
    "beckman_biomek_i5_i7": ("assisted_handoff", _DECKS),
    "tecan_fluent_evo": ("assisted_handoff", _DECKS),
    "spt_mosquito_hv": ("platen_handoff", _DECKS),
    "integra_viaflo_96": ("assisted_handoff", ("stage_a", "stage_b")),
    "spt_dragonfly_discovery": ("stage_handoff", ("source_deck", "target_deck_1", "target_deck_2")),
    "agilent_vspin_centrifuge": ("indexed_bucket", ("bucket_1", "bucket_2")),
    "bionex_hig_centrifuge": ("indexed_bucket", ("bucket_1", "bucket_2")),
    "thermo_cytomat_incubator": ("storage_handoff", tuple(f"slot_{n}" for n in range(1, 7))),
    "inheco_scila_odtc_thermoshake": ("module_handoff", ("odtc_block", "thermoshake", "scila_chamber")),
}


def station_entries(config, name, *, version=3):
    """Return the station's explicit public endpoints, primary seat first."""
    if name == _HOTEL:
        return tuple(f"{name}.S{i}" for i in range(1, config["hotel_slots"] + 1))
    if version >= R1_VERSION and name in R1_EXCHANGES:
        return tuple(f"{name}.{slot}" for slot in R1_EXCHANGES[name][1])
    if name not in config["seats"]:
        return ()
    slots = [config["seats"][name], *config["extra_seats"].get(name, ())]
    return tuple(f"{name}.{slot}" for slot in slots)


def deck_entries(config, name):
    """Use the installed seats, source first even when destination is the primary handoff."""
    entries = station_entries(config, name, version=DECK_VERSION)
    return tuple(sorted(entries, key=lambda p: not p.endswith(".source"))) if name in FLEX_STATIONS else entries


def deck_routes(entries):
    """On-deck pairs, including different wells of the same plate."""
    return [[src, dst] for src in entries for dst in entries
            if not src.split(".")[-1].startswith("target_deck_") and not dst.endswith(".source_deck")]


def _move(pairs, seconds):
    return {"move_duration_s": seconds,
            "routes": [edge for a, b in pairs for edge in ([a, b], [b, a])]}


def expand_layout(raw, *, version=3):
    """Only expand this installed layout. Never follow a reference supplied by a task."""
    _require(isinstance(raw, dict) and type(raw.get("schema_version")) is int and raw == installed(),
             "the unmodified installed connection table")
    layout = _read(_LAYOUTS / f"{FULL_LAYOUT_ID}.toml")
    _require(raw["base"] == layout["id"] == FULL_LAYOUT_ID and raw["track"] == _TRACK.stem,
             "the installed inventory and rail")
    layout["id"] = CONNECTED_LAYOUT_ID
    devices, ports = layout["devices"], layout["ports"]
    order = ring_order(raw)
    stations = set(order) - {"manual"}
    arms = dict(raw["arms"])
    if version >= NAMED_VERSION:
        # The ring topology is shared. Only the new scenario installs a different
        # independent adapter here. Do not alias the retired arm or edit v3/v4 inputs.
        prior = arms["flex"]
        _require(devices[prior]["asset"] == "arx_x5" and FLEX_ARM not in devices, "the original Flex arm")
        del devices[prior]
        arms["flex"] = FLEX_ARM
        devices[FLEX_ARM] = {"asset": raw["additional_arm"], "public_meta": {"zone": "station_arms"}}
    _require(stations == set(devices) - {_LINE, _FEEDER, *arms.values()}
             and arms.keys() <= stations and len(set(arms.values())) == len(arms)
             and raw["extra_seats"].keys() <= raw["seats"].keys() <= stations - {_HOTEL},
             "one arm per installed station")
    if version >= R1_VERSION:
        extra = R1_EXCHANGES.keys()
        _require(extra <= stations and extra.isdisjoint(raw["seats"])
                 and all(devices[key]["asset"] == key for key in extra), "distinct R1 devices and seats")
    travel = raw["move_duration_s"]
    for name in order:
        dock = f"dock.{name}"
        ports[dock] = {"accepts": [_PLATE]}
        if name == "manual":
            continue
        stop = handoff(name, version)
        if dock != stop:
            ports[stop] = {"accepts": [_PLATE]}
        arm = station_arm(raw, name, devices=devices)
        if name not in arms:
            _require(arm not in devices, "distinct arm identifiers")
            devices[arm] = {"asset": raw["additional_arm"], "public_meta": {"zone": "station_arms"}}
        pairs = [(dock, stop)] if dock != stop else []
        entries = station_entries(raw, name, version=version)
        if version >= R1_VERSION and name in R1_EXCHANGES:
            # Only this station can move between the handoff point and its internal seats.
            devices[name]["parameters"] = _move([(stop, port) for port in entries], travel)
        elif name != _HOTEL:
            pairs.extend((dock, entry) for entry in entries)
        prior = devices[arm].get("parameters", {})
        if pairs:
            devices[arm]["parameters"] = _move(pairs, prior.get("move_duration_s", travel))
        else:
            # An arm serving only a local loader or gripper has no general-purpose route.
            devices[arm].pop("parameters", None)

    # Each hop is separately admitted and charged. Only immediate neighbours
    # can exchange a plate. A dock, station arm or reader can refuse entry.
    edges = _track(ports, order, version)
    devices[_LINE]["parameters"] = _move(edges, travel)
    devices[_FEEDER]["parameters"] = _move([("bench.start", "dock.flex"), ("bench.out", "dock.flex")], travel)
    if version >= CARRIER_VERSION:
        from .carrier_setup import STAGING, configure_ports
        configure_ports(ports, order, version=version)
        devices[_FEEDER]["parameters"]["routes"].extend(
            _move([(f"staging.{name}", "dock.manual") for name in STAGING], travel)["routes"])
    devices[_HOTEL]["parameters"] = _move([(_HANDOFF, p) for p in station_entries(raw, _HOTEL)], travel)
    for device in _CHASSIS:
        devices[device]["parameters"] = {"transfer_duration_s": raw["transfer_duration_s"],
                                          "routes": [["bench.start", "bench.out"]]}
    if version >= DECK_VERSION:
        for name in FLEX_STATIONS:
            devices[name]["parameters"]["routes"].extend(deck_routes(deck_entries(raw, name)))
    return layout


def validate_ring(layout, *, version=3):
    """Reject missing, swapped and extra links, including shortcuts with valid endpoint names."""
    _require(layout == expand_layout(installed(), version=version), "the exact installed ring, arms and assigned ports")
