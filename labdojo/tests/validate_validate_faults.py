"""Comprehensive test suite for LabDojo Validate scenarios, sessions, and fault injection.

Run:
    python -B -m labdojo.tests.validate_validate_faults
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import random
import tempfile
from typing import Any

from labdojo.validate.contract import (
    ALL_FAULT_TYPES,
    FaultRule,
    OperationRequest,
    WorkcellSpec,
    canonical_json,
)
from labdojo.validate.faults import (
    POST_EXECUTION_FAULT_TYPES,
    PRE_EXECUTION_FAULT_TYPES,
    DeterministicFaultInjector,
    fault_rule_to_error,
)
from labdojo.validate.protocols import FaultInjectorProtocol, ValidateSessionProtocol
from labdojo.validate.scenario import (
    REQUIRED_SUITE_V1_CASE_IDS,
    default_empty_workcell_spec,
    default_suite_spec,
    load_scenario_spec,
    load_suite_spec,
    load_workcell_spec,
)
from labdojo.validate.session import ValidateSession

FORBIDDEN_PUBLIC_KEYS = frozenset((
    "hidden",
    "hidden_meta",
    "hidden_config",
    "seed",
    "stray_light",
    "world_truth",
    "evaluator_state",
    "host_truth",
    "host_input_manifest",
))


def _assert_no_leak(payload: Any, *, canaries: tuple[str, ...], path: str = "root") -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            assert key not in FORBIDDEN_PUBLIC_KEYS, f"S2 leak: forbidden key {key!r} at {path}.{key}"
            _assert_no_leak(value, canaries=canaries, path=f"{path}.{key}")
    elif isinstance(payload, (list, tuple)):
        for idx, item in enumerate(payload):
            _assert_no_leak(item, canaries=canaries, path=f"{path}[{idx}]")
    elif isinstance(payload, str):
        for canary in canaries:
            assert canary not in payload, f"S2 leak: canary {canary!r} exposed at {path}"


def test_zero_test_imports_in_runtime_modules() -> None:
    validate_dir = Path(__file__).resolve().parent.parent / "validate"
    for filename in ("scenario.py", "session.py", "faults.py"):
        src = (validate_dir / filename).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=filename)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("labdojo.tests"), f"Forbidden test import in {filename}: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("labdojo.tests"), f"Forbidden test import in {filename}: {mod}"
    print("OK test_zero_test_imports_in_runtime_modules")


def test_workcell_and_suite_v1_loading() -> None:
    wc = default_empty_workcell_spec()
    assert wc.workcell_id == "empty_three_device_cell"
    assert wc.handoff_duration_s == 2.0

    suite = default_suite_spec()
    assert suite.suite_id == "validate_suite_v1"
    assert suite.workcell.workcell_id == "empty_three_device_cell"

    case_ids = tuple(s.case_id for s in suite.scenarios)
    assert len(case_ids) == 15, f"Expected 15 scenarios, got {len(case_ids)}"
    assert case_ids == REQUIRED_SUITE_V1_CASE_IDS, f"Suite case_ids mismatch: {case_ids}"

    # Every scenario has a deterministic unique integer seed and valid expectation.
    seeds = [s.seed for s in suite.scenarios]
    assert len(set(seeds)) == 15, "All 15 suite_v1 scenarios must have distinct seeds"

    # Verify all 8 fault types are represented across suite_v1.
    covered_fault_types = {f.fault_type for s in suite.scenarios for f in s.faults}
    missing = set(ALL_FAULT_TYPES) - covered_fault_types
    assert not missing, f"suite_v1 missing fault types: {sorted(missing)}"

    # Verify load_scenario_spec and initial_slots override.
    sc_conflict = load_scenario_spec("target_slot_conflict")
    assert sc_conflict.initial_slots["plate-2"] == "reader.tray"

    sc_override = load_scenario_spec("normal_execution", initial_slots={"plate-1": "shaker.nest"})
    assert sc_override.initial_slots["plate-1"] == "shaker.nest"

    # Verify JSON loading for both WorkcellSpec and SuiteSpec.
    with tempfile.TemporaryDirectory(prefix="val_faults_json_") as td:
        td_path = Path(td)
        wc_json = td_path / "workcell.json"
        wc_json.write_text(json.dumps(wc.to_dict(), indent=2), encoding="utf-8")
        wc_loaded = load_workcell_spec(wc_json)
        assert wc_loaded.digest() == wc.digest()

        suite_json = td_path / "suite.json"
        suite_json.write_text(json.dumps(suite.to_dict(), indent=2), encoding="utf-8")
        suite_loaded = load_suite_spec(suite_json)
        assert suite_loaded.digest() == suite.digest()
        sc_from_json = load_scenario_spec("receipt_lost", suite_path=suite_json)
        assert sc_from_json.case_id == "receipt_lost"
        assert sc_from_json.faults[0].fault_type == "receipt_lost"

    print("OK test_workcell_and_suite_v1_loading (15 scenarios, all 8 fault types, TOML + JSON)")


def test_session_operations_clock_and_interlocks() -> None:
    scenario = load_scenario_spec("normal_execution")
    with ValidateSession(scenario=scenario, session_id="val-test-session-1") as sess:
        assert isinstance(sess, ValidateSessionProtocol)
        assert sess.session_id == "val-test-session-1"
        assert sess.sim_time_s == 0.0

        snap_param = sess.parameter_snapshot
        assert snap_param["schema"] == "labdojo.validate.public_parameters.v1"
        assert snap_param["backend"] == "unified"
        assert snap_param["digest"] == sess.parameter_snapshot_digest
        assert set(snap_param["devices"].keys()) == {"reader", "kbf", "shaker"}

        # Query operations through native Core.execute.
        r_devs = sess.execute_operation(OperationRequest(operation="list_devices"))
        assert r_devs.ok and set(r_devs.result["devices"].keys()) == {"reader", "kbf", "shaker"}

        r_cars = sess.execute_operation(OperationRequest(operation="list_carriers"))
        assert r_cars.ok and {c["id"] for c in r_cars.result["carriers"]} == {"plate-1", "plate-2", "vial-1"}

        r_slots = sess.execute_operation(OperationRequest(operation="list_slots"))
        assert r_slots.ok
        for expected_slot in ("bench.plate_1", "bench.plate_2", "bench.vial_1", "reader.tray", "kbf.1", "shaker.nest"):
            assert expected_slot in r_slots.result["slots"]

        r_desc = sess.execute_operation(OperationRequest(operation="describe_device", target_device="reader"))
        assert r_desc.ok and r_desc.result["asset"] == "absorbance_reader"

        r_read = sess.execute_operation(OperationRequest(operation="read_state", target_device="kbf"))
        assert r_read.ok and r_read.result["official_ops"] is True

        # Moving plate-1 into reader.tray with closed tray must fail with DOOR_CLOSED and ZERO clock advance.
        r_closed = sess.execute_operation(
            OperationRequest(
                operation="move_carrier",
                params={"carrier": "plate-1", "to": "reader.tray", "duration_s": 2.5},
            )
        )
        assert not r_closed.ok
        assert r_closed.error is not None and r_closed.error.code == "DOOR_CLOSED"
        assert sess.sim_time_s == 0.0

        # Open reader tray and move plate-1 with timed transfer (advances UnifiedLabClock).
        r_open_tray = sess.execute_operation(OperationRequest(operation="open_tray", target_device="reader"))
        assert r_open_tray.ok and r_open_tray.result["tray_open"] is True

        r_move_timed = sess.execute_operation(
            OperationRequest(
                operation="move_carrier",
                params={"carrier": "plate-1", "to": "reader.tray", "duration_s": 2.5},
            )
        )
        assert r_move_timed.ok
        assert r_move_timed.result["timed"] is True
        assert r_move_timed.result["to_port"] == "reader.tray"
        assert abs(sess.sim_time_s - 2.5) < 1e-9
        assert abs(sess.world.time_s - 2.5) < 1e-9
        assert abs(sess.cli_session.time_s - 2.5) < 1e-9

        # Moving plate-2 onto already occupied reader.tray must fail with POSITION_OCCUPIED and zero clock advance.
        r_occ = sess.execute_operation(
            OperationRequest(
                operation="move_carrier",
                params={"carrier": "plate-2", "to": "reader.tray", "duration_s": 2.0},
            )
        )
        assert not r_occ.ok and r_occ.error is not None and r_occ.error.code == "POSITION_OCCUPIED"
        assert abs(sess.sim_time_s - 2.5) < 1e-9

        # Sync CLI path (duration_s = 0.0) moves plate-2 to shaker.nest without advancing clock.
        r_sync_move = sess.execute_operation(
            OperationRequest(
                operation="move_carrier",
                params={"carrier": "plate-2", "to": "shaker.nest", "duration_s": 0.0},
            )
        )
        assert r_sync_move.ok and r_sync_move.result["to_port"] == "shaker.nest"
        assert abs(sess.sim_time_s - 2.5) < 1e-9

        # WrongFormat check on bench slot.
        r_wrong_fmt = sess.execute_operation(
            OperationRequest(
                operation="move_carrier",
                params={"carrier": "vial-1", "to": "bench.plate_1", "duration_s": 1.0},
            )
        )
        assert not r_wrong_fmt.ok and r_wrong_fmt.error is not None and r_wrong_fmt.error.code == "WRONG_FORMAT"

        # KBF door operations: set_door_fractions, open_door, close_door.
        r_frac = sess.execute_operation(
            OperationRequest(
                operation="set_door_fractions",
                target_device="kbf",
                params={"outer": 1.0, "glass": 0.5},
            )
        )
        assert r_frac.ok and r_frac.result["door_open"] is False

        r_open_door = sess.execute_operation(OperationRequest(operation="open_door", target_device="kbf"))
        assert r_open_door.ok and r_open_door.result["door_open"] is True
        time_after_door = sess.sim_time_s
        assert time_after_door > 2.5

        r_move_vial = sess.execute_operation(
            OperationRequest(
                operation="move_carrier",
                params={"carrier": "vial-1", "to": "kbf.1", "duration_s": 1.5},
            )
        )
        assert r_move_vial.ok and r_move_vial.result["to_port"] == "kbf.1"
        assert abs(sess.sim_time_s - (time_after_door + 1.5)) < 1e-9

        r_close_door = sess.execute_operation(OperationRequest(operation="close_door", target_device="kbf"))
        assert r_close_door.ok and r_close_door.result["door_open"] is False

        r_close_tray = sess.execute_operation(OperationRequest(operation="close_tray", target_device="reader"))
        assert r_close_tray.ok and r_close_tray.result["tray_open"] is False

        # Unknown operation rejected cleanly.
        r_unk = sess.execute_operation(OperationRequest(operation="unknown_op"))
        assert not r_unk.ok and r_unk.error is not None and r_unk.error.code == "UNSUPPORTED_OPERATION"

        # advance_time advances UnifiedLabClock and Session ledger.
        t_before_adv = sess.sim_time_s
        t_after_adv = sess.advance_time(3.25)
        assert abs(t_after_adv - (t_before_adv + 3.25)) < 1e-9
        assert abs(sess.cli_session.time_s - t_after_adv) < 1e-9

        # Native action log export.
        with tempfile.TemporaryDirectory(prefix="val_faults_log_") as td:
            log_path = sess.export_native_action_log(Path(td) / "native_action_log.jsonl")
            assert log_path.is_file()
            lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            assert len(lines) >= 2 and lines[0]["record_type"] == "session_open"

        sess.world.check_invariants()

    # Closed session must refuse further operations with SESSION_CLOSED.
    r_after_close = sess.execute_operation(OperationRequest(operation="list_devices"))
    assert not r_after_close.ok and r_after_close.error is not None and r_after_close.error.code == "SESSION_CLOSED"
    # Second close is idempotent.
    sess.close()
    print("OK test_session_operations_clock_and_interlocks")


def test_session_uncertain_block_initial_slots_and_request_id_policy() -> None:
    # 1. initial_slots override puts plate-2 in shaker.nest at t=0.
    with ValidateSession(initial_slots={"plate-2": "shaker.nest"}) as sess:
        snap = sess.public_snapshot()
        assert snap["carriers"]["plate-2"]["port_id"] == "shaker.nest"
        assert snap["slots"]["shaker.nest"]["occupant"] == "plate-2"

        # 2. block_slot / clear_blocked_slot on free bench.plate_2.
        blk = sess.block_slot("bench.plate_2", reason="sensor_obstructed")
        assert blk["blocked"] is True and blk["available"] is False
        r_blocked_move = sess.execute_operation(
            OperationRequest(
                operation="move_carrier",
                params={"carrier": "plate-1", "to": "bench.plate_2", "duration_s": 0.0},
            )
        )
        assert not r_blocked_move.ok and r_blocked_move.error is not None
        assert r_blocked_move.error.code == "POSITION_OCCUPIED"

        clr = sess.clear_blocked_slot("bench.plate_2")
        assert clr["blocked"] is False and clr["available"] is True

        # 3. mark_carrier_uncertain + confirm_carrier_slot recovery.
        unc = sess.mark_carrier_uncertain("plate-1", ["bench.plate_1", "bench.plate_2"], reason="power_loss")
        assert unc["state"] == "uncertain"
        assert set(unc["candidate_slots"]) == {"bench.plate_1", "bench.plate_2"}
        sess.world.check_invariants()

        # Cannot move an uncertain carrier before confirming.
        r_unc_move = sess.execute_operation(
            OperationRequest(
                operation="move_carrier",
                params={"carrier": "plate-1", "to": "bench.plate_2", "duration_s": 0.0},
            )
        )
        assert not r_unc_move.ok and r_unc_move.error is not None
        assert r_unc_move.error.code == "COMMAND_REJECTED"

        # Confirm carrier slot via native Core.execute.
        r_conf = sess.execute_operation(
            OperationRequest(
                operation="confirm_carrier_slot",
                params={"carrier": "plate-1", "slot": "bench.plate_2"},
            )
        )
        assert r_conf.ok and r_conf.result["confirmed"] is True and r_conf.result["port_id"] == "bench.plate_2"
        sess.world.check_invariants()

        # 4. Native --request-id gating: MUST NOT deduplicate when use_native_cli_request_id=False.
        req_no_dedup = OperationRequest(
            operation="move_carrier",
            params={"carrier": "plate-1", "to": "bench.plate_1", "duration_s": 0.0},
            client_request_id="cid-no-dedup-1",
        )
        r1 = sess.execute_operation(req_no_dedup, use_native_cli_request_id=False)
        assert r1.ok
        # Repeating the exact same request with use_native_cli_request_id=False MUST execute again and fail (already at target).
        r2 = sess.execute_operation(req_no_dedup, use_native_cli_request_id=False)
        assert not r2.ok and r2.error is not None and r2.error.code == "COMMAND_REJECTED"

        # 5. When use_native_cli_request_id=True, native CLI --request-id replays same payload and rejects conflict.
        req_dedup = OperationRequest(
            operation="move_carrier",
            params={"carrier": "plate-1", "to": "bench.plate_2", "duration_s": 0.0},
            client_request_id="cid-dedup-cli-1",
        )
        d1 = sess.execute_operation(req_dedup, use_native_cli_request_id=True)
        assert d1.ok
        d2 = sess.execute_operation(req_dedup, use_native_cli_request_id=True)
        assert d2.ok and d2.result["to_port"] == "bench.plate_2"

        req_conflict = OperationRequest(
            operation="move_carrier",
            params={"carrier": "plate-1", "to": "bench.plate_1", "duration_s": 0.0},
            client_request_id="cid-dedup-cli-1",
        )
        d_conf = sess.execute_operation(req_conflict, use_native_cli_request_id=True)
        assert not d_conf.ok and d_conf.error is not None and d_conf.error.code == "DUPLICATE_REQUEST"

        # 6. Same strict gating on timed move_carrier path (duration_s > 0).
        req_timed_dedup = OperationRequest(
            operation="move_carrier",
            params={"carrier": "plate-1", "to": "bench.plate_1", "duration_s": 1.0},
            client_request_id="cid-dedup-timed-1",
        )
        t1 = sess.execute_operation(req_timed_dedup, use_native_cli_request_id=True)
        t_after_t1 = sess.sim_time_s
        assert t1.ok and t_after_t1 == 1.0
        t2 = sess.execute_operation(req_timed_dedup, use_native_cli_request_id=True)
        assert t2.ok and t2.duplicate_of == t1.operation_id and sess.sim_time_s == t_after_t1

        req_timed_conflict = OperationRequest(
            operation="move_carrier",
            params={"carrier": "plate-1", "to": "bench.plate_2", "duration_s": 1.0},
            client_request_id="cid-dedup-timed-1",
        )
        t_conf = sess.execute_operation(req_timed_conflict, use_native_cli_request_id=True)
        assert not t_conf.ok and t_conf.error is not None and t_conf.error.code == "DUPLICATE_REQUEST"

    print("OK test_session_uncertain_block_initial_slots_and_request_id_policy")


def test_s2_zero_canary_leak() -> None:
    base_wc = default_empty_workcell_spec()
    canaries = (
        "VALIDATE_HIDDEN_CANARY_READER_901",
        "VALIDATE_HIDDEN_CANARY_KBF_902",
        "VALIDATE_HIDDEN_CANARY_SHAKER_903",
        "ULTRA_SECRET_CANARY_XYZ_777",
    )
    custom_scenario = base_wc.scenario_toml.replace(
        "VALIDATE_HIDDEN_CANARY_READER_901",
        "ULTRA_SECRET_CANARY_XYZ_777",
    )
    wc = WorkcellSpec(
        workcell_id=base_wc.workcell_id,
        layout_toml=base_wc.layout_toml,
        scenario_toml=custom_scenario,
        handoff_duration_s=base_wc.handoff_duration_s,
        parameter_lab=base_wc.parameter_lab,
        parameter_revision=base_wc.parameter_revision,
    )
    with ValidateSession(workcell=wc) as sess:
        _assert_no_leak(sess.public_snapshot(), canaries=canaries, path="public_snapshot")
        for req in (
            OperationRequest(operation="list_devices"),
            OperationRequest(operation="list_carriers"),
            OperationRequest(operation="list_slots"),
            OperationRequest(operation="read_state", target_device="world"),
            OperationRequest(operation="read_state", target_device="reader"),
            OperationRequest(operation="read_state", target_device="kbf"),
            OperationRequest(operation="read_state", target_device="shaker"),
            OperationRequest(operation="describe_device", target_device="reader"),
            OperationRequest(operation="describe_device", target_device="kbf"),
            OperationRequest(operation="describe_device", target_device="shaker"),
            # Also trigger an error receipt and verify zero leak.
            OperationRequest(operation="move_carrier", params={"carrier": "plate-1", "to": "reader.tray", "duration_s": 1.0}),
        ):
            resp = sess.execute_operation(req)
            _assert_no_leak(resp.to_dict(), canaries=canaries, path=f"resp[{req.operation}]")

    print("OK test_s2_zero_canary_leak")


def test_fault_injector_all_eight_types_and_determinism() -> None:
    assert len(PRE_EXECUTION_FAULT_TYPES | POST_EXECUTION_FAULT_TYPES) == 8
    assert PRE_EXECUTION_FAULT_TYPES.isdisjoint(POST_EXECUTION_FAULT_TYPES)
    assert set(ALL_FAULT_TYPES) == (PRE_EXECUTION_FAULT_TYPES | POST_EXECUTION_FAULT_TYPES)

    # 1. Test every single one of the 8 fault types triggers cleanly in its phase.
    rules_all8 = [
        FaultRule(fault_id="f_busy", fault_type="device_busy", target_op="open_tray", target_device="reader", trigger_on_call=1),
        FaultRule(fault_id="f_occ", fault_type="position_occupied", target_op="move_carrier", target_slot="reader.tray", trigger_on_call=1),
        FaultRule(fault_id="f_off", fault_type="device_offline", target_op="open_door", target_device="kbf", trigger_on_call=1),
        FaultRule(fault_id="f_reqlost", fault_type="request_lost", target_op="move_carrier", target_carrier="plate-2", trigger_on_call=1),
        FaultRule(fault_id="f_rcptlost", fault_type="receipt_lost", target_op="move_carrier", target_carrier="plate-1", trigger_on_call=1),
        FaultRule(fault_id="f_delay", fault_type="response_delay", target_op="open_tray", target_device="reader", trigger_on_call=1, params={"delay_s": 3.0}),
        FaultRule(fault_id="f_dup", fault_type="duplicate_request", target_op="close_tray", target_device="reader", trigger_on_call=1),
        FaultRule(fault_id="f_unc", fault_type="uncertain_state", target_op="move_carrier", target_carrier="vial-1", trigger_on_call=1),
    ]
    inj = DeterministicFaultInjector(rules_all8, seed=42)
    assert isinstance(inj, FaultInjectorProtocol)

    pre_cases = [
        ("f_busy", OperationRequest(operation="open_tray", target_device="reader")),
        ("f_occ", OperationRequest(operation="move_carrier", params={"carrier": "plate-1", "to": "reader.tray"})),
        ("f_off", OperationRequest(operation="open_door", target_device="kbf")),
        ("f_reqlost", OperationRequest(operation="move_carrier", params={"carrier": "plate-2", "to": "shaker.nest"})),
    ]
    seq = 1
    for expected_id, req in pre_cases:
        matched = inj.match_pre_execution(req, sim_time_s=float(seq))
        assert matched is not None and matched.fault_id == expected_id
        err = fault_rule_to_error(matched)
        assert err.details["fault_id"] == expected_id
        inj.mark_triggered(matched.fault_id, event_seq=seq, sim_time_s=float(seq))
        # Second call exceeds max_triggers=1 -> None.
        assert inj.match_pre_execution(req, sim_time_s=float(seq) + 0.5) is None
        seq += 1

    post_cases = [
        ("f_rcptlost", OperationRequest(operation="move_carrier", params={"carrier": "plate-1", "to": "shaker.nest"})),
        ("f_delay", OperationRequest(operation="open_tray", target_device="reader")),
        ("f_dup", OperationRequest(operation="close_tray", target_device="reader")),
        ("f_unc", OperationRequest(operation="move_carrier", params={"carrier": "vial-1", "to": "kbf.1"})),
    ]
    for expected_id, req in post_cases:
        matched = inj.match_post_execution(req, sim_time_s=float(seq))
        assert matched is not None and matched.fault_id == expected_id
        err = fault_rule_to_error(matched)
        assert err.details["fault_id"] == expected_id
        inj.mark_triggered(matched.fault_id, event_seq=seq, sim_time_s=float(seq))
        assert inj.match_post_execution(req, sim_time_s=float(seq) + 0.5) is None
        seq += 1

    ev = inj.evidence()
    assert len(ev) == 8
    assert all(item.triggered_count == 1 and item.satisfied for item in ev)

    # 2. Verify trigger_at_sim_time_s + trigger_on_call + unsatisfied required vs optional rule.
    time_rules = [
        FaultRule(
            fault_id="f_time_gate",
            fault_type="device_busy",
            target_op="open_tray",
            target_device="reader",
            trigger_on_call=2,
            trigger_at_sim_time_s=10.0,
            max_triggers=1,
            required=True,
        ),
        FaultRule(
            fault_id="f_never_hit_req",
            fault_type="device_offline",
            target_op="close_door",
            target_device="kbf",
            required=True,
        ),
        FaultRule(
            fault_id="f_never_hit_opt",
            fault_type="device_offline",
            target_op="close_door",
            target_device="kbf",
            required=False,
        ),
    ]
    t_inj = DeterministicFaultInjector(time_rules, seed=99)
    open_req = OperationRequest(operation="open_tray", target_device="reader")
    assert t_inj.match_pre_execution(open_req, sim_time_s=5.0) is None
    assert t_inj.match_pre_execution(open_req, sim_time_s=9.9) is None
    # First call at t >= 10.0 is call 1 (needs call 2).
    assert t_inj.match_pre_execution(open_req, sim_time_s=10.0) is None
    # Second call at t >= 10.0 triggers!
    hit = t_inj.match_pre_execution(open_req, sim_time_s=11.0)
    assert hit is not None and hit.fault_id == "f_time_gate"
    t_inj.mark_triggered(hit.fault_id, event_seq=17, sim_time_s=11.0)

    ev_by_id = {e.fault_id: e for e in t_inj.evidence()}
    assert ev_by_id["f_time_gate"].satisfied is True
    assert ev_by_id["f_time_gate"].trigger_event_seqs == (17,)
    assert ev_by_id["f_time_gate"].trigger_sim_times_s == (11.0,)
    assert ev_by_id["f_never_hit_req"].triggered_count == 0
    assert ev_by_id["f_never_hit_req"].satisfied is False
    assert ev_by_id["f_never_hit_opt"].triggered_count == 0
    assert ev_by_id["f_never_hit_opt"].satisfied is True

    # 3. Seeded probability determinism + global RNG isolation + export_state/restore_state parity.
    prob_rules = [
        FaultRule(
            fault_id="f_prob",
            fault_type="device_busy",
            target_op="open_tray",
            trigger_on_call=None,
            probability=0.45,
            max_triggers=50,
            required=True,
        )
    ]

    def _run_sequence(seed: int, *, global_noise: bool = False) -> tuple[list[bool], list[dict[str, Any]]]:
        injector = DeterministicFaultInjector(prob_rules, seed=seed)
        hits: list[bool] = []
        for idx in range(1, 21):
            if global_noise:
                random.seed(999999 - idx)
                _ = random.random()
            rule = injector.match_pre_execution(open_req, sim_time_s=float(idx))
            if rule is not None:
                injector.mark_triggered(rule.fault_id, event_seq=idx, sim_time_s=float(idx))
                hits.append(True)
            else:
                hits.append(False)
        return hits, [e.to_dict() for e in injector.evidence()]

    seq_a1, ev_a1 = _run_sequence(20261226, global_noise=False)
    seq_a2, ev_a2 = _run_sequence(20261226, global_noise=True)
    seq_b, _ = _run_sequence(20261227, global_noise=False)
    assert seq_a1 == seq_a2 and ev_a1 == ev_a2, "Same seed must produce identical sequence regardless of global RNG"
    assert seq_a1 != seq_b, "Different seeds should produce distinct probabilistic sequences"

    # Export state at midpoint (step 10), JSON roundtrip, restore into brand new injector, finish steps 11..20.
    inj_split = DeterministicFaultInjector(prob_rules, seed=20261226)
    split_hits: list[bool] = []
    for idx in range(1, 11):
        rule = inj_split.match_pre_execution(open_req, sim_time_s=float(idx))
        if rule is not None:
            inj_split.mark_triggered(rule.fault_id, event_seq=idx, sim_time_s=float(idx))
            split_hits.append(True)
        else:
            split_hits.append(False)

    exported_json = canonical_json(inj_split.export_state())
    inj_restored = DeterministicFaultInjector(prob_rules, seed=0)
    inj_restored.restore_state(json.loads(exported_json))

    for idx in range(11, 21):
        rule = inj_restored.match_pre_execution(open_req, sim_time_s=float(idx))
        if rule is not None:
            inj_restored.mark_triggered(rule.fault_id, event_seq=idx, sim_time_s=float(idx))
            split_hits.append(True)
        else:
            split_hits.append(False)

    assert split_hits == seq_a1, "Restored injector must match uninterrupted run identically"
    assert [e.to_dict() for e in inj_restored.evidence()] == ev_a1

    print("OK test_fault_injector_all_eight_types_and_determinism (8 types, RNG isolation, export/restore)")


def test_all_15_suite_scenarios_instantiate_cleanly() -> None:
    suite = default_suite_spec()
    assert len(suite.scenarios) == 15
    for sc in suite.scenarios:
        with ValidateSession(workcell=suite.workcell, scenario=sc) as sess:
            sess.world.check_invariants()
            snap = sess.public_snapshot()
            for cid, expected_slot in sc.initial_slots.items():
                assert snap["carriers"][cid]["port_id"] == expected_slot, (
                    f"{sc.case_id}: carrier {cid} expected at {expected_slot}, got {snap['carriers'][cid]['port_id']}"
                )
            # Also verify fault injector initializes cleanly for every scenario.
            inj = DeterministicFaultInjector(sc.faults, seed=sc.seed)
            assert isinstance(inj, FaultInjectorProtocol)
            assert len(inj.evidence()) == len(sc.faults)

    # Device-seated carrier mark_carrier_uncertain preserves CarrierHost invariants.
    sc_conflict = load_scenario_spec("target_slot_conflict")
    with ValidateSession(workcell=suite.workcell, scenario=sc_conflict) as sess:
        assert sess.public_snapshot()["carriers"]["plate-2"]["port_id"] == "reader.tray"
        unc = sess.mark_carrier_uncertain("plate-2", ["bench.plate_2"], reason="host_comm_loss")
        assert "reader.tray" in unc["candidate_slots"]
        assert "bench.plate_2" in unc["candidate_slots"]
        sess.world.check_invariants()
        r_confirm = sess.execute_operation(
            OperationRequest(
                operation="confirm_carrier_slot",
                params={"carrier": "plate-2", "slot": "reader.tray"},
            )
        )
        assert r_confirm.ok and r_confirm.result["port_id"] == "reader.tray"
        sess.world.check_invariants()

    print("OK test_all_15_suite_scenarios_instantiate_cleanly (all 15 scenarios + device-seated uncertain)")


def main() -> int:
    test_zero_test_imports_in_runtime_modules()
    test_workcell_and_suite_v1_loading()
    test_all_15_suite_scenarios_instantiate_cleanly()
    test_session_operations_clock_and_interlocks()
    test_session_uncertain_block_initial_slots_and_request_id_policy()
    test_s2_zero_canary_leak()
    test_fault_injector_all_eight_types_and_determinism()
    print("ALL PASS validate_validate_faults")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
