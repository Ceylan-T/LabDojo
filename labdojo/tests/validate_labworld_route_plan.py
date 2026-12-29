"""合成空板的公开路线、互锁和只读查询。"""

from copy import deepcopy
import json
import unittest

from labdojo.labworld.catalog import _inventory
from labdojo.labworld.route_plan import plan


def _transport(seconds, routes, action="move_carrier"):
    return {"state": "idle", "call_actions": [action],
            "transport": {"action": action, "duration_s": seconds, "routes": routes}}


def _ring():
    # A 经 B 或 C 到 D，每条边显式声明回程。E 只有出边。
    def both(x, y, z):
        return [(x, y), (y, x), (y, z), (z, y)]

    return {
        "devices": {
            "east": _transport(1.2, both("A", "B", "D")),
            "west": _transport(2.0, both("A", "C", "D")),
            "entry": _transport(1, [("E", "A")]),
            "flex": _transport(0.1, [("A", "D"), ("A", "E")], "transfer_liquid"),
            **{pid: {"state": "idle"} for pid in "ABCDE"},
        },
        "slots": {pid: {"owner": pid, "confirmed": True, "available": pid != "A",
                        "accepts": ["microplate_96"], "occupant": "P" if pid == "A" else None,
                        "require_access_open": True, "access_open": True}
                  for pid in "ABCDE"},
        "carriers": {"P": {"format": "microplate_96", "port_id": "A", "confirmed": True}},
    }


class RoutePlanTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = _ring()

    def route(self, to="D"):
        return plan(_inventory(self.snapshot), "P", to)

    def test_fastest_path_skips_liquid_shortcut_and_does_not_change_inventory(self):
        inventory = _inventory(self.snapshot)
        before = deepcopy(inventory)
        self.assertFalse(inventory["routes"]["east:move_carrier:B->D"]["available"])
        expected = {"carrier": "P", "from": "A", "to": "D", "available": True, "duration_s": 2.4,
                    "steps": [{"device": "east", "action": "move_carrier", "from": "A", "to": "B", "duration_s": 1.2},
                              {"device": "east", "action": "move_carrier", "from": "B", "to": "D", "duration_s": 1.2}]}
        result = plan(inventory, "P", "D")
        self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), expected)
        result["steps"][0]["device"] = "changed"
        self.assertEqual(inventory, before)
        self.assertEqual(plan(inventory, "P", "D"), expected)

    def test_reverse_direction_and_no_inferred_edge(self):
        self.assertEqual(self.route("E"), {"carrier": "P", "from": "A", "to": "E", "available": False,
                                          "duration_s": None, "steps": []})
        self.snapshot["slots"]["E"].update(occupant="Q", available=False)
        self.snapshot["carriers"]["Q"] = {"format": "microplate_96", "port_id": "E", "confirmed": True}
        self.assertTrue(_inventory(self.snapshot)["routes"]["flex:transfer_liquid:A->E"]["available"])
        self.assertIsNone(self.route("E")["duration_s"])
        self.snapshot["slots"]["A"].update(occupant=None, available=True)
        self.snapshot["slots"]["D"].update(occupant="P", available=False)
        self.snapshot["carriers"]["P"]["port_id"] = "D"
        result = self.route("A")
        self.assertTrue(result["available"])
        self.assertEqual([s["to"] for s in result["steps"]], ["B", "A"])

    def test_occupied_closed_busy_blocked_or_incompatible_stop_requires_detour(self):
        for field, value in (("occupant", "Q"), ("access_open", False), ("blocked", True),
                             ("accepts", ["microplate_384"]), ("available", False), ("confirmed", False),
                             ("owner_busy", True)):
            with self.subTest(field=field):
                snap = _ring()
                if field == "owner_busy":
                    snap["devices"]["B"]["state"] = "busy"
                else:
                    snap["slots"]["B"][field] = value
                if field == "occupant":
                    snap["carriers"]["Q"] = {"format": "microplate_96", "port_id": "B", "confirmed": True}
                result = plan(_inventory(snap), "P", "D")
                self.assertTrue(result["available"])
                self.assertEqual(result["duration_s"], 4.0)
                self.assertEqual([s["to"] for s in result["steps"]], ["C", "D"])

    def test_busy_second_mover_and_unavailable_first_edge(self):
        devices = self.snapshot["devices"]
        devices["east"]["transport"]["routes"] = [("A", "B")]
        devices["relay"] = _transport(0.5, [("B", "D")])
        self.assertEqual(self.route()["duration_s"], 1.7)
        devices["relay"]["active_job"] = "other"
        self.assertEqual(self.route()["duration_s"], 4.0)
        devices["relay"].pop("active_job")
        inventory = _inventory(self.snapshot)
        inventory["routes"]["east:move_carrier:A->B"]["available"] = False
        self.assertEqual(plan(inventory, "P", "D")["duration_s"], 4.0)

    def test_static_when_blocked_still_obeys_format(self):
        self.snapshot["slots"]["B"]["accepts"] = ["microplate_384"]
        self.snapshot["slots"]["C"]["accepts"] = []
        self.snapshot["slots"]["D"]["access_open"] = False
        result = self.route()
        self.assertFalse(result["available"])
        self.assertEqual(result["duration_s"], 4.0)
        self.assertEqual([s["to"] for s in result["steps"]], ["C", "D"])
        self.snapshot["slots"]["D"]["accepts"] = ["microplate_384"]
        self.assertIsNone(self.route()["duration_s"])
        self.assertEqual(self.route()["steps"], [])

    def test_blocked_source_or_occupied_destination(self):
        for port, change in (("A", {"access_open": False}), ("D", {"occupant": "Q"})):
            with self.subTest(port=port):
                snap = _ring()
                snap["slots"][port].update(change)
                result = plan(_inventory(snap), "P", "D")
                self.assertFalse(result["available"])
                self.assertEqual(result["duration_s"], 2.4)

    def test_confirmed_origin_only_and_zero_step_arrival(self):
        self.assertEqual(self.route("A"), {"carrier": "P", "from": "A", "to": "A", "available": True,
                                          "duration_s": 0.0, "steps": []})
        self.snapshot["carriers"]["P"]["confirmed"] = False
        self.assertIsNone(self.route("A")["duration_s"])
        self.assertFalse(self.route()["available"])
        self.snapshot["carriers"]["P"]["confirmed"] = True
        self.snapshot["slots"]["A"]["occupant"] = "Q"
        self.assertIsNone(self.route()["from"])
        self.assertEqual(self.route()["steps"], [])

    def test_store_and_retrieve_follow_the_same_first_step_rules(self):
        # 从公开行直接构造两种板库首段，分别验证有板和空中转位的可用标记。
        for first, second in (("store_plate", "retrieve_plate"), ("retrieve_plate", "store_plate")):
            with self.subTest(first=first):
                inv = _inventory(self.snapshot)
                inv["routes"] = {
                    "first": {"device": "east", "action": first, "from": "A", "to": "B",
                              "duration_s": 0.1, "available": True},
                    "second": {"device": "east", "action": second, "from": "B", "to": "D",
                               "duration_s": 0.2, "available": False},
                }
                result = plan(inv, "P", "D")
                self.assertTrue(result["available"])
                self.assertEqual(result["duration_s"], 0.3)
                self.assertEqual([s["action"] for s in result["steps"]], [first, second])
                inv["routes"]["first"]["available"] = False
                self.assertFalse(plan(inv, "P", "D")["available"])

    def test_ties_are_stable_and_prefer_fewer_steps(self):
        self.snapshot["devices"]["west"]["transport"]["duration_s"] = 1.2
        self.snapshot["devices"]["extra"] = _transport(1.2, [("A", "B")])
        inv = _inventory(self.snapshot)
        result = plan(inv, "P", "D")
        self.assertEqual(result["steps"][0]["device"], "east")
        inv["routes"] = dict(reversed(inv["routes"].items()))
        self.assertEqual(plan(inv, "P", "D"), result)
        self.snapshot["devices"]["direct"] = _transport(2.4, [("A", "D")])
        self.assertEqual([s["device"] for s in self.route()["steps"]], ["direct"])

    def test_invalid_or_unknown_route_duration_does_not_grant_a_shortcut(self):
        for duration in (None, 0, -1, True, float("nan"), float("inf"), 0.0000001):
            with self.subTest(duration=duration):
                self.snapshot["devices"]["direct"] = _transport(duration, [("A", "D")])
                self.assertEqual(self.route()["duration_s"], 2.4)

    def test_unknown_ids(self):
        inv = _inventory(self.snapshot)
        with self.assertRaisesRegex(ValueError, "carrier"):
            plan(inv, "unknown", "A")
        with self.assertRaisesRegex(ValueError, "port"):
            plan(inv, "P", "unknown")


if __name__ == "__main__":
    unittest.main()
