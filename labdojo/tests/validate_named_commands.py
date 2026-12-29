"""Names advertised by a lab must work at the next terminal prompt."""

from contextlib import closing
import json
from unittest import TestCase, main
from unittest.mock import patch

from labdojo.cli.replay import replay_jsonl
from labdojo.cli.session import DEFAULT_SCENARIO, Session
from labdojo.labworld import named_commands, transport
from labdojo.labworld.named_arguments import translate


class NamedCommands(TestCase):
    def start(self, mode="auto", version=None):
        scenario = transport.default_scenario(DEFAULT_SCENARIO, mode)
        if version:
            scenario["public"]["version"] = version
        session = Session(scenario)
        self.addCleanup(session.close)
        return session

    def cmd(self, session, *argv, success=True):
        reply = named_commands.execute(session, list(argv), interface="cli")
        body = reply.to_dict()
        self.assertNotEqual(reply.exit_code, 4, body.get("error"))
        self.assertEqual(reply.ok, success, (argv, body.get("error")))
        return body

    def test_flex_bound_arm_auto_and_explicit(self):
        for mode in ("auto", "explicit"):
            with self.subTest(mode=mode):
                s = self.start(mode)
                world = s.unified_session
                arm = "arm_opentrons_flex"
                installed = world.adapters
                self.assertEqual(len(installed), 182)
                self.assertEqual(installed[arm].asset_id, "pf400_z750")
                self.assertEqual(installed[arm].device_id, arm)
                units = [x for x in installed.values() if getattr(x, "asset_id", None) == "pf400_z750"]
                self.assertEqual(len(units), 85)
                self.assertEqual(len(set(map(id, units))), 85)
                self.assertNotIn("arx_x5", installed)
                self.assertNotIn("arx_x5", world.transport)
                stations = self.cmd(s, "lab", "stations", "--limit", "100")["result"]["stations"]
                self.assertEqual(len({row["arm"] for row in stations if row["arm"]}), 90)
                flex = next(row for row in stations if row["id"] == "opentrons_flex")
                self.assertEqual(flex["arm"], arm)
                port = "opentrons_flex.destination"
                self.assertIn(port, flex["entries"])
                self.assertEqual(self.cmd(s, "read", arm)["result"]["asset"], "pf400_z750")
                self.cmd(s, "call", "arx_x5", "move_carrier", "--carrier", "P1", "--to", port, success=False)
                self.assertEqual(s.world.time_us, 0)
                plan = self.cmd(s, "lab", "path", "--carrier", "P1", "--to", port)["result"]
                self.assertEqual([step["device"] for step in plan["steps"]], ["planar_motor_platform", arm])
                self.assertEqual(plan["steps"][-1]["from"], flex["dock"])
                if mode == "auto":
                    trip = self.cmd(s, "transfer", "P1", "--to", port)["result"]
                    self.assertEqual(trip["steps"][-1]["device"], arm)
                    self.assertEqual(trip["to"], port)
                else:
                    for step in plan["steps"]:
                        move = self.cmd(s, "call", step["device"], step["action"], "--args",
                                        json.dumps({"carrier": "P1", "to": step["to"]}))
                        self.assertEqual(move["result"]["device"], step["device"])
                        self.assertEqual(move["result"]["to_port"], step["to"])
                        self.assertEqual(move["parameters"]["to"]["value"], step["to"])
                self.assertEqual(s.world.carrier_location("P1"), ("flex", "destination"))
                self.assertEqual(s.world.time_us, 2_500_000)
                self.assertEqual(s.remaining()["moves"], 98)
                self.assertEqual(self.cmd(s, "list", "--kind", "plates")["result"]["plates"][0]["port"], port)

    def test_reader_roundtrip_aliases_and_evidence(self):
        # A spur adds the lane entrance and exit. Replaying aliases must not add another trip.
        for version, expected_us, steps in ((8, 7_750_000, 4), (9, 10_250_000, 6)):
            with self.subTest(version=version):
                self._reader_roundtrip(version, expected_us, steps)

    def _reader_roundtrip(self, version, expected_us, steps):
        s = self.start(version=version)
        listing = self.cmd(s, "list", "--action", "read_absorbance")["result"]["devices"]
        self.assertEqual(set(listing), {"clariostar_1", "clariostar_2"})
        self.assertFalse(listing["clariostar_1"]["available"])
        self.assertTrue(listing["clariostar_2"]["available"])
        chosen = "clariostar_2"
        path = self.cmd(s, "lab", "path", "--carrier", "P1", "--to", chosen)["result"]
        self.assertEqual(path["to"], chosen + ".tray")
        self.assertEqual(path["steps"][-1]["device"], "arm_" + chosen)
        self.assertEqual(path["steps"][-1]["from"], "dock." + chosen)
        self.assertEqual(path["steps"][0]["to"], "dock.opentrons_flex")
        self.cmd(s, "batch", "--dry-run", "--text", "lab transfer P1 --to " + chosen)
        self.assertEqual(s.world.time_us, 0)
        cmd = ["--request-id", "B", "transfer", "P1", "--to"]
        receipt = self.cmd(s, *cmd, chosen)
        self.assertEqual(receipt["request_id"], "B")
        for alias in ("reader_B", "B"):
            self.assertEqual(receipt, self.cmd(s, *cmd, alias))
        self.assertEqual(len(path["steps"]), steps)
        self.assertEqual(s.world.time_us, expected_us)
        self.cmd(s, "call", chosen, "close_tray")
        job = self.cmd(s, "call", chosen, "read_absorbance", "--wavelength", "450", "--wells", "A1,A2")["job"]
        self.assertEqual(job, chosen + "/read-1")
        self.assertEqual(self.cmd(s, "read", chosen)["result"]["public_state"]["active_job_id"], job)
        self.assertTrue(self.cmd(s, "wait", job)["done"])
        result = self.cmd(s, "result", job)["result"]
        self.assertEqual(result["device"], chosen)
        self.assertEqual(result["plate_id"], "P1")
        self.assertEqual([m["well"] for m in result["measurements"]], ["A1", "A2"])
        self.assertEqual(s.world.time_us, expected_us + 6_000_000)
        self.cmd(s, "note", "B")
        entries = self.cmd(s, "log", "--last", "10")["result"]["entries"]
        self.assertTrue(any(e.get("job") == job for e in entries))
        self.assertTrue(any(e.get("arguments", {}).get("text") == "B" for e in entries))
        s.close()
        text = s.evaluator_jsonl()
        records = [json.loads(line) for line in text.splitlines()]
        requests = [r for r in records if r.get("command") == "transfer" and r.get("request_id") == "B"]
        self.assertTrue(requests)
        self.assertEqual(requests[0]["arguments"]["to"], chosen)
        self.assertEqual(requests[0]["arguments"]["_cli_request"]["argv"][-1], "B")
        receipt = next(r for r in records if r.get("request_seq") == requests[0]["seq"])
        self.assertEqual(receipt["result"]["to"], chosen + ".tray")
        self.assertEqual(receipt["result"]["steps"][-1]["device"], "arm_" + chosen)
        self.assertEqual(receipt["hidden_state"]["public_receipt"]["result"]["to"], "B.tray")
        with closing(replay_jsonl(text)) as restored:
            self.assertEqual(restored.world.carrier_location("P1"), ("B", "tray"))
            self.assertEqual(restored.remaining(), s.remaining())

    def test_interrupted_trip_distinguishes_the_goal_from_the_actual_stop(self):
        s = self.start()
        mover = s.unified_session.adapters["maglev_line"]
        inspect = mover.inspect

        def interlock():
            state = inspect()
            return dict(state, state="faulted") if s.world.time_us else state

        with patch.object(mover, "inspect", interlock):
            reply = named_commands.execute(s, ["transfer", "P1", "--to", "clariostar_2"], interface="cli")
        self.assertEqual(reply.exit_code, 3)
        progress = json.loads(reply.to_json())["side_effects"]["transfer"]
        self.assertEqual(progress["to"], "dock.opentrons_flex")
        self.assertEqual(progress["destination"], "clariostar_2.tray")
        self.assertIn("toward clariostar_2.tray", reply.to_text())
        self.assertNotIn("B.tray", reply.to_text())
        self.assertEqual(s.world.carrier_location("P1"), ("dock", "flex"))
        # A Flex slot may contain a carrier whose name looks like a device.
        custody = {"confirmed_positions": {"destination": "B"}}
        names = named_commands.log_names(s)
        self.assertEqual(named_commands.project(custody, names), custody)
        slots = {"from_slot": ["dock", "flex"], "to_slot": ["B", "tray"], "slot": ["bench", "B"]}
        self.assertEqual(named_commands.project(slots, names), {
            "from_slot": ["dock", "opentrons_flex"], "to_slot": ["clariostar_2", "tray"], "slot": ["bench", "B"],
        })

    def test_multiple_instances_never_pick_the_first(self):
        s = self.start()
        self.assertIn("--to DEVICE|PORT", self.cmd(s, "help", "lab")["result"]["usage"])
        self.assertIn("dock.clariostar_2", named_commands.execute(
            s, ["lab", "stations", "--action", "read_absorbance"], interface="cli").to_text())
        self.assertNotIn("?", named_commands.execute(s, ["task"], interface="cli").to_text())
        before = s.public_snapshot()
        for command in (
            "read clariostar", "describe reader", "instrument describe absorbance_reader",
            "transfer P1 --to clariostar.tray", "lab path --carrier P1 --to dock.clariostar",
            "status clariostar/read-1", "call arm_clariostar move_carrier --carrier P1 --to bench.out",
        ):
            error = self.cmd(s, *command.split(), success=False)["error"]
            self.assertEqual(error["error_id"], "AmbiguousName")
            self.assertEqual(len(error["options"]), 2)
        choices = self.cmd(s, "describe", "pf400_z750", success=False)["error"]["options"]
        self.assertEqual(len(choices), 85)
        self.assertIn("arm_opentrons_flex", choices)
        self.cmd(s, "batch", "--text", "transfer P1 --to clariostar_2\nread clariostar", success=False)
        self.assertEqual(before, s.public_snapshot())
        error = self.cmd(s, "transfer", "P1", "--to", "opentrons_flex", success=False)["error"]
        self.assertIn("opentrons_flex.destination", error["message"])
        self.assertEqual(s.world.time_us, 0)

    def test_versioned_legacy_installation(self):
        s = self.start(version=4)
        self.assertEqual(s.unified_session.adapters["arx_x5"].asset_id, "arx_x5")
        self.assertNotIn("arm_opentrons_flex", s.unified_session.adapters)
        trip = self.cmd(s, "transfer", "P1", "--to", "flex.destination")["result"]
        self.assertEqual(trip["steps"][-1]["device"], "arx_x5")
        self.assertEqual(trip["to"], "flex.destination")

    def test_identifiers_are_position_sensitive(self):
        resolve = {"clariostar_2": "B", "clariostar_2.tray": "B.tray"}.get

        def name(key):
            return resolve(key, key)

        for cmd in (["submit", "--answer", '{"job":"clariostar_2"}'], ["note", "clariostar_2"],
                    ["list", "--carrier", "clariostar_2"], ["transfer", "clariostar_2", "--to", "bench.out"],
                    ["call", "world", "move_carrier", "--args", '{"to":"bad","to":"clariostar_2.tray"}']):
            self.assertEqual(translate(cmd, name), cmd)
        for flag in ("--target-slot", "--park-port"):
            command = ["call", "device", "operation", flag, "clariostar_2.tray"]
            self.assertEqual(translate(command, name)[-1], "B.tray")
        commands = ["batch", "--text", "# clariostar_2\nlab read clariostar_2\nnote clariostar_2"]
        self.assertEqual(translate(commands, name)[-1], "# clariostar_2\nlab read B\nnote clariostar_2")


if __name__ == "__main__":
    main()
