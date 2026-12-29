"""Data-only parsing of the two journals written by Validate.

A CLI journal contains only operations submitted to Core. Timed handoffs
and host-side waits are represented in the Validate event journal instead.
"""

from __future__ import annotations

from hashlib import sha256
import json
from math import isfinite
from typing import Any

from labdojo.cli.log import validate_record
from labdojo.cli.unified_reader_blank import parse_unified_envelope

from .evidence import require_match


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key in recorded JSON")
    return result


def _finite_number(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise ValueError("nonfinite value in recorded JSON")
    return number


def read_object(data: bytes) -> dict[str, Any]:
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs,
                     parse_constant=_finite_number, parse_float=_finite_number)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    return obj


def read_journal(data: bytes) -> list[dict[str, Any]]:
    if not data.endswith(b"\n"):
        raise ValueError("empty or truncated JSONL journal")
    return [read_object(line) for line in data[:-1].split(b"\n")]


def _verify_native_pair(request: dict, receipt: dict) -> None:
    """Bind the CLI invocation to the normalized request and the delivered fields."""
    label = f"native request at line {request['seq']}"
    args = request["arguments"]
    cli = args["_cli_request"]
    argv = cli["argv"]
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError(f"{label}: missing argv")
    # Core removes the global option even when the supplied ID is invalid.
    # In that case it logs a generated ID and the rejected command's raw tokens.
    envelope = parse_unified_envelope(argv)
    require_match(envelope.command, request["command"], f"{label}: command")
    require_match(cli["explicit"], envelope.request_id is not None, f"{label}: explicit request_id")
    if envelope.request_id is not None:
        require_match(envelope.request_id, request["request_id"], f"{label}: request_id")
    if envelope.error is not None:
        require_match("raw_tokens" in args, True, f"{label}: invalid command envelope")
    argv = envelope.tokens

    public = receipt["hidden_state"]["public_receipt"]
    for key in ("request_id", "ok", "time_s", "device", "action", "result"):
        native_key = "device_action" if key == "action" else key
        require_match(receipt.get(native_key), public.get(key), f"{label}: recorded {key}")
    if "raw_tokens" in args:
        # Core preserves raw tokens when it cannot normalize an invalid request.
        require_match(receipt["ok"], False, f"{label}: unparsed command succeeded")
        require_match(args["raw_tokens"], argv, f"{label}: raw tokens")
        return
    if request["command"] != "call":
        require_match(receipt.get("device_action"), None, f"{label}: unexpected device action")
        if request["command"] == "read":
            require_match(argv[1], args["device"], f"{label}: target")
            require_match(sorted(argv[2:]), sorted(args.get("fields", [])), f"{label}: fields")
            result = receipt.get("result")
            if isinstance(result, dict) and "device" in result:
                require_match(result["device"], args["device"], f"{label}: state target")
        elif request["command"] == "describe":
            options = [args["action"]] if "action" in args else []
            require_match(argv[1:], [args["device"], *options], f"{label}: description")
        elif request["command"] == "list":
            require_match(argv[1:], ["--kind", args["kind"]], f"{label}: list kind")
        else:
            raise ValueError(f"{label}: unknown Validate command")
        return

    device, action, values = args["device"], args["action"], args["values"]
    require_match(argv[1:3], [device, action], f"{label}: argv")
    require_match([receipt.get("device"), receipt.get("device_action")], [device, action],
                  f"{label}: receipt target or action")
    # ValidateSession emits named flag/value pairs, with no shell quoting or
    # external files. The CLI normalizes numeric door fractions to numbers.
    flags = argv[3:]
    require_match(len(flags), 2 * len(values), f"{label}: flag count")
    supplied = dict(zip(flags[::2], flags[1::2]))
    require_match(sorted(supplied), sorted("--" + key for key in values), f"{label}: flags")
    for key, value in values.items():
        token = supplied["--" + key]
        actual = float(token) if type(value) in (float, int) else token
        require_match(actual, float(value) if type(value) in (float, int) else value,
                      f"{label}: argument {key}")
    if receipt["ok"]:
        result = receipt["result"]
        if action in {"move_carrier", "confirm_carrier_slot"}:
            flag, port = ("to", "to_port") if action == "move_carrier" else ("slot", "port_id")
            require_match([result["carrier"], result[port]], [values["carrier"], values[flag]],
                          f"{label}: carrier or destination")
        for key in ("device", "action"):
            if key in result:
                require_match(result[key], args[key], f"{label}: result {key}")


def native_evidence(
    data: bytes, *, session_id: str, seed: int, sim_version: str,
) -> dict[str, Any]:
    """Validate the recorded request/receipt pairs without executing them."""
    rows = read_journal(data)
    header = rows[0]
    if (header.get("record_type") != "session_open" or header.get("session_id") != session_id
            or header["source"].get("seed") != seed
            or header["source"].get("evaluation_version") != sim_version):
        raise ValueError("native journal session, seed or version mismatch")
    if len(rows) % 2 == 0:
        raise ValueError("native journal is missing a receipt")
    previous = 0.0
    moves = []
    actions = []
    for seq, row in enumerate(rows, 1):
        validate_record(row)
        if (row["seq"] != seq or row["source"] != header["source"]
                or row["time_s"] < previous):
            raise ValueError(f"native journal sequence, source or time mismatch at line {seq}")
        previous = row["time_s"]
        if seq == 1:
            continue
        if seq % 2 == 0:
            if row["record_type"] != "request":
                raise ValueError(f"missing native request at line {seq}")
            continue
        request = rows[seq - 2]
        if (row["record_type"] != "receipt" or row["request_seq"] != request["seq"]
                or row["request_id"] != request["request_id"]):
            raise ValueError(f"native receipt does not match request at line {seq}")
        _verify_native_pair(request, row)
        if row["ok"] and row.get("device_action"):
            actions.append(row["device_action"])
        if row["ok"] and row.get("device_action") == "move_carrier":
            result = row["result"]
            moves.append({"carrier": result["carrier"], "from": result["from_port"],
                          "to": result["to_port"], "time_s": row["time_s"]})
    return {"native_log_sha256": sha256(data).hexdigest(), "native_moves": moves, "native_actions": actions}
