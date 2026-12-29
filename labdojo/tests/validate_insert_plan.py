"""小型合成空托架库存。只测试公开路径预查，不运行设备。"""

from copy import deepcopy
import unittest

from labdojo.labworld import insert_plan, route_plan
from labdojo.labworld.catalog import _inventory


HOME = "vial_rack.A1"
BAY = "bay.vial_station"
FACE = "handoff.vial_station"
ENTRY = "vial_station.inlet"
ARM = "arm_vial_station"
RACK = "sbs_vial_rack_48"


def _stock(*, rack="bench.start", item=HOME):
    def slot(name, fmt, owner="bench"):
        occupant = {rack: "rack", item: "vial"}.get(name)
        return {"owner": owner, "occupant": occupant, "accepts": [fmt],
                "available": occupant is None, "confirmed": True}

    def mover(a, b, seconds):
        return {"state": "idle", "transport": {"action": "move_carrier", "duration_s": seconds,
                                               "routes": [(a, b), (b, a)]}}

    inventory = _inventory({
        "devices": {"ring": mover("bench.start", "dock", 0.100001),
                    ARM: mover("dock", BAY, 0.2), "vial_station": {"state": "idle"}},
        "slots": {**{p: slot(p, RACK) for p in ("bench.start", "dock", BAY)},
                  HOME: slot(HOME, "vial", "rack"), FACE: slot(FACE, "vial"),
                  ENTRY: slot(ENTRY, "vial", "vial_station"),
                  "other.inlet": slot("other.inlet", "vial", "other"),
                  "other_rack.A1": slot("other_rack.A1", "vial", "other_rack")},
        "carriers": {"rack": {"format": RACK, "port_id": rack, "confirmed": True},
                     "vial": {"format": "vial", "port_id": item, "confirmed": True}},
    })
    inventory["carriers"]["vial"].update(rack="rack", home=HOME)
    inventory["handling"] = {"vial_station": {
        "arm": ARM, "gripper": "vial_gripper", "formats": ["vial"], "rack_formats": [RACK],
        "bay": BAY, "interface": FACE, "entries": [ENTRY]}}
    for mover_id, action, src, dst, seconds in (
        (ARM, "pick_item", HOME, FACE, 0.3), (ARM, "return_item", FACE, HOME, 0.3),
        ("vial_station", "load_item", FACE, ENTRY, 0.400002),
        ("vial_station", "unload_item", ENTRY, FACE, 0.400002),
    ):
        inventory["routes"][action] = {
            "device": mover_id, "action": action, "from": src, "to": dst, "duration_s": seconds,
            "available": item == src and rack == BAY,
        }
    return inventory


class InsertPlanTests(unittest.TestCase):
    def preview(self, inventory, to=ENTRY, mode="auto", **remaining):
        return insert_plan.preview(inventory, "vial", to, remaining, mode=mode)

    def test_modes_and_detached_results(self):
        inventory = _stock()
        before = deepcopy(inventory)
        for action in ("pick_item", "load_item"):
            self.assertFalse(inventory["routes"][action]["available"])
        external = [
            {"carrier": "rack", "device": "ring", "action": "move_carrier",
             "from": "bench.start", "to": "dock", "duration_s": 0.100001},
            {"carrier": "rack", "device": ARM, "action": "move_carrier",
             "from": "dock", "to": BAY, "duration_s": 0.2},
        ]
        direct = [{"carrier": "rack", "device": "direct", "action": "move_carrier",
                   "from": "bench.start", "to": BAY, "duration_s": 1.25}]
        local = [
            {"carrier": "vial", "device": ARM, "action": "pick_item",
             "from": HOME, "to": FACE, "duration_s": 0.3},
            {"carrier": "vial", "device": "vial_station", "action": "load_item",
             "from": FACE, "to": ENTRY, "duration_s": 0.400002},
        ]
        for mode, outer, seconds in (("auto", external, 1.000003), ("explicit", external, 1.000003),
                                     ("direct", direct, 1.950002)):
            with self.subTest(mode=mode):
                expected = {"carrier": "vial", "from": HOME, "to": ENTRY, "available": True,
                            "steps": outer + local, "duration_s": seconds, "moves": len(outer) + 2,
                            "blocked": None, "within_budget": True}
                plan = self.preview(inventory, mode=mode)
                self.assertEqual(plan, expected)
                plan["steps"][0]["device"] = plan["steps"][-1]["device"] = "changed"
                self.assertEqual(inventory, before)
                self.assertEqual(self.preview(inventory, mode=mode), expected)

    def test_resume_matches_each_explicit_handoff(self):
        auto = self.preview(_stock())
        partial = []
        for start, to in (("bench.start", "dock"), ("dock", BAY)):
            view = _stock(rack=start)
            resumed = self.preview(view)
            self.assertTrue(resumed["available"])
            self.assertEqual(resumed["steps"], auto["steps"][len(partial):])
            step, = route_plan.preview(view, "rack", to, {})["steps"]
            partial.append({**step, "carrier": "rack"})
        for start, to in ((HOME, FACE), (FACE, ENTRY)):
            view = _stock(rack=BAY, item=start)
            step, = self.preview(view, to, mode="explicit")["steps"]
            self.assertEqual(self.preview(view)["steps"], auto["steps"][len(partial):])
            partial.append(step)
        self.assertEqual(partial, auto["steps"])
        arrived = self.preview(_stock(rack=BAY, item=ENTRY), moves=0, actions=0, time_s=0)
        self.assertEqual((arrived["available"], arrived["steps"], arrived["duration_s"]), (True, [], 0))

    def test_return_to_only_the_original_slot(self):
        seated = _stock(rack=BAY, item=ENTRY)
        for mode in ("auto", "explicit", "direct"):
            plan = self.preview(seated, HOME, mode)
            self.assertEqual((plan["available"], plan["duration_s"], plan["moves"]), (True, 0.700002, 2))
            self.assertEqual([(s["carrier"], s["device"], s["action"], s["from"], s["to"])
                              for s in plan["steps"]],
                             [("vial", "vial_station", "unload_item", ENTRY, FACE),
                              ("vial", ARM, "return_item", FACE, HOME)])
            self.assertEqual(self.preview(seated, FACE, mode)["steps"], plan["steps"][:1])
            self.assertEqual(self.preview(_stock(rack=BAY, item=FACE), HOME, mode)["steps"], plan["steps"][1:])
            self.assertEqual(self.preview(seated, "other_rack.A1", mode)["blocked"], "no_route")

    def test_total_budget_includes_both_carriers(self):
        for mode, count, seconds in (("auto", 4, 1.000003), ("explicit", 4, 1.000003), ("direct", 3, 1.950002)):
            view = _stock()
            exact = {"actions": count, "moves": count, "time_s": seconds}
            self.assertTrue(self.preview(view, mode=mode, **exact)["available"])
            for key, value in (("actions", count - 1), ("moves", count - 1), ("time_s", seconds - 0.000001)):
                short = self.preview(view, mode=mode, **{**exact, key: value})
                self.assertEqual((short["blocked"], short["within_budget"], short["available"]),
                                 ("insufficient_budget", False, False))
                self.assertEqual((short["duration_s"], short["moves"]), (seconds, count))

    def test_occupied_closed_or_busy_still_reports_static_trip(self):
        for group, key, changes in (
            ("ports", BAY, {"occupant": "other"}), ("ports", FACE, {"occupant": "other"}),
            ("ports", ENTRY, {"available": False}), ("ports", ENTRY, {"occupant": "other"}),
            ("devices", ARM, {"available": False}), ("devices", "vial_station", {"available": False}),
            ("carriers", "rack", {"available": False}), ("carriers", "vial", {"available": False}),
        ):
            with self.subTest(group=group, key=key, changes=changes):
                view = _stock()
                view[group][key].update(changes)
                before = deepcopy(view)
                for mode in ("auto", "direct"):
                    plan = self.preview(view, mode=mode)
                    self.assertEqual((plan["available"], plan["blocked"], plan["within_budget"]),
                                     (False, "inaccessible", True))
                    self.assertEqual(plan["steps"][-1]["to"], ENTRY)
                self.assertEqual(view, before)
        view = _stock()
        view["ports"]["dock"]["available"] = False
        self.assertEqual(self.preview(view)["blocked"], "inaccessible")
        self.assertTrue(self.preview(view, mode="direct")["available"])

    def test_live_first_edge_and_retry_after_interruption(self):
        for item, to, action in ((HOME, ENTRY, "pick_item"), (FACE, ENTRY, "load_item"),
                                 (ENTRY, HOME, "unload_item"), (FACE, HOME, "return_item")):
            view = _stock(rack=BAY, item=item)
            view["routes"][action]["available"] = False
            self.assertEqual(self.preview(view, to)["blocked"], "inaccessible")
            view["routes"][action]["available"] = True
            plan = self.preview(view, to)
            self.assertTrue(plan["available"])
            self.assertEqual(plan["steps"][0]["action"], action)
        view = _stock(rack=BAY, item=FACE)
        retry = self.preview(view, moves=1, actions=1, time_s=0.400002)
        self.assertEqual((retry["available"], retry["moves"], retry["duration_s"]), (True, 1, 0.400002))
        view["ports"][HOME]["occupant"] = "other"
        self.assertEqual(self.preview(view, HOME)["blocked"], "inaccessible")
        self.assertFalse(self.preview(view)["available"])

    def test_incompatible_formats_and_missing_grip(self):
        for change in ({"formats": ["tube"]}, {"rack_formats": ["tube_rack"]}, {"arm": "absent"},
                       {"gripper": ""}, {"gripper": "  "}, {"entries": ["other.inlet"]}):
            view = _stock()
            view["handling"]["vial_station"].update(change)
            self.assertEqual(self.preview(view)["blocked"], "no_route")
        for pid in (HOME, BAY, FACE, ENTRY, "bench.start"):
            view = _stock()
            view["ports"][pid]["accepts"] = ["wrong_format"]
            self.assertEqual(self.preview(view, mode="direct")["blocked"], "no_route")
        view = _stock()
        view["devices"]["vial_gripper"] = {"available": False}
        self.assertEqual(self.preview(view)["blocked"], "inaccessible")

    def test_missing_or_swapped_edges_and_invalid_durations(self):
        for action in ("pick_item", "load_item"):
            for change in ({"device": "ring"}, {"action": "move_carrier"}, {"from": "dock"}, {"to": BAY},
                           *({"duration_s": d} for d in (None, True, -1, 0, 0.0000001, float("nan"), float("inf")))):
                view = _stock()
                view["routes"][action].update(change)
                self.assertEqual(self.preview(view)["blocked"], "no_route")
        view = _stock(rack=BAY, item=ENTRY)
        del view["routes"]["return_item"]
        self.assertEqual(self.preview(view, HOME)["blocked"], "no_route")
        view = _stock()
        view["ports"][ENTRY]["owner"] = "other"
        self.assertEqual(self.preview(view)["blocked"], "no_route")

    def test_no_cross_station_or_unmounted_rack(self):
        for item in (ENTRY, FACE):
            view = _stock(rack=BAY, item=item)
            view["handling"]["other"] = dict(view["handling"]["vial_station"], entries=["other.inlet"],
                                               interface="other.handoff", bay="other.bay")
            self.assertEqual(self.preview(view, "other.inlet")["blocked"], "no_route")
            self.assertFalse(self.preview(_stock(rack="dock", item=item), HOME, "direct")["available"])
        view = _stock()
        view["handling"]["other"] = deepcopy(view["handling"]["vial_station"])
        self.assertEqual(self.preview(view)["blocked"], "no_route")
        for to in ("dock", BAY, "other_rack.A1"):
            self.assertFalse(self.preview(_stock(), to, "direct")["available"])

    def test_unconfirmed_locations_and_unknown_ids(self):
        for group, key, changes in (
            ("carriers", "vial", {"confirmed": False}), ("carriers", "rack", {"confirmed": False}),
            ("carriers", "vial", {"home": "unknown"}), ("carriers", "vial", {"rack": "unknown"}),
            ("ports", HOME, {"occupant": None}), ("ports", "bench.start", {"occupant": "another_rack"}),
            ("ports", FACE, {"occupant": "vial"}), ("ports", BAY, {"occupant": "rack"}),
        ):
            view = _stock()
            view[group][key].update(changes)
            plan = self.preview(view)
            self.assertEqual((plan["from"], plan["blocked"], plan["steps"]), (None, "unconfirmed_origin", []))
        view = _stock(rack=BAY, item=FACE)
        view["carriers"]["other_rack"] = dict(view["carriers"]["rack"], id="other_rack")
        view["ports"][BAY]["occupant"] = "other_rack"
        view["carriers"]["vial"]["rack"] = "other_rack"
        self.assertEqual(self.preview(view, HOME)["blocked"], "unconfirmed_origin")
        for carrier, to, mode in (("unknown", ENTRY, "auto"), ("vial", "unknown", "auto"), ("vial", ENTRY, "other")):
            with self.assertRaises(ValueError):
                insert_plan.preview(_stock(), carrier, to, {}, mode=mode)


if __name__ == "__main__":
    unittest.main()
