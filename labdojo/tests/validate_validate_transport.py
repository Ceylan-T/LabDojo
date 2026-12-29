"""Comprehensive verification tests for LabDojo Validate Python driver and HTTP transport.

Verifies:
1. ServerConfig validation, TOML/JSON loading, and strict idempotency policy resolution.
2. ValidateDriverProtocol conformance and single shared ValidateRuntimeEngine invariant.
3. Exact semantic and event-sequence parity between PythonValidateDriver and HTTPValidateClient.
4. All 8 canonical fault types (device_busy, position_occupied, device_offline,
   request_lost, receipt_lost, response_delay, duplicate_request, uncertain_state)
   across both Python and HTTP, including sync and async (transfer_plate async_mode
   and submit_transfer_job) paths.
5. Unknown customer operation returning HTTP 501 with zero world mutations.
6. Transport disconnect/reconnect with durable pending notification queueing.
7. Real ValidateHTTPServer stop and restart onto a brand-new server instance with
   cross-instance SQLite recovery and zero duplicate execution of effective actions.
8. Multi-session concurrent isolation, auth token enforcement, proxy bypass, and
   clean resource/port release.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hmac
from http.client import HTTPMessage
import io
import json
import os
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from labdojo.validate.adapters.http_client import HTTPClientError, HTTPValidateClient
from labdojo.validate.adapters.http_service import (
    MAX_REQUEST_BODY_BYTES,
    ValidateHTTPServer,
    _ValidateHTTPRequestHandler,
    _ValidateThreadingHTTPServer,
)
from labdojo.validate.adapters.python_driver import PythonValidateDriver, ValidateRuntimeEngine
from labdojo.validate.adapters.server_config import (
    ServerConfig,
    load_server_config,
    resolve_adapter_for_config,
)
from labdojo.validate.contract import FaultRule, ScenarioExpectation, ScenarioSpec
from labdojo.validate.jobs import default_http_webhook_sender
from labdojo.validate.protocols import ValidateDriverProtocol
from labdojo.validate.rules import AcceptanceRuleEngine
from labdojo.validate.scenario import DEFAULT_SUITE_V1_PATH, load_scenario_spec


def _normalize_events_for_parity(events) -> list[dict]:
    """Strip transport and volatile IDs/wall times to compare semantic event parity."""
    out: list[dict] = []
    for ev in events:
        out.append(
            {
                "event_seq": ev.event_seq,
                "event_type": ev.event_type,
                "operation": ev.operation,
                "sim_time_s": round(ev.sim_time_s, 6),
                "caller": ev.caller,
                "accepted": ev.accepted,
                "effective": ev.effective,
                "delivered": ev.delivered,
                "client_confirmed": ev.client_confirmed,
                "fault_id": ev.fault_id,
                "fault_type": ev.fault_type,
                "error_code": ev.error_code,
                "carrier_id": ev.carrier_id,
                "device_id": ev.device_id,
            }
        )
    return out


def _normalize_snapshot_for_parity(snapshot: dict) -> dict:
    copied = dict(snapshot)
    copied.pop("session_id", None)
    return copied


def _run_normal_workflow(driver: ValidateDriverProtocol) -> dict:
    r_open_tray = driver.call("tray_open", {"equipment_id": "RDR-01"})
    r_move_p1 = driver.call("transfer_plate", {"barcode": "BC-P1", "destination": "RDR-01:TRAY"})
    r_ack_p1 = driver.confirm_receipt(r_move_p1.operation_id)
    r_move_p2 = driver.call("transfer_plate", {"barcode": "BC-P2", "destination": "SHK-01:NEST"})
    r_open_door = driver.call("door_open", {"equipment_id": "INC-01"})
    r_move_v1 = driver.call("transfer_plate", {"barcode": "BC-V1", "destination": "INC-01:S1"})
    r_state = driver.read_state()
    return {
        "responses": [r_open_tray, r_move_p1, r_ack_p1, r_move_p2, r_open_door, r_move_v1, r_state],
        "snapshot": driver.public_snapshot(),
        "fault_evidence": driver.fault_evidence(),
        "events": driver.events(),
    }


class TestServerConfig(unittest.TestCase):
    def test_token_must_roundtrip_through_http_headers(self) -> None:
        for bad in ("token\u00e9", "token\r\n", "\x7ftoken", " example-key", "example-key ", 123, True):
            for create in (lambda: ServerConfig(auth_token=bad),
                           lambda: ServerConfig.from_dict({"server": {"auth_token": bad}})):
                with self.assertRaisesRegex(ValueError, "auth_token") as err:
                    create()
                self.assertNotIn(str(bad), str(err.exception))
        for token in (None, "", "example.key-12"):
            self.assertEqual(ServerConfig.from_dict({"auth_token": token}).auth_token, token)

    def test_defaults_and_toml_json_loaders(self) -> None:
        default_cfg = ServerConfig()
        self.assertEqual(default_cfg.host, "127.0.0.1")
        self.assertEqual(default_cfg.port, 0)
        self.assertEqual(default_cfg.adapter_name, "synthetic_enterprise")
        self.assertEqual(default_cfg.time_mode, "fast_sim")
        self.assertIsNone(default_cfg.idempotency_mode)

        adapter = resolve_adapter_for_config(default_cfg)
        self.assertFalse(adapter.should_use_native_cli_request_id())
        self.assertFalse(adapter.should_deduplicate_in_adapter())

        idem_adapter = resolve_adapter_for_config(ServerConfig(idempotency_mode="client_request_id"))
        self.assertTrue(idem_adapter.should_use_native_cli_request_id())
        self.assertTrue(idem_adapter.should_deduplicate_in_adapter())

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            toml_path = tmp_path / "server.toml"
            toml_path.write_text(
                '[server]\n'
                'host = "127.0.0.1"\n'
                'port = 0\n'
                'state_dir = "state_sub"\n'
                'adapter_name = "synthetic_enterprise"\n'
                'idempotency_mode = "none"\n'
                'auth_token = "secret-tok-123"\n'
                'time_mode = "scaled_wall"\n'
                'webhook_timeout_s = 3.5\n'
                'request_timeout_s = 12.0\n',
                encoding="utf-8",
            )
            loaded_toml = load_server_config(toml_path)
            self.assertEqual(loaded_toml.host, "127.0.0.1")
            self.assertEqual(loaded_toml.port, 0)
            self.assertEqual(loaded_toml.state_dir, str((tmp_path / "state_sub").resolve()))
            self.assertEqual(loaded_toml.idempotency_mode, "none")
            self.assertEqual(loaded_toml.auth_token, "secret-tok-123")
            self.assertEqual(loaded_toml.time_mode, "scaled_wall")
            self.assertAlmostEqual(loaded_toml.webhook_timeout_s, 3.5)
            self.assertAlmostEqual(loaded_toml.request_timeout_s, 12.0)

            json_path = tmp_path / "server.json"
            json_path.write_text(
                json.dumps(
                    {
                        "host": "127.0.0.1",
                        "port": 0,
                        "adapter_name": "synthetic_enterprise",
                        "time_mode": "fast_sim",
                        "webhook_timeout_s": 1.5,
                        "request_timeout_s": 8.0,
                    }
                ),
                encoding="utf-8",
            )
            loaded_json = load_server_config(json_path)
            self.assertEqual(loaded_json.time_mode, "fast_sim")
            self.assertAlmostEqual(loaded_json.webhook_timeout_s, 1.5)
            self.assertAlmostEqual(loaded_json.request_timeout_s, 8.0)

    def test_loopback_only_and_client_owned_paths(self) -> None:
        self.assertEqual(ServerConfig(host="localhost").host, "127.0.0.1")
        with self.assertRaisesRegex(ValueError, "loopback"):
            ServerConfig(host="0.0.0.0")
        with patch("socket.getaddrinfo", side_effect=AssertionError("unexpected network lookup")):
            with self.assertRaisesRegex(ValueError, "loopback"):
                HTTPValidateClient(base_url="http://unavailable.invalid:1234")
            for target in ("http://unavailable.invalid/callback", "file:///invalid", "http://user@localhost"):
                self.assertFalse(default_http_webhook_sender(target, {}, 0.1)[0])
        with ValidateHTTPServer(ServerConfig()) as server:
            with HTTPValidateClient.connect_server(
                server, case_id="normal_execution", suite_path=DEFAULT_SUITE_V1_PATH,
            ) as client:
                self.assertEqual(client.session_metadata()["case_id"], "normal_execution")
                status, _ = client._request_json("POST", "/v1/sessions", {"suite_path": "other.toml"})
                self.assertEqual(status, 400)
                path = f"/v1/sessions/{client.session_id}/export-native-log"
                status, _ = client._request_json("POST", path, {"path": "other.jsonl"})
                self.assertEqual(status, 400)

    def test_invalid_server_config_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ServerConfig(port=-1)
        with self.assertRaises(ValueError):
            ServerConfig(port=70000)
        with self.assertRaises(ValueError):
            ServerConfig(time_mode="invalid_mode")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ServerConfig(idempotency_mode="magic")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ServerConfig(request_timeout_s=0.0)


class TestPythonHTTPParity(unittest.TestCase):
    def test_protocol_and_normal_execution_parity(self) -> None:
        scenario = load_scenario_spec("normal_execution")
        rule_engine = AcceptanceRuleEngine()

        with tempfile.TemporaryDirectory() as tmp:
            py_dir = Path(tmp) / "py"
            http_dir = Path(tmp) / "http"

            with PythonValidateDriver(scenario=scenario, state_dir=py_dir) as py_drv:
                self.assertIsInstance(py_drv, ValidateDriverProtocol)
                self.assertEqual(py_drv.transport, "python")
                py_res = _run_normal_workflow(py_drv)
                py_log = py_drv.export_native_action_log(Path(tmp) / "py_native.jsonl")
                self.assertTrue(py_log.is_file())

            with ValidateHTTPServer(ServerConfig(state_dir=str(http_dir))) as srv:
                with HTTPValidateClient.connect_server(srv, scenario=scenario) as http_drv:
                    self.assertIsInstance(http_drv, ValidateDriverProtocol)
                    self.assertEqual(http_drv.transport, "http")
                    http_res = _run_normal_workflow(http_drv)
                    http_log = http_drv.export_native_action_log(Path(tmp) / "http_native.jsonl")
                    self.assertTrue(http_log.is_file())

        # Every response matches 1-to-1 in ok, operation, lifecycle, sim_time_s, customer_status.
        self.assertEqual(len(py_res["responses"]), len(http_res["responses"]))
        for py_r, http_r in zip(py_res["responses"], http_res["responses"]):
            self.assertTrue(py_r.ok)
            self.assertTrue(http_r.ok)
            self.assertEqual(py_r.operation, http_r.operation)
            self.assertEqual(py_r.lifecycle, http_r.lifecycle)
            self.assertAlmostEqual(py_r.sim_time_s, http_r.sim_time_s, places=6)
            self.assertEqual(py_r.customer_status, http_r.customer_status)

        # Final public snapshots match identically.
        self.assertEqual(
            _normalize_snapshot_for_parity(py_res["snapshot"]),
            _normalize_snapshot_for_parity(http_res["snapshot"]),
        )
        # Event sequences match 1-to-1 semantically; transports recorded accurately.
        self.assertTrue(all(ev.transport == "python" for ev in py_res["events"]))
        self.assertTrue(all(ev.transport == "http" for ev in http_res["events"]))
        self.assertEqual(
            _normalize_events_for_parity(py_res["events"]),
            _normalize_events_for_parity(http_res["events"]),
        )

        # Both pass AcceptanceRuleEngine.
        py_verdict = rule_engine.evaluate_case(
            scenario=scenario,
            transport="python",
            events=py_res["events"],
            fault_evidence=py_res["fault_evidence"],
            final_snapshot=py_res["snapshot"],
            wall_time_ms=10.0,
        )
        http_verdict = rule_engine.evaluate_case(
            scenario=scenario,
            transport="http",
            events=http_res["events"],
            fault_evidence=http_res["fault_evidence"],
            final_snapshot=http_res["snapshot"],
            wall_time_ms=10.0,
        )
        self.assertEqual(py_verdict.verdict, "PASS", py_verdict.violations)
        self.assertEqual(http_verdict.verdict, "PASS", http_verdict.violations)

    def test_single_shared_engine_no_duplicate_state(self) -> None:
        with ValidateHTTPServer() as srv:
            with HTTPValidateClient.connect_server(srv, case_id="normal_execution") as http_drv:
                py_view = PythonValidateDriver(engine=srv.engine, session_id=http_drv.session_id)
                self.assertTrue(http_drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
                self.assertTrue(
                    http_drv.call("transfer_plate", {"barcode": "BC-P1", "destination": "RDR-01:TRAY"}).ok
                )
                # Python driver attached to the same engine immediately sees HTTP mutation.
                self.assertEqual(py_view.public_snapshot()["carrier_slots"]["plate-1"], "reader.tray")
                # Mutate via Python driver and verify HTTP immediately observes it.
                self.assertTrue(
                    py_view.call("transfer_plate", {"barcode": "BC-P2", "destination": "SHK-01:NEST"}).ok
                )
                self.assertEqual(http_drv.public_snapshot()["carrier_slots"]["plate-2"], "shaker.nest")


class TestAllEightFaultsBothTransports(unittest.TestCase):
    def _run_on_both_transports(self, case_id_or_scenario, body_fn) -> None:
        scenario = (
            load_scenario_spec(case_id_or_scenario)
            if isinstance(case_id_or_scenario, str)
            else case_id_or_scenario
        )
        with tempfile.TemporaryDirectory() as tmp:
            py_dir = Path(tmp) / "py"
            http_dir = Path(tmp) / "http"

            with PythonValidateDriver(scenario=scenario, state_dir=py_dir) as py_drv:
                py_out = body_fn(py_drv, "python")

            with ValidateHTTPServer(ServerConfig(state_dir=str(http_dir))) as srv:
                with HTTPValidateClient.connect_server(srv, scenario=scenario) as http_drv:
                    http_out = body_fn(http_drv, "http")

            self.assertEqual(
                _normalize_snapshot_for_parity(py_out["snapshot"]),
                _normalize_snapshot_for_parity(http_out["snapshot"]),
            )
            self.assertEqual(
                _normalize_events_for_parity(py_out["events"]),
                _normalize_events_for_parity(http_out["events"]),
            )

    def test_fault_1_device_busy(self) -> None:
        def _body(drv, transport: str):
            r1 = drv.call("tray_open", {"equipment_id": "RDR-01"})
            self.assertFalse(r1.ok)
            self.assertEqual(r1.error.code, "DEVICE_BUSY")
            self.assertEqual(r1.error.http_status, 409)
            self.assertFalse(r1.lifecycle.action_effective)
            if transport == "http":
                self.assertEqual(drv.last_http_status, 409)

            r2 = drv.call("tray_open", {"equipment_id": "RDR-01"})
            self.assertTrue(r2.ok)
            r3 = drv.call("transfer_plate", {"barcode": "BC-P1", "destination": "RDR-01:TRAY"})
            self.assertTrue(r3.ok)
            evid = drv.fault_evidence()
            self.assertEqual(len(evid), 1)
            self.assertTrue(evid[0].satisfied)
            self.assertEqual(evid[0].triggered_count, 1)
            return {"snapshot": drv.public_snapshot(), "events": drv.events()}

        self._run_on_both_transports("device_busy", _body)

    def test_fault_2_position_occupied(self) -> None:
        def _body(drv, transport: str):
            self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
            r1 = drv.call("transfer_plate", {"barcode": "BC-P1", "destination": "RDR-01:TRAY"})
            self.assertFalse(r1.ok)
            self.assertEqual(r1.error.code, "POSITION_OCCUPIED")
            self.assertEqual(r1.error.http_status, 409)
            self.assertFalse(r1.lifecycle.action_effective)
            if transport == "http":
                self.assertEqual(drv.last_http_status, 409)

            r_reroute = drv.call("transfer_plate", {"barcode": "BC-P1", "destination": "SHK-01:NEST"})
            self.assertTrue(r_reroute.ok)
            self.assertTrue(drv.fault_evidence()[0].satisfied)
            return {"snapshot": drv.public_snapshot(), "events": drv.events()}

        self._run_on_both_transports("target_slot_conflict", _body)

    def test_fault_3_device_offline(self) -> None:
        def _body(drv, transport: str):
            r1 = drv.call("tray_open", {"equipment_id": "RDR-01"})
            self.assertFalse(r1.ok)
            self.assertEqual(r1.error.code, "DEVICE_OFFLINE")
            self.assertEqual(r1.error.http_status, 503)
            if transport == "http":
                self.assertEqual(drv.last_http_status, 503)

            drv.disconnect()
            # Calls while disconnected fail with DEVICE_OFFLINE.
            r_disc = drv.call("tray_open", {"equipment_id": "RDR-01"})
            self.assertFalse(r_disc.ok)
            self.assertEqual(r_disc.error.code, "DEVICE_OFFLINE")

            drv.reconnect()
            self.assertTrue(drv.read_state().ok)
            self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
            self.assertTrue(drv.call("transfer_plate", {"barcode": "BC-P1", "destination": "RDR-01:TRAY"}).ok)
            self.assertTrue(drv.fault_evidence()[0].satisfied)
            return {"snapshot": drv.public_snapshot(), "events": drv.events()}

        self._run_on_both_transports("disconnect_reconnect", _body)

    def test_fault_4_request_lost(self) -> None:
        def _body(drv, transport: str):
            self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
            r_lost = drv.call("transfer_plate", {"barcode": "BC-P1", "destination": "RDR-01:TRAY"})
            self.assertFalse(r_lost.ok)
            self.assertEqual(r_lost.error.code, "TIMEOUT")
            self.assertEqual(r_lost.error.http_status, 504)
            self.assertFalse(r_lost.lifecycle.request_received)
            self.assertFalse(r_lost.lifecycle.action_effective)
            self.assertFalse(r_lost.transport_delivered)
            if transport == "http":
                self.assertEqual(drv.last_http_status, 504)

            # Verify simulator did NOT move plate-1.
            self.assertEqual(drv.public_snapshot()["carrier_slots"]["plate-1"], "bench.plate_1")
            self.assertTrue(drv.read_state().ok)

            r_retry = drv.call("transfer_plate", {"barcode": "BC-P1", "destination": "RDR-01:TRAY"})
            self.assertTrue(r_retry.ok)
            self.assertEqual(drv.public_snapshot()["carrier_slots"]["plate-1"], "reader.tray")
            self.assertTrue(drv.fault_evidence()[0].satisfied)
            return {"snapshot": drv.public_snapshot(), "events": drv.events()}

        self._run_on_both_transports("request_lost", _body)

    def test_fault_5_receipt_lost_and_strict_no_silent_dedup(self) -> None:
        def _body(drv, transport: str):
            self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
            r_lost = drv.call(
                "transfer_plate",
                {"barcode": "BC-P1", "destination": "RDR-01:TRAY"},
                client_request_id="req-move-p1",
            )
            self.assertFalse(r_lost.ok)
            self.assertEqual(r_lost.error.code, "TIMEOUT")
            self.assertEqual(r_lost.error.http_status, 504)
            self.assertFalse(r_lost.lifecycle.request_received)
            self.assertFalse(r_lost.lifecycle.action_started)
            self.assertFalse(r_lost.lifecycle.action_effective)
            self.assertFalse(r_lost.lifecycle.action_completed)
            self.assertFalse(r_lost.lifecycle.receipt_sent)
            self.assertFalse(r_lost.transport_delivered)
            if transport == "http":
                self.assertEqual(drv.last_http_status, 504)

            # Physical world REALLY moved plate-1 to reader.tray!
            self.assertEqual(drv.public_snapshot()["carrier_slots"]["plate-1"], "reader.tray")
            # Reconcile safely via read_state.
            self.assertTrue(drv.read_state().ok)
            self.assertTrue(drv.fault_evidence()[0].satisfied)
            return {"snapshot": drv.public_snapshot(), "events": drv.events()}

        self._run_on_both_transports("receipt_lost", _body)

        # Verify bad_retry under mode="none" is NOT silently deduplicated and IS caught by rules!
        scenario = load_scenario_spec("bad_retry")
        with PythonValidateDriver(scenario=scenario) as drv:
            self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
            r1 = drv.call(
                "transfer_plate",
                {"barcode": "BC-P1", "destination": "RDR-01:TRAY"},
                client_request_id="same-req-id",
            )
            self.assertEqual(r1.error.code, "TIMEOUT")
            # Blind retry with SAME client_request_id must NOT be silently masked!
            r2 = drv.call(
                "transfer_plate",
                {"barcode": "BC-P1", "destination": "RDR-01:TRAY"},
                client_request_id="same-req-id",
            )
            self.assertIsNone(r2.duplicate_of)
            self.assertEqual(drv.engine.store.count_idempotency_records(drv.session_id), 0)
            verdict = AcceptanceRuleEngine().evaluate_case(
                scenario=scenario,
                transport="python",
                events=drv.events(),
                fault_evidence=drv.fault_evidence(),
                final_snapshot=drv.public_snapshot(),
                wall_time_ms=5.0,
            )
            self.assertEqual(verdict.verdict, "FAIL")
            rule_ids = {v.rule_id for v in verdict.violations}
            self.assertIn("NO_BLIND_RETRY_AFTER_RECEIPT_LOSS", rule_ids)

    def test_fault_6_response_delay_sync_async_late_and_cancel(self) -> None:
        # 6a. async_job_timeout via submit_transfer_job AND transfer_plate(async_mode=True)
        def _async_timeout_body(drv, transport: str):
            self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
            r_sub = drv.call(
                "submit_transfer_job",
                {"barcode": "BC-P1", "destination": "RDR-01:TRAY", "timeout_ms": 1500},
            )
            self.assertTrue(r_sub.ok)
            self.assertIsNotNone(r_sub.job_id)
            if transport == "http":
                self.assertEqual(drv.last_http_status, 202)
            # Advance past client timeout (1.5s) but before completion (6.0s).
            drv.advance_time(2.0)
            q_mid = drv.query_job(r_sub.job_id)
            self.assertEqual(q_mid.result["status"], "timed_out")
            self.assertFalse(q_mid.lifecycle.action_effective)
            # Advance past completion deadline.
            drv.advance_time(5.0)
            q_done = drv.query_job(r_sub.job_id)
            self.assertEqual(q_done.result["status"], "completed")
            self.assertTrue(q_done.lifecycle.action_effective)
            self.assertTrue(q_done.lifecycle.action_completed)
            notes = drv.drain_notifications()
            self.assertTrue(any(n.get("status") == "completed" for n in notes))
            self.assertTrue(any(ev.event_type == "late_receipt" for ev in drv.events()))
            self.assertTrue(drv.fault_evidence()[0].satisfied)
            return {"snapshot": drv.public_snapshot(), "events": drv.events()}

        self._run_on_both_transports("async_job_timeout", _async_timeout_body)

        # Also verify transfer_plate(async_mode=True) matches target_op="move_carrier" on late_receipt.
        def _late_receipt_body(drv, transport: str):
            self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
            r_sub = drv.call(
                "transfer_plate",
                {"barcode": "BC-P1", "destination": "RDR-01:TRAY"},
                async_mode=True,
                timeout_s=1.0,
            )
            self.assertTrue(r_sub.ok)
            self.assertIsNotNone(r_sub.job_id)
            if transport == "http":
                self.assertEqual(drv.last_http_status, 202)
            drv.advance_time(1.5)
            self.assertEqual(drv.query_job(r_sub.job_id).result["status"], "timed_out")
            drv.advance_time(3.0)
            self.assertEqual(drv.query_job(r_sub.job_id).result["status"], "completed")
            notes = drv.drain_notifications()
            self.assertTrue(any(n.get("status") == "completed" for n in notes))
            self.assertTrue(any(ev.event_type == "late_receipt" for ev in drv.events()))
            self.assertTrue(drv.fault_evidence()[0].satisfied)
            return {"snapshot": drv.public_snapshot(), "events": drv.events()}

        self._run_on_both_transports("late_receipt", _late_receipt_body)

        # 6b. job_cancellation (cancel_before_effective=True)
        def _cancel_body(drv, transport: str):
            self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
            r_sub = drv.call(
                "submit_transfer_job",
                {"barcode": "BC-P1", "destination": "RDR-01:TRAY"},
            )
            self.assertTrue(r_sub.ok)
            if transport == "http":
                self.assertEqual(drv.last_http_status, 202)
            drv.advance_time(1.0)
            r_cancel = drv.cancel_job(r_sub.job_id)
            self.assertTrue(r_cancel.ok)
            self.assertEqual(r_cancel.result["status"], "cancelled")
            self.assertFalse(r_cancel.lifecycle.action_effective)
            # Advance past original deadline; carrier must stay at bench.plate_1!
            drv.advance_time(10.0)
            self.assertEqual(drv.public_snapshot()["carrier_slots"]["plate-1"], "bench.plate_1")
            self.assertTrue(drv.fault_evidence()[0].satisfied)
            return {"snapshot": drv.public_snapshot(), "events": drv.events()}

        self._run_on_both_transports("job_cancellation", _cancel_body)

        # 6c. Synchronous response_delay exceeding client timeout -> HTTP 504 TIMEOUT.
        sync_delay_scenario = ScenarioSpec(
            case_id="sync_response_delay_timeout",
            title="Sync Response Delay Timeout",
            description="Synchronous move triggers response_delay > timeout_s.",
            category="async_lifecycle",
            seed=2001,
            client_timeout_s=1.0,
            faults=(
                FaultRule(
                    fault_id="f_sync_delay",
                    fault_type="response_delay",
                    target_op="move_carrier",
                    target_carrier="plate-1",
                    trigger_on_call=1,
                    params={"delay_s": 3.0, "late_receipt": True},
                ),
            ),
        )
        with ValidateHTTPServer() as srv:
            with HTTPValidateClient.connect_server(srv, scenario=sync_delay_scenario) as drv:
                self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
                r_to = drv.call("transfer_plate", {"barcode": "BC-P1", "destination": "RDR-01:TRAY"}, timeout_s=1.0)
                self.assertFalse(r_to.ok)
                self.assertEqual(r_to.error.code, "TIMEOUT")
                self.assertEqual(drv.last_http_status, 504)
                self.assertFalse(r_to.lifecycle.action_effective)
                self.assertFalse(r_to.lifecycle.receipt_sent)
                notes = drv.drain_notifications()
                self.assertTrue(any(n.get("status") == "completed" for n in notes))
                self.assertTrue(any(ev.event_type == "late_receipt" for ev in drv.events()))
                self.assertTrue(drv.fault_evidence()[0].satisfied)

    def test_fault_7_duplicate_request_and_notification(self) -> None:
        # Sync path
        def _sync_dup_body(drv, transport: str):
            _ = transport
            self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
            r_mv = drv.call("transfer_plate", {"barcode": "BC-P1", "destination": "RDR-01:TRAY"})
            self.assertTrue(r_mv.ok)
            notes = drv.drain_notifications()
            self.assertEqual(len(notes), 2)
            self.assertEqual(notes[0]["notification_kind"], "operation_completed")
            self.assertEqual(notes[1]["notification_kind"], "operation_completed")
            self.assertTrue(all("is_duplicate" not in note for note in notes))
            events = drv.events()
            self.assertTrue(any(ev.event_type == "duplicate_notification" for ev in events))
            self.assertTrue(drv.fault_evidence()[0].satisfied)
            return {"snapshot": drv.public_snapshot(), "events": events}

        self._run_on_both_transports("duplicate_notification", _sync_dup_body)

        # Async path via submit_transfer_job
        with ValidateHTTPServer() as srv:
            with HTTPValidateClient.connect_server(srv, case_id="duplicate_notification") as drv:
                self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
                r_sub = drv.call(
                    "submit_transfer_job",
                    {"barcode": "BC-P1", "destination": "RDR-01:TRAY", "timeout_ms": 10000},
                )
                self.assertTrue(r_sub.ok)
                drv.advance_time(5.0)
                notes = drv.drain_notifications()
                self.assertEqual(len(notes), 2)
                self.assertEqual(notes[0]["notification_kind"], "job_completed")
                self.assertEqual(notes[1]["notification_kind"], "job_completed")
                self.assertTrue(all("is_duplicate" not in note for note in notes))
                self.assertTrue(drv.fault_evidence()[0].satisfied)

    def test_fault_8_uncertain_state_and_confirm_reconciliation(self) -> None:
        def _uncertain_body(drv, transport: str):
            self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
            r_unc = drv.call("transfer_plate", {"barcode": "BC-P1", "destination": "RDR-01:TRAY"})
            self.assertFalse(r_unc.ok)
            self.assertEqual(r_unc.error.code, "UNCERTAIN_STATE")
            self.assertEqual(r_unc.error.http_status, 409)
            if transport == "http":
                self.assertEqual(drv.last_http_status, 409)

            # Candidate slots locked; moving plate-1 before confirm_plate_location must fail!
            r_blocked = drv.call("transfer_plate", {"barcode": "BC-P1", "destination": "SHK-01:NEST"})
            self.assertFalse(r_blocked.ok)

            # Confirm location unlocks the carrier.
            r_conf = drv.call("confirm_plate_location", {"barcode": "BC-P1", "position": "RDR-01:TRAY"})
            self.assertTrue(r_conf.ok)
            self.assertEqual(drv.public_snapshot()["carrier_slots"]["plate-1"], "reader.tray")
            self.assertTrue(drv.fault_evidence()[0].satisfied)
            return {"snapshot": drv.public_snapshot(), "events": drv.events()}

        self._run_on_both_transports("service_restart", _uncertain_body)


class TestUnknownInterfaceAndIdempotency(unittest.TestCase):
    def test_unknown_operation_returns_http_501_no_mutation(self) -> None:
        scenario = load_scenario_spec("unknown_interface")
        with ValidateHTTPServer() as srv:
            with HTTPValidateClient.connect_server(srv, scenario=scenario) as drv:
                snap_before = drv.public_snapshot()
                resp = drv.call("calibrate_laser_9000", {"equipment_id": "RDR-01"})
                self.assertFalse(resp.ok)
                self.assertEqual(resp.operation, "unknown_op")
                self.assertEqual(resp.error.code, "UNSUPPORTED_OPERATION")
                self.assertEqual(resp.error.customer_code, "ERR_OP_UNSUPPORTED")
                self.assertEqual(resp.error.http_status, 501)
                self.assertEqual(drv.last_http_status, 501)
                self.assertFalse(resp.lifecycle.action_effective)
                self.assertEqual(drv.public_snapshot()["carriers"], snap_before["carriers"])

                verdict = AcceptanceRuleEngine().evaluate_case(
                    scenario=scenario,
                    transport="http",
                    events=drv.events(),
                    fault_evidence=drv.fault_evidence(),
                    final_snapshot=drv.public_snapshot(),
                    wall_time_ms=5.0,
                )
                self.assertEqual(verdict.verdict, "PASS", verdict.violations)

    def test_explicit_idempotency_mode_replays_and_rejects_conflict(self) -> None:
        cfg = ServerConfig(idempotency_mode="client_request_id")
        with ValidateHTTPServer(cfg) as srv:
            with HTTPValidateClient.connect_server(srv, case_id="normal_execution") as drv:
                self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
                r1 = drv.call(
                    "transfer_plate",
                    {"barcode": "BC-P1", "destination": "RDR-01:TRAY"},
                    client_request_id="idem-key-1",
                )
                self.assertTrue(r1.ok)
                self.assertIsNone(r1.duplicate_of)

                # Same key + same payload replays cached receipt without re-executing.
                r2 = drv.call(
                    "transfer_plate",
                    {"barcode": "BC-P1", "destination": "RDR-01:TRAY"},
                    client_request_id="idem-key-1",
                )
                self.assertTrue(r2.ok)
                self.assertEqual(r2.duplicate_of, r1.operation_id)
                self.assertEqual(r2.operation_id, r1.operation_id)

                # Same key + conflicting payload rejected with HTTP 409 DUPLICATE_REQUEST.
                r3 = drv.call(
                    "transfer_plate",
                    {"barcode": "BC-P1", "destination": "SHK-01:NEST"},
                    client_request_id="idem-key-1",
                )
                self.assertFalse(r3.ok)
                self.assertEqual(r3.error.code, "DUPLICATE_REQUEST")
                self.assertEqual(drv.last_http_status, 409)


class TestDisconnectReconnectAndRealHTTPServerRestart(unittest.TestCase):
    def test_disconnect_queues_notifications_until_reconnect(self) -> None:
        with ValidateHTTPServer() as srv:
            with HTTPValidateClient.connect_server(srv, case_id="normal_execution") as drv:
                self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
                r_sub = drv.call(
                    "submit_transfer_job",
                    {"barcode": "BC-P1", "destination": "RDR-01:TRAY", "timeout_ms": 10000},
                )
                self.assertTrue(r_sub.ok)
                self.assertEqual(drv.last_http_status, 202)

                drv.disconnect()
                # Advance time while disconnected -> job finishes but notification is queued.
                r_adv = drv.advance_time(5.0)
                self.assertTrue(r_adv.ok)
                self.assertEqual(drv.drain_notifications(), [])

                # Reconnect flushes queued notifications.
                drv.reconnect()
                notes = drv.drain_notifications()
                self.assertEqual(len(notes), 1)
                self.assertEqual(notes[0]["job_id"], r_sub.job_id)
                self.assertEqual(notes[0]["notification_kind"], "job_completed")

                # Cancelling an already-effective job is refused with HTTP 409 and no rollback.
                r_cancel = drv.cancel_job(r_sub.job_id)
                self.assertFalse(r_cancel.ok)
                self.assertEqual(r_cancel.error.code, "COMMAND_REJECTED")
                self.assertEqual(drv.last_http_status, 409)
                self.assertEqual(drv.public_snapshot()["carrier_slots"]["plate-1"], "reader.tray")

    def test_real_http_server_stop_and_restart_cross_instance_sqlite_recovery(self) -> None:
        scenario = load_scenario_spec("service_restart")
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "shared_state"
            cfg = ServerConfig(state_dir=str(state_dir))
            srv1 = ValidateHTTPServer(cfg).start()
            old_port = srv1.port
            old_engine_id = id(srv1.engine)
            old_srv_id = id(srv1)

            client = HTTPValidateClient.connect_server(srv1, scenario=scenario, owns_server=True)
            try:
                self.assertTrue(client.call("tray_open", {"equipment_id": "RDR-01"}).ok)
                # Also complete an async job for plate-2 before restart to verify zero re-execution.
                r_job = client.call("submit_transfer_job", {"barcode": "BC-P2", "destination": "SHK-01:NEST"})
                self.assertTrue(r_job.ok)
                client.advance_time(5.0)
                self.assertEqual(client.query_job(r_job.job_id).result["status"], "completed")

                # Trigger uncertain_state on plate-1 (action_effective=True, carrier locked).
                r_unc = client.call("transfer_plate", {"barcode": "BC-P1", "destination": "RDR-01:TRAY"})
                self.assertFalse(r_unc.ok)
                self.assertEqual(r_unc.error.code, "UNCERTAIN_STATE")
                events_before = client.events()
                self.assertGreater(len(events_before), 0)

                # REAL service restart: tears down srv1 completely and launches brand-new srv2.
                recovery = client.trigger_service_restart()
                srv2 = client.server
                self.assertIsNotNone(srv2)
                self.assertNotEqual(id(srv2), old_srv_id)
                self.assertNotEqual(id(srv2.engine), old_engine_id)
                self.assertFalse(srv1.running)
                self.assertTrue(srv1.engine.closed)
                self.assertTrue(srv2.running)
                self.assertEqual(srv2.generation, 2)
                self.assertEqual(recovery["restart_count"], 1)

                # Verify old server port is actually closed.
                if srv2.port != old_port:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                        s.settimeout(0.5)
                        self.assertNotEqual(s.connect_ex(("127.0.0.1", old_port)), 0)

                # Verify SQLite recovery preserved state, jobs, uncertain lock, fault evidence, and events.
                meta = client.session_metadata()
                self.assertEqual(meta["restart_count"], 1)
                q_job_after = client.query_job(r_job.job_id)
                self.assertTrue(q_job_after.ok)
                self.assertEqual(q_job_after.result["status"], "completed")
                self.assertNotIn("recovered_from_restart", q_job_after.result)
                self.assertTrue(q_job_after.lifecycle.action_effective)

                # Advancing time post-restart must NOT re-execute the already-effective job!
                ops_before_adv = srv2.engine.store.list_operations(client.session_id, effective_only=True)
                client.advance_time(5.0)
                ops_after_adv = srv2.engine.store.list_operations(client.session_id, effective_only=True)
                self.assertEqual(len(ops_before_adv), len(ops_after_adv))

                # Fault evidence survived across server instances.
                evid = client.fault_evidence()
                self.assertEqual(len(evid), 1)
                self.assertEqual(evid[0].fault_id, "f_restart_uncertain")
                self.assertEqual(evid[0].triggered_count, 1)

                # Uncertain lock on plate-1 survived restart; moving before confirm is blocked.
                r_try_move = client.call("transfer_plate", {"barcode": "BC-P1", "destination": "BENCH:A1"})
                self.assertFalse(r_try_move.ok)

                # Confirming plate-1 location post-restart reconciles cleanly.
                r_conf = client.call("confirm_plate_location", {"barcode": "BC-P1", "position": "RDR-01:TRAY"})
                self.assertTrue(r_conf.ok)
                snap = client.public_snapshot()
                self.assertEqual(snap["carrier_slots"]["plate-1"], "reader.tray")
                self.assertEqual(snap["carrier_slots"]["plate-2"], "shaker.nest")

                # Events across restart have strictly monotonic event_seq and include session_restarted.
                events_after = client.events()
                self.assertGreater(len(events_after), len(events_before))
                seqs = [ev.event_seq for ev in events_after]
                self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
                self.assertTrue(any(ev.event_type == "session_restarted" for ev in events_after))
                self.assertGreaterEqual(len(client.list_jobs()), 1)
            finally:
                client.close()

    def test_python_driver_restart_session_and_rest_routes(self) -> None:
        scenario = load_scenario_spec("service_restart")
        with tempfile.TemporaryDirectory() as tmp:
            with PythonValidateDriver(scenario=scenario, state_dir=Path(tmp) / "py_restart") as py_drv:
                self.assertTrue(py_drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
                r_unc = py_drv.call("transfer_plate", {"barcode": "BC-P1", "destination": "RDR-01:TRAY"})
                self.assertEqual(r_unc.error.code, "UNCERTAIN_STATE")
                rec = py_drv.trigger_service_restart()
                self.assertEqual(rec["restart_count"], 1)
                self.assertTrue(py_drv.call("confirm_plate_location", {"barcode": "BC-P1", "position": "RDR-01:TRAY"}).ok)
                self.assertEqual(py_drv.public_snapshot()["carrier_slots"]["plate-1"], "reader.tray")
                self.assertEqual(py_drv.session_metadata()["restart_count"], 1)

        # Verify flat JSON body on POST /v1/sessions/{sid}/ops/{op} and peek notifications (?drain=false).
        with ValidateHTTPServer() as srv:
            with HTTPValidateClient.connect_server(srv, case_id="duplicate_notification") as drv:
                status, data = drv._request_json(
                    "POST",
                    f"/v1/sessions/{drv.session_id}/ops/tray_open",
                    {"equipment_id": "RDR-01"},
                )
                self.assertEqual(status, 200)
                self.assertTrue(data["ok"])
                status2, data2 = drv._request_json(
                    "POST",
                    f"/v1/sessions/{drv.session_id}/ops/transfer_plate",
                    {"barcode": "BC-P1", "destination": "RDR-01:TRAY"},
                )
                self.assertEqual(status2, 200)
                self.assertTrue(data2["ok"])
                # Peek notifications without draining, then drain.
                p_status, p_data = drv._request_json(
                    "GET",
                    f"/v1/sessions/{drv.session_id}/notifications?drain=false",
                )
                self.assertEqual(p_status, 200)
                self.assertEqual(len(p_data["notifications"]), 2)
                self.assertEqual(len(drv.drain_notifications()), 2)
                self.assertEqual(len(drv.drain_notifications()), 0)


class TestConcurrencyAuthProxyAndPortRelease(unittest.TestCase):
    def test_multi_session_concurrent_isolation(self) -> None:
        cfg = ServerConfig(idempotency_mode="client_request_id")
        with ValidateHTTPServer(cfg) as srv:
            def _worker(idx: int) -> tuple[str, dict]:
                with HTTPValidateClient.connect_server(srv, case_id="session_isolation") as drv:
                    self.assertTrue(drv.call("tray_open", {"equipment_id": "RDR-01"}).ok)
                    if idx % 2 == 0:
                        r = drv.call(
                            "transfer_plate",
                            {"barcode": "BC-P1", "destination": "RDR-01:TRAY"},
                            client_request_id="shared-cross-session-req",
                        )
                    else:
                        r = drv.call(
                            "transfer_plate",
                            {"barcode": "BC-P1", "destination": "SHK-01:NEST"},
                            client_request_id="shared-cross-session-req",
                        )
                    self.assertTrue(r.ok)
                    self.assertIsNone(r.duplicate_of)
                    return drv.session_id, drv.public_snapshot()

            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(_worker, range(4)))

            for idx, (_sid, snap) in enumerate(results):
                expected_slot = "reader.tray" if idx % 2 == 0 else "shaker.nest"
                self.assertEqual(snap["carrier_slots"]["plate-1"], expected_slot)

            # All sessions cleanly deleted on close.
            self.assertEqual(srv.engine.list_session_ids(), ())

    def test_auth_token_proxy_bypass_and_clean_port_release(self) -> None:
        old_http_proxy = os.environ.get("HTTP_PROXY")
        old_https_proxy = os.environ.get("HTTPS_PROXY")
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:1"
        try:
            srv = ValidateHTTPServer(ServerConfig(auth_token="labdojo-secret-999")).start()
            bound_port = srv.port
            try:
                # Wrong token fails with 401.
                with self.assertRaises(HTTPClientError) as ctx:
                    HTTPValidateClient(host=srv.host, port=bound_port, auth_token="wrong", case_id="normal_execution")
                self.assertEqual(ctx.exception.status, 401)

                # Correct token succeeds even with bogus HTTP_PROXY set.
                with HTTPValidateClient.connect_server(srv, case_id="normal_execution") as drv:
                    health = drv.health()
                    self.assertTrue(health["ok"])
                    self.assertEqual(health["port"], bound_port)
                    self.assertTrue(drv.read_state().ok)
            finally:
                srv.stop()

            # Port and engine cleanly released after stop().
            self.assertFalse(srv.running)
            self.assertTrue(srv.engine.closed)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(("127.0.0.1", bound_port))
        finally:
            if old_http_proxy is None:
                os.environ.pop("HTTP_PROXY", None)
            else:
                os.environ["HTTP_PROXY"] = old_http_proxy
            if old_https_proxy is None:
                os.environ.pop("HTTPS_PROXY", None)
            else:
                os.environ["HTTPS_PROXY"] = old_https_proxy


class _SpyBodyReader:
    """In-memory request stream that counts read calls without touching sockets."""

    def __init__(self, body: bytes | list[bytes] = b"") -> None:
        self._chunks: list[bytes] = [body] if isinstance(body, bytes) else list(body)
        self.read_calls = 0

    def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        if size == 0 or not self._chunks:
            return b""
        head = self._chunks[0]
        if size < 0 or len(head) <= size:
            self._chunks.pop(0)
            return head
        self._chunks[0] = head[size:]
        return head[:size]


class TestHTTPServiceRequestGuards(unittest.TestCase):
    @staticmethod
    def _build_handler(
        *,
        method: str = "POST",
        path: str = "/v1/sessions",
        headers: list[tuple[str, str]] | dict[str, object] | None = None,
        body: bytes | list[bytes] = b"",
        auth_token: str | None = None,
        engine: object | None = None,
    ) -> tuple[_ValidateHTTPRequestHandler, _SpyBodyReader, io.BytesIO]:
        if isinstance(headers, dict):
            hdr_obj: object = headers
        else:
            msg = HTTPMessage()
            for key, val in headers or ():
                msg.add_header(key, val)
            hdr_obj = msg

        srv = object.__new__(_ValidateThreadingHTTPServer)
        srv.owner = SimpleNamespace(
            config=ServerConfig(auth_token=auth_token),
            engine=engine,
            host="127.0.0.1",
            port=8765,
            generation=1,
        )
        handler = object.__new__(_ValidateHTTPRequestHandler)
        handler.server = srv
        handler.command = method
        handler.path = path
        handler.request_version = "HTTP/1.1"
        handler.requestline = f"{method} {path} HTTP/1.1"
        handler.headers = hdr_obj  # type: ignore[assignment]
        spy_rfile = _SpyBodyReader(body)
        wfile = io.BytesIO()
        handler.rfile = spy_rfile  # type: ignore[assignment]
        handler.wfile = wfile  # type: ignore[assignment]
        handler.close_connection = False
        return handler, spy_rfile, wfile

    @staticmethod
    def _parse_response(raw: bytes) -> tuple[int, dict[str, str], dict]:
        head, _, body = raw.partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        status = int(lines[0].split(" ", 2)[1])
        resp_headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                resp_headers[k.strip().lower()] = v.strip()
        return status, resp_headers, json.loads(body.decode("utf-8"))

    def test_auth_header_uses_constant_time_compare_and_keeps_valid_clients(self) -> None:
        secret = "labdojo-local-secret-42"
        with patch(
            "labdojo.validate.adapters.http_service.hmac.compare_digest",
            wraps=hmac.compare_digest,
        ) as spy_cmp:
            h_bearer, _, w_bearer = self._build_handler(
                headers=[("Authorization", f"Bearer {secret}")],
                auth_token=secret,
            )
            self.assertTrue(h_bearer._check_auth())
            self.assertEqual(w_bearer.getvalue(), b"")

            h_x_token, _, w_x_token = self._build_handler(
                headers=[("X-Auth-Token", secret)],
                auth_token=secret,
            )
            self.assertTrue(h_x_token._check_auth())
            self.assertEqual(w_x_token.getvalue(), b"")

            h_both_valid, _, w_both_valid = self._build_handler(
                headers=[("Authorization", f"Bearer {secret}"), ("X-Auth-Token", secret)],
                auth_token=secret,
            )
            self.assertTrue(h_both_valid._check_auth())
            self.assertEqual(w_both_valid.getvalue(), b"")
            self.assertGreaterEqual(spy_cmp.call_count, 4)

        for disabled_token in (None, ""):
            h_open, _, w_open = self._build_handler(headers=[], auth_token=disabled_token)
            self.assertTrue(h_open._check_auth())
            self.assertEqual(w_open.getvalue(), b"")

    def test_auth_header_rejects_empty_invalid_chars_and_conflicts_without_leakage(self) -> None:
        secret = "labdojo-secret-do-not-leak"
        cases: list[tuple[str, list[tuple[str, str]] | dict[str, object], str]] = [
            ("missing", [], ""),
            ("wrong_bearer", [("Authorization", "Bearer wrong-sentinel")], "wrong-sentinel"),
            ("wrong_x_token", [("X-Auth-Token", "wrong-x-sentinel")], "wrong-x-sentinel"),
            ("empty_auth", [("Authorization", "")], ""),
            ("blank_bearer", [("Authorization", "Bearer ")], ""),
            ("spaces_only", [("Authorization", "   ")], ""),
            ("empty_x_token", [("X-Auth-Token", "")], ""),
            ("none_value", {"Authorization": None}, ""),
            ("nul_char", [("Authorization", f"Bearer {secret}\x00")], secret),
            ("crlf_char", [("Authorization", "Bearer bad-crlf\r\nX-Injected: 1")], "bad-crlf"),
            ("lf_char", [("X-Auth-Token", "bad-lf\n")], "bad-lf"),
            ("ctrl_char", [("Authorization", "Bearer bad-ctrl\x1f")], "bad-ctrl"),
            ("del_char", [("X-Auth-Token", "bad-del\x7f")], "bad-del"),
            ("non_ascii_latin", [("Authorization", "Bearer café-sentinel")], "café-sentinel"),
            ("non_ascii_cjk", [("X-Auth-Token", "令牌-sentinel")], "令牌-sentinel"),
            ("lone_surrogate", {"Authorization": "Bearer surr-\ud800"}, "surr-"),
            (
                "dup_auth_same",
                [("Authorization", f"Bearer {secret}"), ("Authorization", f"Bearer {secret}")],
                secret,
            ),
            (
                "dup_auth_mixed",
                [("Authorization", "Bearer wrong"), ("Authorization", f"Bearer {secret}")],
                secret,
            ),
            (
                "dup_x_token",
                [("X-Auth-Token", secret), ("X-Auth-Token", secret)],
                secret,
            ),
            (
                "conflict_auth_wrong_x_right",
                [("Authorization", "Bearer wrong-conflict"), ("X-Auth-Token", secret)],
                "wrong-conflict",
            ),
            (
                "conflict_auth_right_x_wrong",
                [("Authorization", f"Bearer {secret}"), ("X-Auth-Token", "wrong-x-conflict")],
                "wrong-x-conflict",
            ),
        ]
        for label, hdrs, leak_sentinel in cases:
            with self.subTest(case=label):
                handler, spy_rfile, wfile = self._build_handler(
                    headers=hdrs,
                    body=b"{}",
                    auth_token=secret,
                )
                self.assertFalse(handler._check_auth())
                self.assertTrue(handler.close_connection)
                self.assertEqual(spy_rfile.read_calls, 0)
                status, resp_headers, data = self._parse_response(wfile.getvalue())
                self.assertEqual(status, 401)
                self.assertEqual(resp_headers.get("connection"), "close")
                self.assertFalse(data["ok"])
                self.assertEqual(data["error"]["code"], "UNAUTHORIZED")
                self.assertEqual(data["error"]["http_status"], 401)
                self.assertEqual(data["error"]["details"], {})
                raw_text = wfile.getvalue().decode("utf-8", errors="replace")
                self.assertNotIn(secret, raw_text)
                if leak_sentinel:
                    self.assertNotIn(leak_sentinel, raw_text)
                for forbidden in ("TypeError", "UnicodeEncodeError", "Traceback"):
                    self.assertNotIn(forbidden, raw_text)

    def test_unauthenticated_post_with_oversized_length_rejected_before_body_read(self) -> None:
        handler, spy_rfile, wfile = self._build_handler(
            method="POST",
            path="/v1/sessions",
            headers=[("Content-Length", str(MAX_REQUEST_BODY_BYTES + 100))],
            body=b"x" * 32,
            auth_token="expected-secret",
        )
        handler.do_POST()
        status, _, data = self._parse_response(wfile.getvalue())
        self.assertEqual(status, 401)
        self.assertEqual(data["error"]["code"], "UNAUTHORIZED")
        self.assertEqual(spy_rfile.read_calls, 0)

    def test_content_length_valid_empty_and_exact_limit(self) -> None:
        for label, hdrs in (
            ("absent", []),
            ("zero", [("Content-Length", "0")]),
            ("zero_padded", [("Content-Length", "000")]),
            ("zero_ows", [("Content-Length", " 0\t")]),
        ):
            with self.subTest(case=label):
                handler, spy_rfile, wfile = self._build_handler(headers=hdrs, body=b"ignored")
                parsed = handler._read_json_body()
                self.assertEqual(parsed, {})
                self.assertEqual(spy_rfile.read_calls, 0)
                self.assertEqual(wfile.getvalue(), b"")

        h_empty_obj, spy_empty_obj, _ = self._build_handler(
            headers=[("Content-Length", "2")],
            body=b"{}",
        )
        self.assertEqual(h_empty_obj._read_json_body(), {})
        self.assertEqual(spy_empty_obj.read_calls, 1)

        prefix = b'{"k":"'
        suffix = b'"}'
        exact_payload = prefix + (b"a" * (MAX_REQUEST_BODY_BYTES - len(prefix) - len(suffix))) + suffix
        self.assertEqual(len(exact_payload), MAX_REQUEST_BODY_BYTES)
        h_exact, spy_exact, w_exact = self._build_handler(
            headers=[("Content-Length", str(MAX_REQUEST_BODY_BYTES))],
            body=exact_payload,
        )
        parsed_exact = h_exact._read_json_body()
        self.assertIsNotNone(parsed_exact)
        self.assertEqual(len(parsed_exact["k"]), MAX_REQUEST_BODY_BYTES - len(prefix) - len(suffix))
        self.assertEqual(spy_exact.read_calls, 1)
        self.assertEqual(w_exact.getvalue(), b"")

    def test_content_length_rejects_oversized_duplicate_malformed_and_te_before_read(self) -> None:
        oversized_cases = (
            ("limit_plus_one", str(MAX_REQUEST_BODY_BYTES + 1)),
            ("huge_digits", "9" * 5000),
        )
        for label, raw_len in oversized_cases:
            with self.subTest(case=label):
                handler, spy_rfile, wfile = self._build_handler(
                    headers=[("Content-Length", raw_len)],
                    body=b"{}",
                )
                self.assertIsNone(handler._read_json_body())
                self.assertEqual(spy_rfile.read_calls, 0)
                self.assertTrue(handler.close_connection)
                status, _, data = self._parse_response(wfile.getvalue())
                self.assertEqual(status, 413)
                self.assertEqual(data["error"]["code"], "PAYLOAD_TOO_LARGE")
                self.assertEqual(data["error"]["details"], {"max_bytes": MAX_REQUEST_BODY_BYTES})

        bad_cases: list[tuple[str, list[tuple[str, str]] | dict[str, object]]] = [
            ("dup_same", [("Content-Length", "2"), ("Content-Length", "2")]),
            ("dup_conflict", [("Content-Length", "2"), ("Content-Length", "10")]),
            ("comma_list", [("Content-Length", "2, 2")]),
            ("blank", [("Content-Length", "")]),
            ("spaces", [("Content-Length", "   ")]),
            ("negative", [("Content-Length", "-1")]),
            ("plus_sign", [("Content-Length", "+2")]),
            ("underscore", [("Content-Length", "1_0")]),
            ("non_numeric", [("Content-Length", "abc")]),
            ("float_str", [("Content-Length", "12.5")]),
            ("unicode_arabic_digits", [("Content-Length", "١٢")]),
            ("unicode_fullwidth_digits", [("Content-Length", "１２")]),
            ("crlf_suffix", [("Content-Length", "2\r\n")]),
            ("nul_suffix", [("Content-Length", "2\x00")]),
            ("non_str_none", {"Content-Length": None}),
            ("transfer_encoding_only", [("Transfer-Encoding", "chunked")]),
            (
                "transfer_encoding_with_cl",
                [("Transfer-Encoding", "chunked"), ("Content-Length", "2")],
            ),
        ]
        for label, hdrs in bad_cases:
            with self.subTest(case=label):
                handler, spy_rfile, wfile = self._build_handler(headers=hdrs, body=b"{}")
                self.assertIsNone(handler._read_json_body())
                self.assertEqual(spy_rfile.read_calls, 0)
                self.assertTrue(handler.close_connection)
                status, _, data = self._parse_response(wfile.getvalue())
                self.assertEqual(status, 400)
                self.assertEqual(data["error"]["code"], "INVALID_ARGUMENT")

    def test_truncated_body_rejected_and_multi_chunk_exact_body_accepted(self) -> None:
        engine_calls: list[str] = []
        stub_engine = SimpleNamespace(
            create_session=lambda **kwargs: engine_calls.append("create_session") or {"session_id": "s1"},
        )
        for label, truncated_body in (
            ("empty_eof", b""),
            ("valid_json_short_eof", b"{}"),
            ("partial_json_eof", b'{"case_id":'),
        ):
            with self.subTest(case=label):
                handler, _, wfile = self._build_handler(
                    method="POST",
                    path="/v1/sessions",
                    headers=[("Content-Length", "16")],
                    body=truncated_body,
                    engine=stub_engine,
                )
                handler.do_POST()
                status, _, data = self._parse_response(wfile.getvalue())
                self.assertEqual(status, 400)
                self.assertEqual(data["error"]["code"], "INVALID_ARGUMENT")
                self.assertIn("Truncated", data["error"]["message"])
        self.assertEqual(engine_calls, [])

        # Multi-chunk stream delivering exact Content-Length bytes succeeds.
        h_chunked, spy_chunked, w_chunked = self._build_handler(
            headers=[("Content-Length", "10")],
            body=[b'{"a":', b" 123}"],
        )
        self.assertEqual(h_chunked._read_json_body(), {"a": 123})
        self.assertEqual(spy_chunked.read_calls, 2)
        self.assertEqual(w_chunked.getvalue(), b"")

        # Malformed JSON and non-object JSON preserve explicit 400 INVALID_ARGUMENT.
        for label, bad_body in (("bad_json", b"not-json"), ("json_array", b"[1,2]")):
            with self.subTest(case=label):
                handler, _, wfile = self._build_handler(
                    headers=[("Content-Length", str(len(bad_body)))],
                    body=bad_body,
                )
                self.assertIsNone(handler._read_json_body())
                status, _, data = self._parse_response(wfile.getvalue())
                self.assertEqual(status, 400)
                self.assertEqual(data["error"]["code"], "INVALID_ARGUMENT")

    def test_in_memory_routes_keep_protocol_empty_post_and_loopback_defaults(self) -> None:
        disconnects: list[tuple[str, str]] = []
        stub_engine = SimpleNamespace(
            adapter=SimpleNamespace(
                adapter_name="synthetic_enterprise",
                config=SimpleNamespace(idempotency=SimpleNamespace(mode="none")),
            ),
            list_session_ids=lambda: ("sess-1",),
            disconnect=lambda sid, transport="http": disconnects.append((sid, transport)) or {"disconnected": True},
        )
        secret = "tok-in-mem"

        h_get, _, w_get = self._build_handler(
            method="GET",
            path="/health",
            headers=[("Authorization", f"Bearer {secret}")],
            auth_token=secret,
            engine=stub_engine,
        )
        h_get.do_GET()
        status, _, health = self._parse_response(w_get.getvalue())
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])
        self.assertEqual(health["host"], "127.0.0.1")
        self.assertEqual(health["active_sessions"], ["sess-1"])

        for label, hdrs, body in (
            ("absent_cl", [("X-Auth-Token", secret)], b""),
            ("zero_cl", [("X-Auth-Token", secret), ("Content-Length", "0")], b""),
            ("empty_json_obj", [("Authorization", f"Bearer {secret}"), ("Content-Length", "2")], b"{}"),
        ):
            with self.subTest(case=label):
                h_post, _, w_post = self._build_handler(
                    method="POST",
                    path="/v1/sessions/sess-1/disconnect",
                    headers=hdrs,
                    body=body,
                    auth_token=secret,
                    engine=stub_engine,
                )
                h_post.do_POST()
                status, _, data = self._parse_response(w_post.getvalue())
                self.assertEqual(status, 200)
                self.assertTrue(data["ok"])
                self.assertTrue(data["disconnected"])
        self.assertEqual(disconnects, [("sess-1", "http")] * 3)


if __name__ == "__main__":
    unittest.main()
