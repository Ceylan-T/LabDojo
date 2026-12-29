"""Host configuration, connected transfer and the historical CLI demo."""
from contextlib import closing
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from labdojo.cli.server import Service
from labdojo.cli.session import DEFAULT_SCENARIO, Session
from labdojo.cli.unified_world import UnifiedWorldConfigError
from labdojo.paths import ROOT
from labdojo.sdk import LocalLab


class TransportEntryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="ld-tx-", dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sock = self.root / "s.sock"
        self.token = self.root / "s.tok"
        self.host_env = dict(os.environ, PYTHONPATH=str(ROOT.parent))
        for key in ("LAB_SOCKET", "LAB_TOKEN_FILE"):
            self.host_env.pop(key, None)
        self.env = dict(self.host_env, LAB_SOCKET=str(self.sock), LAB_TOKEN_FILE=str(self.token))
        self.serve = [sys.executable, "-PB", "-m", "labdojo", "serve",
                      "--socket", str(self.sock), "--token-file", str(self.token)]

    def command(self, *args, rc=0):
        proc = subprocess.run(args, cwd=self.root, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, rc, proc.stderr or proc.stdout[:250])
        return proc.stdout if rc == 0 else proc.stderr

    def test_only_new_host_sessions_accept_mode(self):
        self.assertIn("--transport-mode", self.command(*self.serve, "--help"))
        for extra in [("--scenario", str(DEFAULT_SCENARIO), "--transport-mode", "auto"),
                      ("--transport-mode", "AUTO"), ("--transport-mode", "")]:
            self.assertIn("--transport-mode", self.command(*self.serve, *extra, rc=2))
        for opts in [dict(scenario=DEFAULT_SCENARIO, transport_mode="auto"),
                     *(dict(transport_mode=v) for v in ["", "invalid", True, [], 1])]:
            with self.assertRaises(UnifiedWorldConfigError):
                LocalLab(**opts)
            with self.assertRaises(UnifiedWorldConfigError):
                Service(self.sock, self.token, **opts)
        with closing(Session()) as session:
            with self.assertRaises(UnifiedWorldConfigError):
                Service(self.sock, self.token, session=session, transport_mode="direct")
        self.assertFalse(self.sock.exists() or self.token.exists())

    def test_sdk_and_existing_scenario(self):
        with LocalLab() as lab:
            self.assertEqual(lab.command("task")["result"]["transport_mode"], "auto")
        for mode in ("auto", "explicit", "direct"):
            with LocalLab(transport_mode=mode) as lab:
                self.assertEqual(lab.command("task")["result"]["transport_mode"], mode)
                self.assertFalse(lab.command("transfer", "P1", "--to", "B", "--transport-mode", "direct")["ok"])
                receipt = lab.command("transfer", "P1", "--to", "B")
                self.assertEqual(receipt["ok"], mode != "explicit")
        preview = ROOT / "examples" / "preview.toml"
        with LocalLab(preview) as lab:
            self.assertNotIn("transport_mode", lab.command("task")["result"])
            self.assertFalse(lab.command("transfer", "P1", "--to", "B")["ok"])
        with Service(self.sock, self.token, preview) as svc:
            self.assertNotIn("transport_mode", svc.session.public_snapshot())

    def test_real_service_cli_and_standalone_demo(self):
        launcher = [sys.executable, "-PB", "-m", "labdojo"]
        self.assertIn("transfer PLATE --to", self.command(*launcher, "transfer", "--help"))
        for extra in ([], ["--formats"]):
            self.assertTrue(self.command(*launcher, "transfer", *extra).strip())
        for mode, moves, elapsed in (("auto", 6, 10.25), ("direct", 1, 1.25), ("explicit", 0, 0)):
            # The default host uses the spur layout. Reusing a request ID must not charge twice.
            extra = [] if mode == "auto" else ["--transport-mode", mode]
            with subprocess.Popen([*self.serve, *extra], cwd=self.root, env=self.host_env,
                                  text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as server:
                try:
                    deadline = time.monotonic() + 20
                    while not self.sock.exists() and server.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.025)
                    for path in (self.sock, self.token):
                        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                    task = json.loads(self.command(*launcher, "--json", "task"))["result"]
                    self.assertEqual(task["transport_mode"], mode)
                    if moves:
                        cmd = ["--request-id", "once", "transfer", "P1", "--to", "clariostar_2"]
                        self.assertIn("clariostar_2.tray", self.command(*launcher, *cmd))
                        msg = json.loads(self.command(*launcher, "--json", *cmd))
                        self.assertEqual(msg["result"]["moves"], moves)
                        self.assertEqual(msg["time_s"], elapsed)
                        self.assertEqual(msg["result"]["duration_s"], elapsed)
                        if mode == "auto":
                            self.assertEqual([step["to"] for step in msg["result"]["steps"]], [
                                "dock.opentrons_flex", "lane.opentrons_flex", "lane.plate_hotel",
                                "lane.clariostar_2", "dock.clariostar_2", "clariostar_2.tray",
                            ])
                        self.assertIn("clariostar_2.tray", self.command(*launcher, "transfer", "P1", "--to", "B"))
                    else:
                        self.command(*launcher, "transfer", "P1", "--to", "B", rc=6)
                        state = json.loads(self.command(*launcher, "--json", "task"))
                        self.assertEqual(state["time_s"], elapsed)
                finally:
                    if server.poll() is None:
                        server.terminate()
                    try:
                        _, stderr = server.communicate(timeout=8)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.communicate()
                        raise
                self.assertEqual(server.returncode, 0, stderr)
                self.assertFalse(self.sock.exists())
                self.assertFalse(self.token.exists())


if __name__ == "__main__":
    unittest.main()
