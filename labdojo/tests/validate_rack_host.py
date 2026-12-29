"""只用空载具核对托架、架位实况、共享时钟和交接恢复。"""

import unittest
from unittest.mock import patch

from labdojo.labworld.rack_host import RackHost, mount_rack, validate_mount
from labdojo.simulator.lab_world import LabWorld, SlotCapability, SlotDevice
from labdojo.simulator.labware import RackCarrier
from labdojo.simulator.station_protocol import DeviceFault
from labdojo.simulator.transfer_station import make_carrier
from labdojo.simulator.world_slots import UNCERTAIN


# 明列规格，尤其区分 A1 和 A01，不从被测注册表推导预期。
RACKS = {
    "sbs_vial_rack_48": (48, "F8", ("vial_2ml",)),
    "sbs_tube_rack_24": (24, "D6", ("screw_cap_tube",)),
    "sbs_pan_tray": (24, "D6", ("tga_pan", "tzero_hermetic_pan", "dvs_pan")),
    "sbs_capillary_rack": (12, "B06", ("mp_capillary",)),
    "sbs_xrd_rack": (2, "A02", ("xrd_holder",)),
}
START, BAY, ENTRY = ("bench", "start"), ("dock", "bay"), ("fixture", "entry")
HOME = ("rack", "A1")


def setup_rack(fmt="sbs_vial_rack_48"):
    world = LabWorld(slots=[START, BAY, ("bench", "other")], lineage=True)
    fixture = SlotDevice(ENTRY[0], [SlotCapability(ENTRY[1], RACKS[fmt][2], require_access_open=True)])
    world.register_device(fixture.id, fixture)
    rack = make_carrier("rack", fmt)
    world.register_carrier(rack, START)
    return world, rack


def move(world, carrier, target):
    return world.move_carrier_timed(carrier.id, target, transport_id="fixture_arm", duration_s=1.25)


def state(world):
    world.check_invariants()
    return (world.inspect(), world.slot_index.snapshot(), tuple(world.clock.tracked()), world.time_us)


def after_write(operation):
    def fail(*args, **kwargs):
        operation(*args, **kwargs)
        raise RuntimeError("injected host fault")
    return fail


class RackTests(unittest.TestCase):
    def test_timed_round_trips(self):
        for fmt, (count, seat, formats) in RACKS.items():
            for insert_format in formats:
                with self.subTest(rack=fmt, insert=insert_format):
                    world, rack = setup_rack(fmt)
                    clock = world.clock
                    child = make_carrier("item", insert_format)
                    plate = child.plate
                    home = (rack.id, seat)
                    first = rack.rack_slot_names[0]
                    other = make_carrier("other_item", formats[0])
                    seats = {seat: child, first: other}
                    before = state(world)
                    validate_mount(world, rack, seats)
                    self.assertEqual(state(world), before)
                    host = mount_rack(world, rack, seats)
                    seats.clear()
                    self.assertIs(world.get_device(rack.id), host)
                    self.assertIsInstance(host, RackHost)
                    self.assertEqual(len(world.device_slots(rack.id)), count)
                    self.assertEqual(host.homes[child.id], seat)
                    self.assertEqual(world.slot_capability(home).accepted_formats, formats)
                    self.assertEqual(world.time_us, 0)
                    self.assertNotIn("hidden_meta", repr(host.inspect()))
                    before = state(world)
                    with self.assertRaises(DeviceFault) as error:
                        move(world, child, (rack.id, first))
                    self.assertEqual(error.exception.error_id, "PositionOccupied")
                    self.assertEqual(state(world), before)
                    for i, (item, target) in enumerate(((rack, BAY), (child, ENTRY),
                                                         (child, home), (rack, START)), 1):
                        before = state(world)
                        world.check_move_carrier(item.id, target)
                        self.assertEqual(state(world), before)
                        receipt = move(world, item, target)
                        self.assertEqual(receipt.receipt.confirmed_slot, target)
                        self.assertEqual(world.time_us, i * 1_250_000)
                        self.assertIs(world.clock, clock)
                        self.assertEqual(set(clock.tracked()), {rack.id, child.id, other.id})
                        self.assertIs(world.carrier_at(target), item)
                        self.assertIs(world.get_carrier(child.id).plate, plate)
                        self.assertIs(rack.child_at(first), other)
                        self.assertIs(rack.child_at(seat), None if target == ENTRY else child)
                        self.assertEqual(host.positions[seat], world.occupant(home))
                        self.assertEqual(rack.slot_of(child.id), None if target == ENTRY else seat)
                        self.assertFalse(world.slot_index.active_transfers())
                        world.check_invariants()
                    fixture = world.get_device(ENTRY[0])
                    with patch.object(fixture, "place", side_effect=after_write(fixture.place)):
                        with self.assertRaises(DeviceFault):
                            move(world, child, ENTRY)
                    self.assertEqual(world.time_us, 6_250_000)
                    self.assertIs(world.carrier_at(home), child)
                    self.assertIs(rack.child_at(seat), child)
                    self.assertIsNone(fixture.positions[ENTRY[1]])
                    self.assertIs(world.get_carrier(child.id).plate, plate)
                    world.check_invariants()

    def test_specific_rack_restrictions(self):
        world = LabWorld(slots=[START, BAY])
        for slot, fmt in ((START, "tga_pan"), (BAY, "stock_vial")):
            rack = RackCarrier.from_format("rack_" + fmt, "sbs_pan_tray", accepted_child_formats=(fmt,))
            world.register_carrier(rack, slot)
            if slot == START:
                mount_rack(world, rack, {"A1": make_carrier("item", fmt)})
                self.assertEqual(world.slot_capability(rack.id, "A1").accepted_formats, (fmt,))
            else:
                with self.assertRaisesRegex(ValueError, "no registered inserts"):
                    mount_rack(world, rack, {})
        world.check_invariants()

    def test_no_pick_while_parent_in_transit(self):
        world, rack = setup_rack()
        child = make_carrier("item", "vial_2ml")
        mount_rack(world, rack, {"A1": child})
        advance = world.advance_by_us

        def during_transit(duration):
            with self.assertRaises(DeviceFault) as error:
                world.check_move_carrier(child.id, ENTRY)
            self.assertEqual(error.exception.error_id, "DeviceBusy")
            return advance(duration)

        with patch.object(world, "advance_by_us", side_effect=during_transit) as observed:
            move(world, rack, BAY)
        observed.assert_called_once()
        self.assertIs(rack.child_at("A1"), child)
        self.assertEqual(world.time_us, 1_250_000)
        world.check_invariants()

    def test_invalid_manifest_is_atomic(self):
        world, rack = setup_rack()
        part = make_carrier("item", "vial_2ml")
        duplicate = make_carrier("item", "vial_2ml")
        world.register_carrier(make_carrier("outside", "vial_2ml"), BAY)
        for invalid in ({"A01": part}, {"A1": part, "A2": part}, {"A1": part, "A2": duplicate},
                        {"A1": make_carrier("rack", "vial_2ml")},
                        {"A1": make_carrier("outside", "vial_2ml")},
                        {"A1": make_carrier("fixture", "vial_2ml")},
                        {"A1": make_carrier("nested", "sbs_vial_rack_48")},
                        {"A1": make_carrier("guest", "stock_vial")}):
            before = state(world)
            with self.assertRaises(ValueError):
                mount_rack(world, rack, invalid)
            self.assertEqual(state(world), before)
            self.assertFalse(rack.loaded_carriers())
        with self.assertRaisesRegex(ValueError, "original rack"):
            mount_rack(world, make_carrier("rack", rack.format), {"A1": part})
        # 默认 footprint 接受该物品，精确格式交集仍必须拒绝。
        broad = RackCarrier.from_format("broad", rack.format)
        world.register_carrier(broad, ("bench", "other"))
        stock = make_carrier("stock", "stock_vial")
        self.assertTrue(broad.accepts_child(stock))
        with self.assertRaisesRegex(ValueError, "Incompatible"):
            mount_rack(world, broad, {"A1": stock})
        mount_rack(world, rack, {"A1": part})
        with self.assertRaises(ValueError):
            mount_rack(world, rack, {})
        world.check_invariants()

    def test_partial_setup_rollback_and_retry(self):
        world, rack = setup_rack()
        parts = {seat: make_carrier("insert_" + seat, "vial_2ml") for seat in ("A1", "A2")}
        load = rack.load_into_rack

        def fail_second(position, carrier):
            if position == "A2":
                return after_write(load)(position, carrier)
            return load(position, carrier)

        before = state(world)
        with patch.object(rack, "load_into_rack", side_effect=fail_second):
            with self.assertRaises(DeviceFault):
                mount_rack(world, rack, parts)
        self.assertEqual(state(world), before)
        self.assertFalse(rack.loaded_carriers())
        for child in parts.values():
            self.assertEqual(child.location, ("bench", None))
        mount_rack(world, rack, parts)
        self.assertEqual(rack.loaded_carriers(), parts)
        world.check_invariants()

    def test_rejections_preserve_source_and_clock(self):
        world, rack = setup_rack()
        child = make_carrier("item", "vial_2ml")
        mount_rack(world, rack, {"A1": child, "A2": make_carrier("second", "vial_2ml")})
        wrong = make_carrier("tube", "screw_cap_tube")
        world.register_carrier(wrong, BAY)
        second_rack = make_carrier("other_rack", rack.format)
        world.register_carrier(second_rack, ("bench", "other"))
        mount_rack(world, second_rack, {})

        def rejected(item, target, code):
            before = state(world)
            for attempt in (lambda: world.check_move_carrier(item.id, target),
                            lambda: move(world, item, target)):
                with self.assertRaises(DeviceFault) as error:
                    attempt()
                self.assertEqual(error.exception.error_id, code)
                self.assertEqual(state(world), before)

        world.get_device(ENTRY[0]).set_access_open(False)
        rejected(child, ENTRY, "DoorClosed")
        world.get_device(ENTRY[0]).set_access_open(True)
        move(world, child, ENTRY)
        rejected(child, (rack.id, "A2"), "PositionOccupied")
        rejected(child, (rack.id, "A3"), "CommandRejected")
        rejected(child, (second_rack.id, "A1"), "CommandRejected")
        rejected(wrong, HOME, "WrongFormat")
        rejected(second_rack, HOME, "WrongFormat")
        world.unregister_carrier(child.id)
        clone = make_carrier(child.id, child.format)
        world.register_carrier(clone, ENTRY)
        rejected(clone, HOME, "CarrierMissing")
        self.assertIsNone(rack.child_at("A1"))

    def test_reobserve_and_rollback(self):
        world, rack = setup_rack()
        child = make_carrier("item", "vial_2ml")
        mount_rack(world, rack, {"A1": child})
        for method, destination, origin, elapsed in (
            ("unload_from_rack", ENTRY, HOME, 0),
            ("load_into_rack", HOME, ENTRY, 1_250_000),
        ):
            for error in (None, after_write(getattr(rack, method))):
                before = world.time_us
                with patch.object(rack, method, return_value=child, side_effect=error):
                    with self.assertRaises(DeviceFault) as raised:
                        move(world, child, destination)
                self.assertNotIn("injected", str(raised.exception))
                self.assertEqual(world.time_us, before + elapsed)
                self.assertIs(world.carrier_at(origin), child)
                self.assertIsNone(world.carrier_at(destination))
                self.assertIs(rack.child_at("A1"), child if origin == HOME else None)
                self.assertFalse(world.slot_index.active_transfers())
                world.check_invariants()
            move(world, child, destination)
            world.check_invariants()

    def test_uncertain_return_requires_confirmation(self):
        world, rack = setup_rack()
        child = make_carrier("item", "vial_2ml")
        mount_rack(world, rack, {"A1": child})
        move(world, child, ENTRY)
        with patch.object(rack, "load_into_rack", side_effect=after_write(rack.load_into_rack)), \
                patch.object(rack, "unload_from_rack", return_value=child):
            with self.assertRaises(DeviceFault):
                move(world, child, HOME)
        world.check_invariants()
        self.assertEqual(world.carrier_record(child.id).state, UNCERTAIN)
        self.assertIs(rack.child_at("A1"), child)
        self.assertFalse(world.is_slot_available(ENTRY))
        with self.assertRaises(DeviceFault):
            world.confirm_carrier_slot(child.id, ENTRY)
        world.confirm_carrier_slot(child.id, HOME)
        self.assertTrue(world.is_slot_available(ENTRY))
        self.assertIs(world.carrier_at(HOME), child)
        world.check_invariants()

    def test_abort_unpublished_move(self):
        world, rack = setup_rack()
        child = make_carrier("item", "vial_2ml")
        mount_rack(world, rack, {"A1": child})
        before = state(world)
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with world.transaction():
                move(world, child, ENTRY)
                raise RuntimeError("abort")
        self.assertEqual(state(world), before)
        self.assertIs(rack.child_at("A1"), child)


if __name__ == "__main__":
    unittest.main()
