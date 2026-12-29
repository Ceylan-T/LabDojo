#!/usr/local/bin/python3 -I
"""Standalone Unix-socket CLI client for Harbor containers."""

from __future__ import annotations

import json
import re
import math
import secrets
import socket
import sys
import time
from typing import Any, Sequence


SOCKET_PATH = "/run/labdojo/kit.sock"
TIMEOUT_S = 60.0
MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
READ_CHUNK_BYTES = 65536
ERROR_EXIT_CODE = 2
REQUEST_ID = r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}"
_RESPONSE_KEYS = frozenset(("exit_code", "stdout", "stderr"))


class _ClientError(Exception):
    """Fixed-message client failure that never echoes untrusted content."""

    def __init__(self, public_message: str) -> None:
        super().__init__(public_message)
        self.public_message = public_message


class _ArgumentError(_ClientError):
    pass


class _RequestTooLargeError(_ClientError):
    pass


class _ResponseTooLargeError(_ClientError):
    pass


class _ProtocolError(_ClientError):
    pass


def _is_valid_request_id(value: str) -> bool:
    return type(value) is str and re.fullmatch(REQUEST_ID, value) is not None


def _build_request(argv: Sequence[str]) -> dict[str, Any]:
    if isinstance(argv, (str, bytes, bytearray)):
        raise _ArgumentError("invalid arguments")
    try:
        args = list(argv)
    except TypeError as exc:
        raise _ArgumentError("invalid arguments") from exc

    if not all(type(item) is str for item in args):
        raise _ArgumentError("invalid arguments")

    if args and args[0] == "--id":
        if len(args) < 2:
            raise _ArgumentError("invalid arguments")
        request_id = args[1]
        if not _is_valid_request_id(request_id):
            raise _ArgumentError("invalid arguments")
        forwarded = args[2:]
    else:
        request_id = secrets.token_hex(12)
        forwarded = args

    return {
        "op": "cli",
        "argv": forwarded,
        "id": request_id,
    }


def _encode_request(payload: dict[str, Any]) -> bytes:
    try:
        raw = (
            json.dumps(
                payload,
                allow_nan=False,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
        )
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise _ArgumentError("invalid arguments") from exc

    if len(raw) > MAX_REQUEST_BYTES:
        raise _RequestTooLargeError("request too large")
    return raw


def _reject_non_finite_constant(_token: str) -> Any:
    raise ValueError("non-finite JSON constant")


def _parse_finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON float")
    return value


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _decode_response(line: bytes) -> tuple[int, str, str]:
    try:
        text = line.decode("utf-8")
        data = json.loads(
            text,
            object_pairs_hook=_unique_object_pairs,
            parse_constant=_reject_non_finite_constant,
            parse_float=_parse_finite_float,
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _ProtocolError("invalid response") from exc

    if type(data) is not dict or data.keys() != _RESPONSE_KEYS:
        raise _ProtocolError("invalid response")

    exit_code = data["exit_code"]
    stdout_text = data["stdout"]
    stderr_text = data["stderr"]

    if type(exit_code) is not int or not (0 <= exit_code <= 255):
        raise _ProtocolError("invalid response")
    if type(stdout_text) is not str or type(stderr_text) is not str:
        raise _ProtocolError("invalid response")

    try:
        stdout_text.encode("utf-8")
        stderr_text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _ProtocolError("invalid response") from exc

    return exit_code, stdout_text, stderr_text


def _recv_line(sock: socket.socket, deadline: float, max_bytes: int) -> bytes:
    buf = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out")
        sock.settimeout(remaining)
        to_read = min(READ_CHUNK_BYTES, max_bytes + 1 - len(buf))
        chunk = sock.recv(to_read)
        if not chunk:
            raise _ProtocolError("invalid response")
        start = len(buf)
        buf.extend(chunk)
        newline_index = buf.find(b"\n", start)
        if newline_index != -1:
            if newline_index + 1 > max_bytes:
                raise _ResponseTooLargeError("response too large")
            if newline_index != len(buf) - 1:
                raise _ProtocolError("invalid response")
            # One request per connection. A second frame can arrive in a
            # separate packet, so wait for the sidecar's EOF before printing.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out")
            sock.settimeout(remaining)
            if sock.recv(1):
                raise _ProtocolError("invalid response")
            return bytes(buf[:newline_index])
        if len(buf) >= max_bytes:
            raise _ResponseTooLargeError("response too large")


def _exchange(request_bytes: bytes) -> bytes:
    deadline = time.monotonic() + TIMEOUT_S
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(TIMEOUT_S)
        sock.connect(SOCKET_PATH)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out")
        sock.settimeout(remaining)
        sock.sendall(request_bytes)
        return _recv_line(sock, deadline, MAX_RESPONSE_BYTES)


def _write_error(message: str) -> None:
    try:
        sys.stderr.write(f"labdojo: {message}\n")
        sys.stderr.flush()
    except OSError:
        pass


def main(argv: Sequence[str] | None = None) -> int:
    try:
        raw_argv = sys.argv[1:] if argv is None else argv
        payload = _build_request(raw_argv)
        request_bytes = _encode_request(payload)
        response_line = _exchange(request_bytes)
        exit_code, stdout_text, stderr_text = _decode_response(response_line)
        if stdout_text:
            sys.stdout.write(stdout_text)
            sys.stdout.flush()
        if stderr_text:
            sys.stderr.write(stderr_text)
            sys.stderr.flush()
        return exit_code
    except _ClientError as exc:
        _write_error(exc.public_message)
        return ERROR_EXIT_CODE
    except TimeoutError:
        _write_error("connection timed out")
        return ERROR_EXIT_CODE
    except OSError:
        _write_error("communication error")
        return ERROR_EXIT_CODE
    except KeyboardInterrupt:
        return 130
    except Exception:
        _write_error("client error")
        return ERROR_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main())
