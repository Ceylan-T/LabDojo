"""两块合成空板在 full-v2 上通行、排队和装卸，旧场景仍沿停靠位行驶。"""

from itertools import pairwise
import unittest
from unittest.mock import patch

from labdojo.cli.session import DEFAULT_SCENARIO, Session
from labdojo.labworld import named_commands, transport
from labdojo.labworld.connected import installed, ring_order


HOTEL = "dock.plate_hotel"
DISPENSER = "dock.acoustic_dispenser"
DOCK = "dock.opentrons_flex"
QUEUE = "queue.opentrons_flex"
LANE = "lane.opentrons_flex"
SEAT = "opentrons_flex.destination"


class Docking(unittest.TestCase):
    def start(self, version=9, mode="auto", *, p1=HOTEL, p2=None):
        data = transport.default_scenario(DEFAULT_SCENARIO, mode)
        data["public"]["version"] = version
        del data["hidden"]["carriers"]["P1"]["wells"]
        data["public"]["carriers"]["P1"]["slot"] = p1
        if p2:
            data["public"]["carriers"]["P2"]["slot"] = p2
        session = Session(data)
        self.addCleanup(session.close)
        return session

    def issue(self, s, line):
        reply = named_commands.execute(s, line.split(), interface="cli")
        body = reply.to_dict()
        self.assertTrue(reply.ok, (line, body.get("error")))
        return body["result"]

    def check_occupied(self, s, plate, target):
        def state():
            return (s.world.time_us, s.remaining(), s.world.carrier_location("P1"), s.world.carrier_location("P2"))

        before = state()
        path = self.issue(s, f"lab path --carrier {plate} --to {target}")
        self.assertFalse(path["available"], path)
        reply = named_commands.execute(s, ["transfer", plate, "--to", target], interface="cli")
        body = reply.to_dict()
        self.assertFalse(reply.ok)
        self.assertEqual(body["error"]["error_id"], "PositionOccupied")
        self.assertEqual(body["budget_delta"], {})
        self.assertEqual(state(), before)
        s.world.check_invariants()
        return body["error"]["fix"]

    def travel(self, s, plate, *ports, mover="maglev_line"):
        path = self.issue(s, f"lab path --carrier {plate} --to {ports[-1]}")
        self.assertTrue(path["available"], path)
        trip = self.issue(s, f"transfer {plate} --to {ports[-1]}")
        for result in (path, trip):
            self.assertEqual([(step["device"], step["from"], step["to"]) for step in result["steps"]],
                             [(mover, src, dst) for src, dst in pairwise(ports)])
        location = self.issue(s, "read world locations")["locations"][plate]
        self.assertEqual(location["port_id"], ports[-1])
        s.world.check_invariants()

    def test_installed_line_only_connects_neighbours_and_local_spurs(self):
        s = self.start()
        ports = s.unified_session.port_to_slot
        self.assertFalse(any(p.startswith("bay.") for p in ports))
        order = ring_order(installed())
        links = {(f"lane.{a}", f"lane.{b}") for a, b in pairwise(order + order[:1])}
        for station in order:
            links.add((f"lane.{station}", f"dock.{station}"))
            links.add((f"lane.{station}", f"queue.{station}"))
        edges = s.unified_session.transport["maglev_line"]["routes"]
        self.assertCountEqual(map(tuple, edges), links | {(b, a) for a, b in links})

    def test_parked_plate_blocks_only_its_own_destination(self):
        s = self.start()
        self.issue(s, f"transfer P2 --to {DOCK}")
        crossing = (HOTEL, "lane.plate_hotel", LANE, "lane.acoustic_dispenser", DISPENSER)
        self.assertIn(QUEUE, self.check_occupied(s, "P1", DOCK))
        self.travel(s, "P1", *crossing)
        self.travel(s, "P2", DOCK, LANE, QUEUE)
        self.check_occupied(s, "P1", QUEUE)
        self.travel(s, "P1", *reversed(crossing))
        self.assertEqual(self.issue(s, "read world locations")["locations"]["P2"]["port_id"], QUEUE)

    def test_rack_and_waiting_plate_leave_the_lane_free(self):
        dock, queue, lane = (f"{kind}.agilent_1260sfc" for kind in ("dock", "queue", "lane"))
        origin = "dock.waters_halo_aura_plus"
        s = self.start(p1=origin, p2=queue)
        self.issue(s, "transfer vial_1 --to agilent_1260sfc")
        self.check_occupied(s, "P2", dock)
        self.travel(s, "P1", origin, "lane.waters_halo_aura_plus", lane,
                    "lane.agilent_gc8890b", "dock.agilent_gc8890b")
        positions = self.issue(s, "read world locations")["locations"]
        for item, port in (("vial_rack", dock), ("vial_1", "agilent_1260sfc.D1B-A1"), ("P2", queue)):
            self.assertEqual(positions[item]["port_id"], port)
        self.issue(s, "transfer vial_1 --to home")
        self.issue(s, "transfer vial_rack --to home")
        self.travel(s, "P2", queue, lane, dock)

    def test_queue_rejoins_lane_then_docks_for_a_single_arm_handoff(self):
        s = self.start()
        self.issue(s, f"transfer P2 --to {DOCK}")
        self.travel(s, "P1", HOTEL, "lane.plate_hotel", LANE, QUEUE)
        self.travel(s, "P2", DOCK, SEAT, mover="arm_opentrons_flex")
        self.travel(s, "P1", QUEUE, LANE, DOCK)
        self.check_occupied(s, "P2", DOCK)
        self.travel(s, "P1", DOCK, LANE, QUEUE)
        self.travel(s, "P2", SEAT, DOCK, mover="arm_opentrons_flex")

    def test_named_queries_and_receipts_keep_roles_separate(self):
        s = self.start()
        listing = named_commands.execute(s, "lab stations --action read_absorbance".split(), interface="cli")
        self.assertTrue(listing.ok)
        text, rows = listing.to_text(), listing.to_dict()["result"]["stations"]
        self.assertEqual({r["id"] for r in rows}, {"clariostar_1", "clariostar_2"})
        self.assertNotIn("buffer", text.lower())
        for row in rows:
            self.assertNotIn("buffer", row)
            for key in ("lane", "queue", "dock"):
                address = key + "." + row["id"]
                self.assertEqual(row[key], address)
                if key != "lane":
                    self.assertIn(address, text)
                self.assertIn(row[key + "_available"], (True, False))
                self.assertEqual(self.issue(s, f"lab path --carrier P1 --to {address}")["to"], address)
        for name in ("dock", "queue", "lane"):
            cmd = f"lab path --carrier P1 --to {name}.clariostar"
            err = named_commands.execute(s, cmd.split(), interface="cli").to_dict()["error"]
            self.assertEqual(err["error_id"], "AmbiguousName")
            self.assertCountEqual(err["options"], [r[name] for r in rows])

    def test_hotel_separates_docking_from_storage_in_text_and_json(self):
        s = self.start()
        cmd = "lab stations --carrier P1 --action store_plate"
        listing = named_commands.execute(s, cmd.split(), interface="cli")
        self.assertTrue(listing.ok)
        row, = listing.to_dict()["result"]["stations"]
        self.assertEqual(row["dock"], HOTEL)
        self.assertEqual(row["via"], "bench.handoff")
        seat = "plate_hotel.S1"
        step = next(line for line in listing.to_text().splitlines() if seat in line.split())
        self.assertEqual(step.split()[-2:], ["store_plate", "yes"])
        preview = self.issue(s, f"lab path --carrier P1 --to {seat}")
        store = self.issue(s, f"transfer P1 --to {seat}")["steps"]
        retrieve = self.issue(s, f"transfer P1 --to {HOTEL}")["steps"]
        self.assertEqual([x["action"] for x in store], ["move_carrier", "store_plate"])
        self.assertEqual([x["action"] for x in retrieve], ["retrieve_plate", "move_carrier"])
        self.assertEqual(store[-1]["from"], row["via"])
        self.assertEqual(retrieve[0]["to"], row["via"])
        self.assertEqual(preview["steps"][-1]["action"], row["load"])
        self.assertEqual(store[-1]["action"], row["load"])
        self.assertEqual(retrieve[0]["action"], row["unload"])

    def test_load_checks_arm_at_the_stop_even_on_direct_routes(self):
        station = "hamilton_microlab_star"
        dock, first, second = (f"dock.{station}", f"{station}.deck_1", f"{station}.deck_2")
        for mode in ("direct", "auto"):
            with self.subTest(mode=mode):
                s = self.start(mode=mode)
                arm = s.unified_session.adapters["arm_" + station]
                self.issue(s, f"call {station} open_access")
                self.issue(s, f"transfer P1 --to {dock}")
                with patch.object(arm, "inspect", return_value=dict(arm.inspect(), state="busy")):
                    before = s.public_snapshot()
                    self.assertFalse(self.issue(s, f"lab path --carrier P1 --to {first}")["available"])
                    for action in (f"transfer P1 --to {first}", f"call {station} load_plate --carrier P1 --to {first}"):
                        result = named_commands.execute(s, action.split(), interface="cli")
                        self.assertFalse(result.ok, action)
                        self.assertEqual(result.to_dict()["budget_delta"], {})
                        self.assertTrue(before == s.public_snapshot())
                self.issue(s, f"transfer P1 --to {first}")
                trip = self.issue(s, f"transfer P1 --to {second}")
                self.assertEqual([(step["action"], step["to"]) for step in trip["steps"]],
                                 [("unload_plate", dock), ("load_plate", second)])
                s.world.check_invariants()

    def test_v8_retains_through_docks_and_arm_buffers(self):
        s = self.start(version=8)
        ports = s.unified_session.port_to_slot
        self.assertFalse(any(p.startswith(("lane.", "queue.")) for p in ports))
        self.travel(s, "P1", HOTEL, DOCK, DISPENSER)
        self.travel(s, "P1", DISPENSER, DOCK)
        self.travel(s, "P1", DOCK, "bay.opentrons_flex", mover="arm_opentrons_flex")


if __name__ == "__main__":
    unittest.main()
