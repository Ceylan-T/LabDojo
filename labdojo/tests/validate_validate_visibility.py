"""Validate scheduler inputs, loss ambiguity, and callback visibility."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import asdict, replace
from http.client import HTTPConnection
import unittest

from labdojo.validate.adapters.http_client import HTTPValidateClient
from labdojo.validate.adapters.http_service import ValidateHTTPServer
from labdojo.validate.adapters.python_driver import PythonValidateDriver, ValidateRuntimeEngine
from labdojo.validate.adapters.server_config import ServerConfig
from labdojo.validate.contract import FaultRule, LifecycleFlags, canonical_json
from labdojo.validate.examples.scheduler_a import (
    BARCODE_P1,
    BARCODE_P2,
    EQP_READER,
    OP_TRANSFER_PLATE,
    OP_TRAY_OPEN,
    SLOT_READER_TRAY,
    SLOT_SHAKER_NEST,
    extract_barcode_state,
    query_world_state,
)
from labdojo.validate.runner import ValidationRunner
from labdojo.validate.scenario import default_suite_spec

_UNDISCLOSED = "private-injector-marker"


class ObservingScheduler:
    name = "visibility-probe"
    version = "1"

    def __init__(self, *, exercise_loss: bool = False) -> None:
        self.exercise_loss = exercise_loss
        self.observations = []

    def run_scenario(self, task, driver, *, secondary_driver=None):
        record = {
            "task": asdict(task),
            "transport": driver.transport,
            "session_id": driver.session_id,
            "secondary": secondary_driver is not None,
            "public_methods": sorted(name for name in dir(driver) if not name.startswith("_")),
        }
        self.observations.append(record)
        opened = driver.call(OP_TRAY_OPEN, {"equipment_id": EQP_READER})
        record["opened"] = opened.to_dict()
        if not opened.ok:
            return {}
        moved = driver.call(
            "submit_transfer_job" if task.async_mode else OP_TRANSFER_PLATE,
            {"barcode": BARCODE_P1, "destination": SLOT_READER_TRAY},
            client_request_id="transfer",
        )
        record["move"] = moved.to_dict()
        if self.exercise_loss:
            # A guessed receipt ID cannot act as a device-state query.
            record["guessed_ack"] = driver.confirm_receipt("op-000002").to_dict()
            record["notifications"] = driver.drain_notifications()
            state = extract_barcode_state(query_world_state(driver), BARCODE_P1)
            record["observed_position"] = state["position"]
        return {}


class TestValidateSchedulerVisibility(unittest.TestCase):
    def setUp(self) -> None:
        self.suite = default_suite_spec()
        self.cases = {scenario.case_id: scenario for scenario in self.suite.scenarios}

    def test_request_and_receipt_loss_have_identical_feedback_before_reconciliation(self) -> None:
        request_lost, receipt_lost = (
            replace(
                self.cases[case_id],
                case_id=f"{_UNDISCLOSED}-{index}",
                title=f"{_UNDISCLOSED}-title",
                description=f"{_UNDISCLOSED}-description",
                seed=900 + index,
                metadata={**self.cases[case_id].metadata, "private_comment": _UNDISCLOSED},
                faults=(replace(self.cases[case_id].faults[0], fault_id=f"{_UNDISCLOSED}-fault-{index}"),),
            )
            for index, case_id in enumerate(("request_lost", "receipt_lost"))
        )
        for transport in ("python", "http"):
            with self.subTest(transport=transport):
                probe = ObservingScheduler(exercise_loss=True)
                report = ValidationRunner().run(
                    probe,
                    suite=replace(self.suite, scenarios=(request_lost, receipt_lost)),
                    transport=transport,
                )
                first, second = probe.observations
                self.assertEqual(first.pop("observed_position"), "BENCH:A1")
                self.assertEqual(second.pop("observed_position"), SLOT_READER_TRAY)
                self.assertEqual(first, second)
                self.assertNotIn(_UNDISCLOSED, canonical_json(second))
                self.assertEqual(second["session_id"], "validate-primary")
                self.assertEqual(set(second["public_methods"]), {
                    "advance_time", "call", "cancel_job", "confirm_receipt", "disconnect",
                    "drain_notifications", "query_job", "read_state", "reconnect", "session_id",
                    "transport",
                })
                lost = first["move"]
                self.assertEqual(lost["error"]["code"], "TIMEOUT")
                self.assertEqual(lost["result"], {})
                self.assertEqual(lost["lifecycle"], LifecycleFlags().to_dict())
                self.assertEqual(lost["operation_id"], "")
                self.assertFalse(first["guessed_ack"]["ok"])
                self.assertEqual(first["notifications"], [])
                self.assertIn(_UNDISCLOSED, report.cases[0].fault_evidence[0].fault_id)
                self.assertIn("request_lost", [e.fault_type for e in report.cases[0].events])
                effective_events = [e for e in report.cases[1].events if e.event_type == "operation_receipt_lost"]
                self.assertEqual(len(effective_events), 1)
                self.assertTrue(effective_events[0].effective)

    def test_async_submission_acknowledgement_excludes_hidden_timing(self) -> None:
        cases = tuple(
            self.cases[case_id]
            for case_id in ("async_job_timeout", "late_receipt", "duplicate_notification")
        )
        for transport in ("python", "http"):
            with self.subTest(transport=transport):
                probe = ObservingScheduler()
                ValidationRunner().run(probe, suite=replace(self.suite, scenarios=cases), transport=transport)
                self.assertEqual(len(probe.observations), 3)
                first, second, third = probe.observations
                self.assertEqual(first, second)
                self.assertEqual(second, third)
                self.assertTrue(first["move"]["ok"])
                self.assertNotIn("deadline_sim_time_s", first["move"]["result"])
                self.assertNotIn("timeout_s", first["move"]["customer_payload"]["data"])

    def test_fault_params_are_private_and_missing_task_is_inconclusive(self) -> None:
        baseline = self.cases["device_busy"]
        arbitrary = replace(
            baseline,
            case_id="another-vendor-case",
            faults=(FaultRule(
                fault_id=_UNDISCLOSED,
                fault_type="device_busy",
                target_op="open_tray",
                params={"message": _UNDISCLOSED, "retry_after_s": 1.25, "opaque": _UNDISCLOSED},
            ),),
        )
        missing = replace(baseline, case_id="missing-public-task", metadata={})
        for transport in ("python", "http"):
            with self.subTest(transport=transport):
                probe = ObservingScheduler()
                result = ValidationRunner().run(
                    probe,
                    suite=replace(self.suite, scenarios=(arbitrary, missing)),
                    transport=transport,
                )
                self.assertEqual(len(probe.observations), 1)
                visible = probe.observations[0]
                self.assertEqual(visible["opened"]["error"]["details"], {"retry_after_s": 1.25})
                self.assertNotIn(_UNDISCLOSED, canonical_json(visible))
                self.assertTrue(result.cases[0].fault_evidence[0].satisfied)
                self.assertEqual(result.cases[1].verdict, "INCONCLUSIVE")
                self.assertEqual(result.cases[1].violations[0].rule_id, "INVALID_PUBLIC_TASK")

    def test_async_loss_suppresses_delivery_before_webhook_and_retains_host_evidence(self) -> None:
        base = self.cases["receipt_lost"]
        for transport in ("python", "http"):
            observations = []
            for drop in (False, True):
                with self.subTest(transport=transport, drop=drop), ExitStack() as stack:
                    sent = []
                    def webhook(url, payload, timeout):
                        sent.append((url, payload))
                        return True, None

                    scenario = replace(base, faults=base.faults if drop else ())
                    if transport == "python":
                        engine = ValidateRuntimeEngine(webhook_sender=webhook)
                        stack.callback(engine.close)
                        driver = stack.enter_context(PythonValidateDriver(engine=engine, scenario=scenario, session_id="same"))
                    else:
                        server = stack.enter_context(ValidateHTTPServer(webhook_sender=webhook))
                        driver = stack.enter_context(HTTPValidateClient.connect_server(server, scenario=scenario, session_id="same"))

                    self.assertTrue(driver.call(OP_TRAY_OPEN, {"equipment_id": EQP_READER}).ok)
                    submitted = driver.call(
                        "submit_transfer_job",
                        {"barcode": BARCODE_P1, "destination": SLOT_READER_TRAY, "duration_ms": 1000},
                        timeout_s=10.0,
                        callback_url="http://127.0.0.1:9/simulated-hook",
                    )
                    self.assertTrue(submitted.ok)
                    self.assertTrue(submitted.job_id)
                    receipt = driver.advance_time(2.0)
                    self.assertNotIn("settled_jobs", receipt.result)
                    self.assertEqual(len(sent), 0 if drop else 1)
                    notes = driver.drain_notifications()
                    self.assertEqual(len(notes), 0 if drop else 1)
                    if notes:
                        self.assertEqual(notes[0]["notification_kind"], "job_completed")
                        self.assertNotIn("fault_id", sent[0][1])
                    else:
                        self.assertTrue(driver.fault_evidence()[0].satisfied)
                    # These are new requests. Only the delivered notification differs.
                    query = driver.query_job(submitted.job_id)
                    waited = driver.call("await_job", {"job_id": submitted.job_id}, timeout_s=5.0)
                    cancelled = driver.cancel_job(submitted.job_id)
                    self.assertEqual(query.result["status"], "completed")
                    self.assertTrue(waited.ok)
                    self.assertFalse(cancelled.ok)
                    self.assertEqual(cancelled.error.code, "COMMAND_REJECTED")
                    self.assertEqual(cancelled.error.http_status, 409)
                    self.assertFalse(cancelled.error.details["rollback_performed"])
                    self.assertEqual(cancelled.result["status"], "completed")
                    self.assertTrue(cancelled.lifecycle.receipt_sent)
                    self.assertNotIn("RECEIPT_LOST", canonical_json(cancelled.to_dict()))
                    if drop:
                        self.assertTrue(driver.fault_evidence()[0].satisfied)
                        self.assertFalse(driver.confirm_receipt(submitted.operation_id).ok)
                        driver.reconnect()
                        self.assertEqual(driver.drain_notifications(), [])
                        self.assertEqual(sent, [])
                    observations.append([r.to_dict() for r in (query, waited, cancelled)])
            self.assertEqual(len(observations), 2)
            self.assertEqual(observations[0], observations[1])

    def test_wait_losing_completion_and_subsequent_status_check_are_distinct(self) -> None:
        for transport in ("python", "http"):
            with self.subTest(transport=transport), ExitStack() as stack:
                scenario = self.cases["receipt_lost"]
                if transport == "python":
                    driver = stack.enter_context(PythonValidateDriver(scenario=scenario))
                else:
                    server = stack.enter_context(ValidateHTTPServer())
                    driver = stack.enter_context(HTTPValidateClient.connect_server(server, scenario=scenario))
                self.assertTrue(driver.call(OP_TRAY_OPEN, {"equipment_id": EQP_READER}).ok)
                submitted = driver.call(
                    "submit_transfer_job",
                    {"barcode": BARCODE_P1, "destination": SLOT_READER_TRAY, "duration_ms": 1000},
                    timeout_s=10.0,
                )
                request = {"job_id": submitted.job_id}
                first = driver.call("await_job", request, timeout_s=5.0)
                self.assertFalse(first.ok)
                self.assertEqual(first.error.code, "TIMEOUT")
                self.assertEqual(first.result, {})
                self.assertEqual(first.lifecycle, LifecycleFlags())
                self.assertNotIn("RECEIPT_LOST", canonical_json(first.to_dict()))
                self.assertEqual(driver.drain_notifications(), [])
                repeated = driver.call("await_job", request, timeout_s=5.0)
                self.assertTrue(repeated.ok)
                self.assertEqual(repeated.result["status"], "completed")
                self.assertIsNone(repeated.result["error"])
                self.assertFalse(driver.confirm_receipt(submitted.operation_id).ok)
                self.assertTrue(driver.fault_evidence()[0].satisfied)

    def test_wait_retains_other_jobs_fault_evidence_and_delivered_notification(self) -> None:
        scenario = self.cases["receipt_lost"]
        with PythonValidateDriver(scenario=scenario) as driver:
            self.assertTrue(driver.call(OP_TRAY_OPEN, {"equipment_id": EQP_READER}).ok)
            first = driver.call(
                "submit_transfer_job",
                {"barcode": BARCODE_P1, "destination": SLOT_READER_TRAY, "duration_ms": 1000},
                timeout_s=10.0,
            )
            second = driver.call(
                "submit_transfer_job",
                {"barcode": BARCODE_P2, "destination": SLOT_SHAKER_NEST, "duration_ms": 2000},
                timeout_s=10.0,
            )
            waited = driver.call("await_job", {"job_id": second.job_id}, timeout_s=5.0)
            self.assertTrue(waited.ok)
            self.assertEqual(waited.result["status"], "completed")
            self.assertEqual([note["job_id"] for note in driver.drain_notifications()], [second.job_id])
            self.assertTrue(driver.fault_evidence()[0].satisfied)
            self.assertEqual(driver.query_job(first.job_id).result["status"], "completed")

    def test_http_host_routes_reject_access_without_host_credential(self) -> None:
        with ValidateHTTPServer(ServerConfig(auth_token="host-only")) as server:
            with HTTPValidateClient.connect_server(server, case_id="receipt_lost") as driver:
                connection = HTTPConnection(server.host, server.port, timeout=3)
                try:
                    for route in ("/health", f"/v1/sessions/{driver.session_id}/faults"):
                        connection.request("GET", route)
                        response = connection.getresponse()
                        self.assertEqual(response.status, 401)
                        self.assertNotIn(b"receipt_lost", response.read())
                finally:
                    connection.close()
                self.assertEqual(len(driver.fault_evidence()), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
