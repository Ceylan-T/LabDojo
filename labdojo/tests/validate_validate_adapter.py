"""Unit tests for LabDojo Validate Customer Adapter Framework and unified mapping.

Covers:
1. Built-in TOML and JSON config loading plus schema validation.
2. Bidirectional CustomerMapper (devices, slots, carriers, operations, params,
   units, error codes, HTTP status codes, and nested result payloads).
3. Unit conversions (ms <-> s, pct <-> 0..1, and general affine offset units).
4. Explicit UNSUPPORTED_OPERATION (HTTP 501) handling for unknown/uncovered ops.
5. Hard idempotency policy semantics (mode='none' strictly disables both native
   CLI --request-id dedup and adapter-side dedup).
6. Protocol conformance, AdapterRegistry extensibility, and zero-code-change
   onboarding of a second enterprise customer configuration.

Run:
    python -B -m labdojo.tests.validate_validate_adapter
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

from labdojo.validate.adapters import base as adapter_base
from labdojo.validate.adapters import mapping as adapter_mapping
from labdojo.validate.adapters import synthetic_enterprise as adapter_se
from labdojo.validate.adapters.base import (
    AdapterRegistry,
    BaseCustomerAdapter,
    build_adapter_from_config,
    get_adapter,
    list_adapters,
    register_adapter,
)
from labdojo.validate.adapters.mapping import (
    AdapterConfigError,
    AdapterMappingError,
    CustomerMapper,
    UnsupportedOperationError,
    list_builtin_adapter_configs,
    load_adapter_config,
    load_builtin_adapter_config,
    validate_adapter_config,
)
from labdojo.validate.adapters.synthetic_enterprise import (
    SYNTHETIC_ENTERPRISE_ADAPTER_NAME,
    SyntheticEnterpriseAdapter,
    build_synthetic_enterprise_adapter,
)
from labdojo.validate.contract import (
    ALL_ERROR_CODES,
    CustomerAdapterConfig,
    IdempotencyPolicy,
    LifecycleFlags,
    OperationError,
    OperationMapping,
    OperationResponse,
    ParamMapping,
    UnitConversion,
    canonical_json,
)
from labdojo.validate.protocols import CustomerAdapterProtocol


class TestBuiltinSyntheticEnterpriseConfig(unittest.TestCase):
    def test_imports_resolve_inside_current_tree(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        for mod in (adapter_base, adapter_mapping, adapter_se):
            mod_path = Path(mod.__file__).resolve()
            self.assertTrue(
                mod_path.is_relative_to(repo_root),
                f"Module {mod.__name__} imported from outside current tree: {mod_path}",
            )

    def test_builtin_toml_loads_and_matches_required_mappings(self) -> None:
        self.assertIn("synthetic_enterprise", list_builtin_adapter_configs())
        cfg = load_builtin_adapter_config("synthetic_enterprise")
        self.assertEqual(cfg.customer_id, "synthetic_enterprise")
        self.assertEqual(cfg.adapter_name, "synthetic_enterprise")

        self.assertEqual(
            cfg.device_map,
            {
                "SHK-01": "shaker",
                "RDR-01": "reader",
                "INC-01": "kbf",
                "BENCH": "bench",
                "WORLD": "world",
            },
        )
        self.assertEqual(
            cfg.slot_map,
            {
                "BENCH:A1": "bench.plate_1",
                "BENCH:A2": "bench.plate_2",
                "BENCH:V1": "bench.vial_1",
                "SHK-01:NEST": "shaker.nest",
                "RDR-01:TRAY": "reader.tray",
                "INC-01:S1": "kbf.1",
            },
        )
        self.assertEqual(
            cfg.carrier_map,
            {
                "BC-P1": "plate-1",
                "BC-P2": "plate-2",
                "BC-V1": "vial-1",
            },
        )

        # Default idempotency policy MUST be non-deduplicating.
        self.assertEqual(cfg.idempotency.mode, "none")
        self.assertFalse(cfg.idempotency.use_native_cli_request_id)
        self.assertFalse(cfg.idempotency.replay_cached_receipt)

        # Every canonical error code MUST be mapped to customer code + HTTP status.
        for code in ALL_ERROR_CODES:
            self.assertIn(code, cfg.status_code_map)
            self.assertIn(code, cfg.http_status_map)
            self.assertIsInstance(cfg.http_status_map[code], int)
        self.assertEqual(cfg.http_status_map["UNSUPPORTED_OPERATION"], 501)

        # All required customer operations MUST exist with exact unified targets.
        ops = {op.customer_op: op for op in cfg.operations}
        expected_ops = {
            "transfer_plate": ("move_carrier", False),
            "confirm_plate_location": ("confirm_carrier_slot", False),
            "tray_open": ("open_tray", False),
            "tray_close": ("close_tray", False),
            "door_open": ("open_door", False),
            "door_close": ("close_door", False),
            "door_set": ("set_door_fractions", False),
            "get_state": ("read_state", False),
            "list_equipment": ("list_devices", False),
            "list_labware": ("list_carriers", False),
            "list_positions": ("list_slots", False),
            "describe_equipment": ("describe_device", False),
            "submit_transfer_job": ("submit_job", True),
            "get_job": ("query_job", False),
            "abort_job": ("cancel_job", False),
            "ack_receipt": ("confirm_receipt", False),
            "tick_sim": ("advance_time", False),
        }
        for customer_op, (unified_op, default_async) in expected_ops.items():
            self.assertIn(customer_op, ops, f"Missing required operation {customer_op}")
            self.assertEqual(ops[customer_op].unified_op, unified_op)
            self.assertEqual(ops[customer_op].default_async, default_async)
            self.assertTrue(ops[customer_op].supported)

    def test_load_adapter_config_json_roundtrip(self) -> None:
        cfg = load_builtin_adapter_config("synthetic_enterprise")
        with tempfile.TemporaryDirectory() as tmpdir:
            json_path = Path(tmpdir) / "customer.json"
            json_path.write_text(json.dumps(cfg.to_dict(), indent=2), encoding="utf-8")
            loaded = load_adapter_config(json_path)
            self.assertEqual(loaded.digest(), cfg.digest())

    def test_config_validation_rejects_malformed_configs(self) -> None:
        base_cfg = load_builtin_adapter_config("synthetic_enterprise")

        # Non-bijective device map
        bad_dev = replace(base_cfg, device_map={**base_cfg.device_map, "SHK-DUP": "shaker"})
        with self.assertRaises(AdapterConfigError):
            validate_adapter_config(bad_dev)

        # Missing error code mapping
        trimmed_status = dict(base_cfg.status_code_map)
        trimmed_status.pop("DEVICE_BUSY")
        with self.assertRaises(AdapterConfigError):
            validate_adapter_config(replace(base_cfg, status_code_map=trimmed_status))

        # Wrong HTTP status for UNSUPPORTED_OPERATION
        bad_http = dict(base_cfg.http_status_map)
        bad_http["UNSUPPORTED_OPERATION"] = 400
        with self.assertRaises(AdapterConfigError):
            validate_adapter_config(replace(base_cfg, http_status_map=bad_http))

        # Invalid unified_op
        bad_ops = (*base_cfg.operations, OperationMapping(customer_op="bad_op", unified_op="not_a_unified_op"))
        with self.assertRaises(AdapterConfigError):
            validate_adapter_config(replace(base_cfg, operations=bad_ops))

        # Zero unit scale
        bad_unit_op = OperationMapping(
            customer_op="zero_unit_op",
            unified_op="advance_time",
            params=(
                ParamMapping(
                    customer_name="x",
                    canonical_name="duration_s",
                    value_kind="number",
                    unit=UnitConversion(customer_unit="ms", canonical_unit="s", scale=0.0),
                ),
            ),
        )
        with self.assertRaises(AdapterConfigError):
            validate_adapter_config(replace(base_cfg, operations=(*base_cfg.operations, bad_unit_op)))

        # Path traversal rejected in builtin loader
        with self.assertRaises(AdapterConfigError):
            load_builtin_adapter_config("../synthetic_enterprise")

        with self.assertRaises(FileNotFoundError):
            load_builtin_adapter_config("nonexistent_customer_xyz")


class TestBidirectionalMappingAndUnits(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = build_synthetic_enterprise_adapter()
        self.mapper = self.adapter.mapper

    def test_bidirectional_entity_roundtrips(self) -> None:
        for cust, canon in self.adapter.config.device_map.items():
            self.assertEqual(self.adapter.to_canonical_device(cust), canon)
            self.assertEqual(self.adapter.to_customer_device(canon), cust)
        for cust, canon in self.adapter.config.slot_map.items():
            self.assertEqual(self.adapter.to_canonical_slot(cust), canon)
            self.assertEqual(self.adapter.to_customer_slot(canon), cust)
        for cust, canon in self.adapter.config.carrier_map.items():
            self.assertEqual(self.adapter.to_canonical_carrier(cust), canon)
            self.assertEqual(self.adapter.to_customer_carrier(canon), cust)

        # Non-strict unknown ID passes through; strict raises AdapterMappingError.
        self.assertEqual(self.adapter.to_canonical_slot("UNKNOWN:Z9"), "UNKNOWN:Z9")
        with self.assertRaises(AdapterMappingError):
            self.mapper.to_canonical_slot("UNKNOWN:Z9", strict=True)
        with self.assertRaises(AdapterMappingError):
            self.mapper.to_customer_carrier("plate-999", strict=True)

    def test_unit_conversions_and_param_roundtrips(self) -> None:
        # ms <-> s on transfer_plate
        req = self.adapter.translate_request(
            "transfer_plate",
            {"barcode": "BC-P1", "destination": "SHK-01:NEST", "duration_ms": 2500},
            client_request_id="req-001",
            session_id="sess-1",
            transport="http",
        )
        self.assertEqual(req.operation, "move_carrier")
        self.assertEqual(req.target_device, "world")
        self.assertEqual(req.params, {"carrier": "plate-1", "to": "shaker.nest", "duration_s": 2.5})
        self.assertEqual(req.client_request_id, "req-001")
        self.assertFalse(req.async_mode)
        self.assertEqual(req.transport, "http")

        rev_transfer = self.mapper.to_customer_params("transfer_plate", req.params)
        self.assertEqual(rev_transfer["barcode"], "BC-P1")
        self.assertEqual(rev_transfer["destination"], "SHK-01:NEST")
        self.assertAlmostEqual(rev_transfer["duration_ms"], 2500.0)

        # pct <-> 0..1 on door_set
        door_req = self.adapter.translate_request(
            "door_set",
            {"equipment_id": "INC-01", "outer_pct": 75, "glass_pct": 100},
        )
        self.assertEqual(door_req.operation, "set_door_fractions")
        self.assertEqual(door_req.target_device, "kbf")
        self.assertAlmostEqual(door_req.params["outer"], 0.75)
        self.assertAlmostEqual(door_req.params["glass"], 1.0)
        self.assertNotIn("device", door_req.params)

        rev_door = self.mapper.to_customer_params("door_set", {"device": "kbf", "outer": 0.75, "glass": 1.0})
        self.assertEqual(rev_door["equipment_id"], "INC-01")
        self.assertAlmostEqual(rev_door["outer_pct"], 75.0)
        self.assertAlmostEqual(rev_door["glass_pct"], 100.0)

        # tick_sim ms -> s
        tick_req = self.adapter.translate_request("tick_sim", {"duration_ms": 1250})
        self.assertEqual(tick_req.operation, "advance_time")
        self.assertAlmostEqual(tick_req.params["duration_s"], 1.25)

        # submit_transfer_job defaults to async_mode=True and converts ms -> s
        job_req = self.adapter.translate_request(
            "submit_transfer_job",
            {
                "barcode": "BC-P2",
                "destination": "RDR-01:TRAY",
                "duration_ms": 4000,
                "timeout_ms": 1500,
                "callback_url": "http://127.0.0.1:9999/cb",
            },
        )
        self.assertEqual(job_req.operation, "submit_job")
        self.assertTrue(job_req.async_mode)
        self.assertEqual(job_req.params["carrier"], "plate-2")
        self.assertEqual(job_req.params["to"], "reader.tray")
        self.assertAlmostEqual(job_req.params["duration_s"], 4.0)
        self.assertAlmostEqual(job_req.timeout_s, 1.5)
        self.assertEqual(job_req.callback_url, "http://127.0.0.1:9999/cb")

        # Affine offset unit conversion (degC <-> K)
        temp_unit = UnitConversion(customer_unit="degC", canonical_unit="K", scale=1.0, offset=273.15)
        self.assertAlmostEqual(self.mapper.convert_unit_to_canonical(temp_unit, 37.0), 310.15)
        self.assertAlmostEqual(self.mapper.convert_unit_to_customer(temp_unit, 310.15), 37.0)

        # Reject non-finite or bool numeric values
        with self.assertRaises(AdapterMappingError):
            self.adapter.translate_request("tick_sim", {"duration_ms": float("nan")})
        with self.assertRaises(AdapterMappingError):
            self.adapter.translate_request("tick_sim", {"duration_ms": True})

    def test_all_required_operations_translate_cleanly(self) -> None:
        cases = [
            ("transfer_plate", {"barcode": "BC-P1", "destination": "SHK-01:NEST"}, "move_carrier", "world", False),
            ("confirm_plate_location", {"barcode": "BC-P1", "position": "BENCH:A1"}, "confirm_carrier_slot", "world", False),
            ("tray_open", {}, "open_tray", "reader", False),
            ("tray_close", {"equipment_id": "RDR-01"}, "close_tray", "reader", False),
            ("door_open", {}, "open_door", "kbf", False),
            ("door_close", {"equipment_id": "INC-01"}, "close_door", "kbf", False),
            ("door_set", {"outer_pct": 100, "glass_pct": 50}, "set_door_fractions", "kbf", False),
            ("get_state", {"equipment_id": "SHK-01"}, "read_state", "shaker", False),
            ("list_equipment", {}, "list_devices", "world", False),
            ("list_labware", {}, "list_carriers", "world", False),
            ("list_positions", {}, "list_slots", "world", False),
            ("describe_equipment", {"equipment_id": "INC-01", "action": "open_door"}, "describe_device", "kbf", False),
            ("submit_transfer_job", {"barcode": "BC-V1", "destination": "INC-01:S1"}, "submit_job", "world", True),
            ("get_job", {"job_id": "job-1"}, "query_job", "world", False),
            ("abort_job", {"job_id": "job-1"}, "cancel_job", "world", False),
            ("ack_receipt", {"operation_id": "op-1"}, "confirm_receipt", "world", False),
            ("tick_sim", {"duration_ms": 500}, "advance_time", "world", False),
        ]
        for customer_op, payload, expected_unified, expected_dev, expected_async in cases:
            req = self.adapter.translate_request(customer_op, payload)
            self.assertEqual(req.operation, expected_unified, customer_op)
            self.assertEqual(req.target_device, expected_dev, customer_op)
            self.assertEqual(req.async_mode, expected_async, customer_op)

        # Async submit_job accepted (not yet completed) translates to HTTP 202.
        accepted_resp = OperationResponse(
            ok=True,
            operation="submit_job",
            operation_id="op-j1",
            attempt_id="att-j1",
            session_id="sess-1",
            job_id="job-1",
            lifecycle=LifecycleFlags(request_received=True, action_started=True, receipt_sent=True),
        )
        translated_job = self.adapter.translate_response(accepted_resp)
        self.assertEqual(translated_job["http_status"], 202)
        self.assertEqual(translated_job["customer_operation"], "submit_transfer_job")

    def test_translate_response_reverse_maps_state_and_errors(self) -> None:
        resp = OperationResponse(
            ok=True,
            operation="read_state",
            operation_id="op-1",
            attempt_id="att-1",
            session_id="sess-1",
            result={
                "locations": {"plate-1": "shaker.nest", "plate-2": "bench.plate_2"},
                "devices": {"shaker": {"device": "shaker", "state": "idle"}},
                "carriers": {
                    "plate-1": {
                        "id": "plate-1",
                        "port_id": "shaker.nest",
                        "slot": ["shaker", "nest"],
                        "candidate_slots": [["bench", "plate_1"], ["shaker", "nest"]],
                    }
                },
                "slots": {
                    "shaker.nest": {
                        "port_id": "shaker.nest",
                        "owner": "shaker",
                        "occupant": "plate-1",
                    }
                },
            },
            lifecycle=LifecycleFlags(
                request_received=True,
                action_started=True,
                action_effective=True,
                action_completed=True,
                receipt_sent=True,
            ),
            sim_time_s=3.5,
            wall_time_ms=1.2,
        )
        translated = self.adapter.translate_response(resp)
        self.assertTrue(translated["ok"])
        self.assertEqual(translated["status_code"], "OK")
        self.assertEqual(translated["http_status"], 200)
        self.assertEqual(translated["customer_operation"], "get_state")
        self.assertAlmostEqual(translated["sim_time_ms"], 3500.0)
        self.assertEqual(
            translated["data"]["locations"],
            {"BC-P1": "SHK-01:NEST", "BC-P2": "BENCH:A2"},
        )
        self.assertIn("SHK-01", translated["data"]["devices"])
        self.assertEqual(translated["data"]["devices"]["SHK-01"]["device"], "SHK-01")
        p1 = translated["data"]["carriers"]["BC-P1"]
        self.assertEqual(p1["id"], "BC-P1")
        self.assertEqual(p1["port_id"], "SHK-01:NEST")
        self.assertEqual(p1["slot"], "SHK-01:NEST")
        self.assertEqual(p1["candidate_slots"], ["BENCH:A1", "SHK-01:NEST"])
        nest = translated["data"]["slots"]["SHK-01:NEST"]
        self.assertEqual(nest["owner"], "SHK-01")
        self.assertEqual(nest["occupant"], "BC-P1")
        # Must be deterministically JSON-serializable.
        self.assertTrue(canonical_json(translated))

        # Error translation for every canonical error code.
        for code in ALL_ERROR_CODES:
            cust_code, http_status = self.adapter.map_error_code(code)
            err_resp = OperationResponse(
                ok=False,
                operation="move_carrier",
                operation_id="op-err",
                attempt_id="att-err",
                session_id="sess-1",
                error=OperationError(
                    code=code,
                    message=f"Simulated {code}",
                    details={"carrier": "plate-1", "slot": "shaker.nest"},
                ),
            )
            err_out = self.adapter.translate_response(err_resp)
            self.assertFalse(err_out["ok"])
            self.assertEqual(err_out["status_code"], cust_code)
            self.assertEqual(err_out["http_status"], http_status)
            self.assertEqual(err_out["error"]["code"], code)
            self.assertEqual(err_out["error"]["customer_code"], cust_code)
            self.assertEqual(err_out["error"]["http_status"], http_status)
            self.assertEqual(err_out["error"]["details"]["carrier"], "BC-P1")
            self.assertEqual(err_out["error"]["details"]["slot"], "SHK-01:NEST")
            self.assertEqual(self.mapper.to_canonical_error_code(cust_code), code)


class TestUnknownOperationRejection(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = build_synthetic_enterprise_adapter()

    def test_unknown_customer_operation_maps_explicitly_to_unsupported_501(self) -> None:
        for bad_op in ("calibrate_laser", "raw_cli_exec", "move_carrier"):
            self.assertFalse(self.adapter.is_supported_operation(bad_op))
            req = self.adapter.translate_request(
                bad_op,
                {"equipment_id": "SHK-01", "arg": 123},
                client_request_id="req-bad",
                session_id="sess-bad",
            )
            self.assertEqual(req.operation, "unknown_op")
            self.assertEqual(req.target_device, "shaker")
            self.assertEqual(req.params["customer_op"], bad_op)
            self.assertEqual(req.params["error_code"], "UNSUPPORTED_OPERATION")
            self.assertEqual(req.params["http_status"], 501)
            self.assertTrue(req.params["unsupported"])

            resp = self.adapter.build_unsupported_operation_response(
                req,
                operation_id="op-u1",
                attempt_id="att-u1",
                session_id="sess-bad",
            )
            self.assertFalse(resp.ok)
            self.assertIsNotNone(resp.error)
            assert resp.error is not None
            self.assertEqual(resp.error.code, "UNSUPPORTED_OPERATION")
            self.assertEqual(resp.error.http_status, 501)
            self.assertEqual(resp.error.customer_code, "ERR_OP_UNSUPPORTED")
            self.assertIsNotNone(resp.customer_payload)
            assert resp.customer_payload is not None
            self.assertEqual(resp.customer_payload["http_status"], 501)
            self.assertEqual(resp.customer_payload["status_code"], "ERR_OP_UNSUPPORTED")

            with self.assertRaises(UnsupportedOperationError) as ctx:
                self.adapter.mapper.resolve_operation(bad_op)
            self.assertEqual(ctx.exception.code, "UNSUPPORTED_OPERATION")
            self.assertEqual(ctx.exception.http_status, 501)

    def test_declared_but_unsupported_operation_is_rejected_with_501(self) -> None:
        base_cfg = load_builtin_adapter_config("synthetic_enterprise")
        cfg_with_uncovered = replace(
            base_cfg,
            operations=(
                *base_cfg.operations,
                OperationMapping(
                    customer_op="wash_tips",
                    unified_op="unknown_op",
                    http_method="POST",
                    http_path="/api/v1/wash-tips",
                    supported=False,
                ),
            ),
        )
        adapter = BaseCustomerAdapter(cfg_with_uncovered)
        self.assertFalse(adapter.is_supported_operation("wash_tips"))
        self.assertIn("wash_tips", adapter.unsupported_customer_operations())
        req = adapter.translate_request("wash_tips", {})
        self.assertEqual(req.operation, "unknown_op")
        self.assertEqual(req.params["error_code"], "UNSUPPORTED_OPERATION")
        self.assertEqual(req.params["http_status"], 501)


class TestIdempotencyPolicyHardSemantics(unittest.TestCase):
    def test_mode_none_strictly_forbids_deduplication_and_native_cli_request_id(self) -> None:
        default_adapter = build_synthetic_enterprise_adapter()
        self.assertEqual(default_adapter.config.idempotency.mode, "none")
        self.assertFalse(default_adapter.should_use_native_cli_request_id())
        self.assertFalse(default_adapter.should_deduplicate_in_adapter())
        self.assertIsNone(
            default_adapter.extract_idempotency_key({"client_request_id": "req-1"}, client_request_id="req-1")
        )

        # Even if a raw config sets conflicting flags with mode="none", hard guards MUST return False.
        contradictory_cfg = replace(
            default_adapter.config,
            idempotency=IdempotencyPolicy(
                mode="none",
                key_field="client_request_id",
                use_native_cli_request_id=True,
                replay_cached_receipt=True,
                reject_conflicting_payload=True,
            ),
        )
        guarded = BaseCustomerAdapter(contradictory_cfg)
        self.assertFalse(guarded.should_use_native_cli_request_id())
        self.assertFalse(guarded.should_deduplicate_in_adapter())
        self.assertIsNone(guarded.extract_idempotency_key({"client_request_id": "req-2"}))
        with self.assertRaises(AdapterConfigError):
            validate_adapter_config(contradictory_cfg, strict_idempotency=True)

    def test_idempotency_mode_switches_behave_accurately(self) -> None:
        a_none = build_synthetic_enterprise_adapter(idempotency_mode="none")
        a_req = build_synthetic_enterprise_adapter(idempotency_mode="client_request_id")
        a_tok = build_synthetic_enterprise_adapter(idempotency_mode="operation_token")

        self.assertFalse(a_none.should_use_native_cli_request_id())
        self.assertFalse(a_none.should_deduplicate_in_adapter())

        self.assertTrue(a_req.should_use_native_cli_request_id())
        self.assertTrue(a_req.should_deduplicate_in_adapter())
        self.assertEqual(
            a_req.extract_idempotency_key({"client_request_id": "cid-42"}),
            "cid-42",
        )

        self.assertFalse(a_tok.should_use_native_cli_request_id())
        self.assertTrue(a_tok.should_deduplicate_in_adapter())
        self.assertEqual(
            a_tok.extract_idempotency_key({"operation_token": "tok-99"}),
            "tok-99",
        )

        # Fine-grained policy: native CLI only vs adapter-only
        native_only = BaseCustomerAdapter(
            replace(
                a_none.config,
                idempotency=IdempotencyPolicy(
                    mode="client_request_id",
                    use_native_cli_request_id=True,
                    replay_cached_receipt=False,
                ),
            )
        )
        self.assertTrue(native_only.should_use_native_cli_request_id())
        self.assertFalse(native_only.should_deduplicate_in_adapter())

        adapter_only = BaseCustomerAdapter(
            replace(
                a_none.config,
                idempotency=IdempotencyPolicy(
                    mode="client_request_id",
                    use_native_cli_request_id=False,
                    replay_cached_receipt=True,
                ),
            )
        )
        self.assertFalse(adapter_only.should_use_native_cli_request_id())
        self.assertTrue(adapter_only.should_deduplicate_in_adapter())

        with self.assertRaises(ValueError):
            build_synthetic_enterprise_adapter(idempotency_mode="invalid_mode")  # type: ignore[arg-type]


class TestProtocolRegistryAndSecondCustomerExtensibility(unittest.TestCase):
    def test_protocol_conformance_and_registry(self) -> None:
        self.assertIn(SYNTHETIC_ENTERPRISE_ADAPTER_NAME, list_adapters())
        adapter = get_adapter(SYNTHETIC_ENTERPRISE_ADAPTER_NAME)
        self.assertIsInstance(adapter, SyntheticEnterpriseAdapter)
        self.assertIsInstance(adapter, CustomerAdapterProtocol)

        manifest = adapter.coverage_manifest()
        self.assertEqual(manifest["adapter_name"], "synthetic_enterprise")
        self.assertFalse(manifest["idempotency"]["effective_use_native_cli_request_id"])
        self.assertIn("transfer_plate", manifest["supported_operations"])

        # Isolated registry checks
        reg = AdapterRegistry()
        self.assertEqual(reg.list(), ())
        reg.register("demo", build_synthetic_enterprise_adapter)
        self.assertTrue(reg.has("demo"))
        self.assertEqual(reg.list(), ("demo",))
        with self.assertRaises(ValueError):
            reg.register("demo", build_synthetic_enterprise_adapter)
        reg.register("demo", build_synthetic_enterprise_adapter, replace=True)
        self.assertIsInstance(reg.get("demo"), SyntheticEnterpriseAdapter)
        reg.unregister("demo")
        with self.assertRaises(KeyError):
            reg.get("demo")

    def test_second_customer_config_works_with_zero_core_code_changes(self) -> None:
        second_customer_toml = """
customer_id = "acme_biopharma"
adapter_name = "acme_biopharma_v2"
adapter_version = "2.1.0"

[metadata]
protocol = "acme_rest_v2"
ok_status_code = "ACME_OK"

[idempotency]
mode = "client_request_id"
key_field = "x_idempotency_key"
use_native_cli_request_id = true
replay_cached_receipt = false
reject_conflicting_payload = true

[device_map]
"ORB-9" = "shaker"
"PLT-RDR-2" = "reader"
"CHM-7" = "kbf"
"TBL-0" = "bench"
"CELL-0" = "world"

[slot_map]
"TBL-0/SLOT1" = "bench.plate_1"
"TBL-0/SLOT2" = "bench.plate_2"
"ORB-9/DECK" = "shaker.nest"
"PLT-RDR-2/CARRIER" = "reader.tray"
"CHM-7/SHELF1" = "kbf.1"

[carrier_map]
"LAB-001" = "plate-1"
"LAB-002" = "plate-2"

[status_code_map]
DEVICE_BUSY = "ACME_BUSY"
POSITION_OCCUPIED = "ACME_SLOT_FULL"
DEVICE_OFFLINE = "ACME_OFFLINE"
DOOR_CLOSED = "ACME_DOOR_LOCKED"
CARRIER_MISSING = "ACME_NO_LABWARE"
WRONG_FORMAT = "ACME_BAD_FORMAT"
POSITION_UNKNOWN = "ACME_NO_SLOT"
COMMAND_REJECTED = "ACME_REJECTED"
UNSUPPORTED_OPERATION = "ACME_NOT_IMPLEMENTED"
REQUEST_LOST = "ACME_REQ_DROPPED"
RECEIPT_LOST = "ACME_ACK_DROPPED"
TIMEOUT = "ACME_TIMEOUT"
UNCERTAIN_STATE = "ACME_UNCERTAIN"
DUPLICATE_REQUEST = "ACME_DUP"
SESSION_CLOSED = "ACME_CLOSED"
JOB_NOT_FOUND = "ACME_NO_JOB"
INVALID_ARGUMENT = "ACME_BAD_ARG"
INTERNAL_ERROR = "ACME_ERR"

[http_status_map]
DEVICE_BUSY = 423
POSITION_OCCUPIED = 409
DEVICE_OFFLINE = 503
DOOR_CLOSED = 409
CARRIER_MISSING = 404
WRONG_FORMAT = 422
POSITION_UNKNOWN = 404
COMMAND_REJECTED = 409
UNSUPPORTED_OPERATION = 501
REQUEST_LOST = 502
RECEIPT_LOST = 502
TIMEOUT = 504
UNCERTAIN_STATE = 409
DUPLICATE_REQUEST = 409
SESSION_CLOSED = 410
JOB_NOT_FOUND = 404
INVALID_ARGUMENT = 400
INTERNAL_ERROR = 500

[[operations]]
customer_op = "move_labware"
unified_op = "move_carrier"
http_method = "POST"
http_path = "/v2/labware/move"

[[operations.params]]
customer_name = "labware_id"
canonical_name = "carrier"
value_kind = "carrier_id"
required = true

[[operations.params]]
customer_name = "target_site"
canonical_name = "to"
value_kind = "slot_id"
required = true

[[operations.params]]
customer_name = "eta_min"
canonical_name = "duration_s"
value_kind = "number"
required = false

[operations.params.unit]
customer_unit = "min"
canonical_unit = "s"
scale = 60.0
offset = 0.0

[[operations]]
customer_op = "query_cell"
unified_op = "read_state"
http_method = "GET"
http_path = "/v2/cell/state"
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "acme_biopharma.toml"
            cfg_path.write_text(second_customer_toml.strip(), encoding="utf-8")

            reg = AdapterRegistry()
            reg.register(
                "acme_biopharma_v2",
                lambda: build_adapter_from_config(cfg_path),
            )
            acme = reg.get("acme_biopharma_v2")
            self.assertIsInstance(acme, CustomerAdapterProtocol)
            self.assertTrue(acme.should_use_native_cli_request_id())
            self.assertFalse(acme.should_deduplicate_in_adapter())
            self.assertEqual(
                acme.extract_idempotency_key({"x_idempotency_key": "acme-k-7"}),
                "acme-k-7",
            )

            req = acme.translate_request(
                "move_labware",
                {
                    "labware_id": "LAB-001",
                    "target_site": "ORB-9/DECK",
                    "eta_min": 0.5,
                    "x_idempotency_key": "acme-k-7",
                },
            )
            self.assertEqual(req.operation, "move_carrier")
            self.assertEqual(req.target_device, "world")
            self.assertEqual(req.client_request_id, "acme-k-7")
            self.assertEqual(req.params["carrier"], "plate-1")
            self.assertEqual(req.params["to"], "shaker.nest")
            self.assertAlmostEqual(req.params["duration_s"], 30.0)

            # Unmapped op returns ACME_NOT_IMPLEMENTED + 501
            bad_req = acme.translate_request("transfer_plate", {"barcode": "BC-P1"})
            self.assertEqual(bad_req.operation, "unknown_op")
            self.assertEqual(bad_req.params["customer_code"], "ACME_NOT_IMPLEMENTED")
            self.assertEqual(bad_req.params["http_status"], 501)

            # Response translates back into ACME domain IDs and status code
            resp = OperationResponse(
                ok=True,
                operation="read_state",
                operation_id="op-a1",
                attempt_id="att-a1",
                session_id="sess-a1",
                result={"locations": {"plate-1": "shaker.nest", "plate-2": "bench.plate_2"}},
            )
            out = acme.translate_response(resp)
            self.assertEqual(out["status_code"], "ACME_OK")
            self.assertEqual(out["customer_operation"], "query_cell")
            self.assertEqual(
                out["data"]["locations"],
                {"LAB-001": "ORB-9/DECK", "LAB-002": "TBL-0/SLOT2"},
            )

            # Registering via global register_adapter works cleanly too (clean up afterwards).
            register_adapter("acme_temp_test", lambda: build_adapter_from_config(cfg_path), replace=True)
            try:
                self.assertIn("acme_temp_test", list_adapters())
                self.assertEqual(get_adapter("acme_temp_test").customer_id, "acme_biopharma")
            finally:
                adapter_base._DEFAULT_REGISTRY.unregister("acme_temp_test")


if __name__ == "__main__":
    unittest.main()
