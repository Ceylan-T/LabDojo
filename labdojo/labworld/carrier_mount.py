"""Install and verify the empty reference rack set in the unified world."""

from __future__ import annotations

from .carrier_setup import DEEP_FORMAT, DEEP_PLATE, HOMES, LINE_FORMATS, POCKETS, RACKS, STAGING
from .rack_host import mount_rack


def initial_positions():
    return {**{name: ("staging", name) for name in STAGING},
            **{cid: (rid, pocket) for cid, (rid, pocket, _) in HOMES.items()}}


def validate_reserved(specs, fail):
    # A task cannot replace a managed rack or seed a loose copy of a fixture.
    # Legacy environments retain their original user-configurable carriers.
    reserved = initial_positions()
    for spec in specs:
        if spec.carrier_id in POCKETS:
            fail("InvalidConfig", f"Carrier ID {spec.carrier_id} conflicts with an installed rack pocket")
        if (spec.carrier_id in reserved or spec.slot_key[0] in ("staging", "exchange", *RACKS)
                or spec.format in LINE_FORMATS):
            fail("InvalidConfig", "The installed line owns the staging area, racks and dedicated carriers")


def install(world):
    from labdojo.cli.unified_family_registry import resolve_family_carrier_format
    from labdojo.simulator.labware import Carrier
    from labdojo.simulator.transfer_station import make_carrier

    for rid, spec in RACKS.items():
        rack = make_carrier(rid, spec.format)
        world.register_carrier(rack, ("staging", rid))
        mount_rack(world, rack, {item.seat: make_carrier(item.name, item.format) for item in spec.inserts})
    plate = Carrier.from_format(DEEP_PLATE, resolve_family_carrier_format(DEEP_FORMAT))
    world.register_carrier(plate, ("staging", DEEP_PLATE))


def check_interfaces(world, fail):
    from .carrier_setup import DEEP_DEVICE, DEEP_SLOTS, FIXTURES
    for name in (*FIXTURES, DEEP_DEVICE):
        slots, fmt = ((DEEP_SLOTS, DEEP_FORMAT) if name == DEEP_DEVICE else
                      (FIXTURES[name].slots, FIXTURES[name].format))
        for seat in slots:
            cap = world.slot_capability((name, seat))
            if cap is None or fmt not in cap.accepted_formats:
                fail("InvalidConfig", f"Missing format binding at {name}.{seat}")
