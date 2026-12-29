"""Local REST virtual-device HTTP service for LabDojo Validate.

Built purely on Python's standard-library ``ThreadingHTTPServer`` and delegating
every operation to the exact same ``ValidateRuntimeEngine`` used by
``PythonValidateDriver`` so Python and HTTP transports maintain identical state
and semantics.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
from pathlib import Path
import tempfile
import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from ..contract import OperationResponse, canonical_json
from ..jobs import WebhookSender
from .base import BaseCustomerAdapter
from .customer_view import customer_notification
from .python_driver import ValidateRuntimeEngine
from .server_config import ServerConfig

_ENVELOPE_KEYS: frozenset[str] = frozenset(
    {
        "payload",
        "client_request_id",
        "async_mode",
        "timeout_s",
        "callback_url",
    }
)
MAX_REQUEST_BODY_BYTES: int = 1024 * 1024
_AUTH_ERROR_MESSAGE = "Missing or invalid authentication token"


def _header_values(headers: Any, name: str) -> list[Any]:
    if headers is None:
        return []
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        values = get_all(name)
        return list(values) if values is not None else []
    target = name.lower()
    if isinstance(headers, Mapping):
        return [val for key, val in headers.items() if isinstance(key, str) and key.lower() == target]
    return []


def _is_valid_ascii_header_value(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    return all(0x20 <= ord(ch) <= 0x7E for ch in value)


def _constant_time_header_equals(candidate: Any, expected: str) -> bool:
    if not _is_valid_ascii_header_value(candidate):
        return False
    if not isinstance(expected, str) or not expected:
        return False
    try:
        candidate_bytes = candidate.encode("ascii")
        expected_bytes = expected.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(candidate_bytes, expected_bytes)


def _parse_content_length(
    headers: Any,
    *,
    max_bytes: int = MAX_REQUEST_BODY_BYTES,
) -> tuple[int | None, tuple[int, str, str, dict[str, Any]] | None]:
    if _header_values(headers, "Transfer-Encoding"):
        return None, (400, "INVALID_ARGUMENT", "Transfer-Encoding is not supported", {})

    raw_values = _header_values(headers, "Content-Length")
    if not raw_values:
        return 0, None
    if len(raw_values) > 1:
        return None, (400, "INVALID_ARGUMENT", "Duplicate Content-Length header", {})

    raw_len = raw_values[0]
    if not isinstance(raw_len, str):
        return None, (400, "INVALID_ARGUMENT", "Invalid Content-Length header", {})
    trimmed = raw_len.strip(" \t")
    if not trimmed or not trimmed.isascii() or not trimmed.isdigit():
        return None, (400, "INVALID_ARGUMENT", "Invalid Content-Length header", {})

    significant = trimmed.lstrip("0")
    if not significant:
        return 0, None
    if len(significant) > len(str(max_bytes)):
        return None, (
            413,
            "PAYLOAD_TOO_LARGE",
            "Request body exceeds maximum allowed size",
            {"max_bytes": max_bytes},
        )
    length = int(significant)
    if length > max_bytes:
        return None, (
            413,
            "PAYLOAD_TOO_LARGE",
            "Request body exceeds maximum allowed size",
            {"max_bytes": max_bytes},
        )
    return length, None


class _ValidateThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        owner: ValidateHTTPServer,
    ) -> None:
        self.owner = owner
        super().__init__(server_address, handler_cls)


def _response_http_status(resp: OperationResponse) -> int:
    if isinstance(resp.customer_payload, Mapping):
        raw_status = resp.customer_payload.get("http_status")
        if isinstance(raw_status, int) and 100 <= raw_status <= 599:
            return raw_status
    if resp.ok:
        if resp.operation == "submit_job" and resp.job_id is not None and not resp.lifecycle.action_completed:
            return 202
        return 200
    if resp.error is not None:
        return int(resp.error.http_status)
    return 500


def _parse_bool_param(values: list[str] | None, *, default: bool) -> bool:
    if not values:
        return default
    raw = values[0].strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


class _ValidateHTTPRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Suppress noisy stderr access logs during test and CI runs.
        _ = (format, args)

    @property
    def _owner(self) -> ValidateHTTPServer:
        srv = self.server
        assert isinstance(srv, _ValidateThreadingHTTPServer)
        return srv.owner

    @property
    def _engine(self) -> ValidateRuntimeEngine:
        return self._owner.engine

    def _send_json(self, status_code: int, payload: Mapping[str, Any]) -> None:
        body = canonical_json(payload).encode("utf-8")
        self.close_connection = True
        self.send_response(int(status_code))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self._send_json(
            status_code,
            {
                "ok": False,
                "error": {
                    "code": code,
                    "message": message,
                    "http_status": int(status_code),
                    "details": dict(details or {}),
                },
            },
        )

    def _check_auth(self) -> bool:
        expected = self._owner.config.auth_token
        if not expected:
            return True
        auth_values = _header_values(self.headers, "Authorization")
        token_values = _header_values(self.headers, "X-Auth-Token")
        if len(auth_values) > 1 or len(token_values) > 1:
            self._send_error_json(401, "UNAUTHORIZED", _AUTH_ERROR_MESSAGE)
            return False
        if not auth_values and not token_values:
            self._send_error_json(401, "UNAUTHORIZED", _AUTH_ERROR_MESSAGE)
            return False
        auth_ok = True
        if auth_values:
            auth_ok = _constant_time_header_equals(auth_values[0], f"Bearer {expected}")
        token_ok = True
        if token_values:
            token_ok = _constant_time_header_equals(token_values[0], expected)
        if auth_ok and token_ok:
            return True
        self._send_error_json(401, "UNAUTHORIZED", _AUTH_ERROR_MESSAGE)
        return False

    def _read_json_body(self) -> dict[str, Any] | None:
        length, err = _parse_content_length(self.headers, max_bytes=MAX_REQUEST_BODY_BYTES)
        if err is not None:
            status_code, code, message, details = err
            self._send_error_json(status_code, code, message, details=details)
            return None
        assert length is not None
        if length == 0:
            return {}

        chunks: list[bytes] = []
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw_bytes = b"".join(chunks)
        if len(raw_bytes) != length:
            self._send_error_json(400, "INVALID_ARGUMENT", "Truncated request body")
            return None
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_error_json(400, "INVALID_ARGUMENT", f"Malformed JSON request body: {exc}")
            return None
        if not isinstance(parsed, dict):
            self._send_error_json(400, "INVALID_ARGUMENT", "JSON request body must be an object")
            return None
        return parsed

    def _split_route(self) -> tuple[list[str], dict[str, list[str]]]:
        parsed = urlsplit(self.path)
        segments = [unquote(seg) for seg in parsed.path.split("/") if seg]
        query = parse_qs(parsed.query, keep_blank_values=False)
        return segments, query

    def _handle_exception(self, exc: Exception) -> None:
        if isinstance(exc, KeyError):
            self._send_error_json(404, "SESSION_NOT_FOUND", str(exc).strip("'\""))
            return
        if isinstance(exc, ValueError):
            self._send_error_json(400, "INVALID_ARGUMENT", str(exc))
            return
        self._send_error_json(500, "INTERNAL_ERROR", f"{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ GET

    def do_GET(self) -> None:  # noqa: N802
        segments, query = self._split_route()
        try:
            if not self._check_auth():
                return
            if segments == ["health"]:
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "status": "ok",
                        "host": self._owner.host,
                        "port": self._owner.port,
                        "adapter_name": self._engine.adapter.adapter_name,
                        "idempotency_mode": self._engine.adapter.config.idempotency.mode,
                        "time_mode": self._owner.config.time_mode,
                        "active_sessions": list(self._engine.list_session_ids()),
                        "server_generation": self._owner.generation,
                    },
                )
                return

            if len(segments) == 4 and segments[0] == "v1" and segments[1] == "sessions":
                session_id = segments[2]
                sub = segments[3]
                if sub == "state":
                    snap = self._engine.public_snapshot(session_id)
                    meta = self._engine.session_metadata(session_id)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "session_id": session_id,
                            "snapshot": snap,
                            "metadata": meta,
                        },
                    )
                    return
                if sub == "events":
                    events = self._engine.events(session_id)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "session_id": session_id,
                            "events": [ev.to_dict() for ev in events],
                            "event_count": len(events),
                        },
                    )
                    return
                if sub == "faults":
                    evidence = self._engine.fault_evidence(session_id)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "session_id": session_id,
                            "fault_evidence": [fe.to_dict() for fe in evidence],
                        },
                    )
                    return
                if sub == "notifications":
                    drain = _parse_bool_param(query.get("drain"), default=True)
                    notes = self._engine.drain_notifications(session_id, drain=drain)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "session_id": session_id,
                            "notifications": [customer_notification(note) for note in notes],
                        },
                    )
                    return
                if sub == "jobs":
                    jobs = self._engine.list_jobs(session_id)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "session_id": session_id,
                            "jobs": [j.to_dict() for j in jobs],
                        },
                    )
                    return

            if (
                len(segments) == 5
                and segments[0] == "v1"
                and segments[1] == "sessions"
                and segments[3] == "jobs"
            ):
                session_id = segments[2]
                job_id = segments[4]
                resp = self._engine.query_job(session_id, job_id, transport="http")
                resp = self._engine.customer_response(session_id, resp)
                self._send_json(_response_http_status(resp), resp.to_dict())
                return

            self._send_error_json(404, "NOT_FOUND", f"Unknown GET route: {self.path}")
        except Exception as exc:  # noqa: BLE001
            self._handle_exception(exc)

    # ------------------------------------------------------------------ POST

    def do_POST(self) -> None:  # noqa: N802
        segments, _query = self._split_route()
        try:
            if not self._check_auth():
                return
            body = self._read_json_body()
            if body is None:
                return

            # POST /v1/sessions
            if segments == ["v1", "sessions"]:
                if body.get("recover") is True and body.get("session_id"):
                    rec = self._engine.recover_session(str(body["session_id"]), transport="http")
                    meta = self._engine.session_metadata(str(body["session_id"]))
                    self._send_json(200, {"ok": True, **meta, "recovery": rec})
                    return
                if "suite_path" in body:
                    self._send_error_json(400, "INVALID_ARGUMENT", "Supply an inline scenario instead of a file path")
                    return
                meta = self._engine.create_session(
                    scenario=body.get("scenario"),
                    case_id=body.get("case_id"),
                    workcell=body.get("workcell"),
                    session_id=body.get("session_id"),
                    initial_slots=body.get("initial_slots"),
                    seed=body.get("seed"),
                    run_id=body.get("run_id"),
                    transport="http",
                )
                self._send_json(201, {"ok": True, **meta})
                return

            # POST /v1/sessions/{session_id}/ops/{customer_op}
            if (
                len(segments) == 5
                and segments[0] == "v1"
                and segments[1] == "sessions"
                and segments[3] == "ops"
            ):
                session_id = segments[2]
                customer_op = segments[4]

                if isinstance(body.get("payload"), dict) and set(body.keys()).issubset(_ENVELOPE_KEYS):
                    customer_payload = dict(body["payload"])
                    client_request_id = body.get("client_request_id")
                    async_mode = body.get("async_mode")
                    timeout_s = body.get("timeout_s")
                    callback_url = body.get("callback_url")
                else:
                    customer_payload = dict(body)
                    client_request_id = body.get("client_request_id")
                    async_mode = body.get("async_mode")
                    timeout_s = body.get("timeout_s")
                    callback_url = body.get("callback_url")

                # Allow optional header overrides.
                if client_request_id is None and self.headers.get("X-Client-Request-Id"):
                    client_request_id = self.headers.get("X-Client-Request-Id")
                if async_mode is None and self.headers.get("X-Async-Mode"):
                    async_mode = self.headers.get("X-Async-Mode", "").strip().lower() in ("1", "true", "yes")
                if timeout_s is None and self.headers.get("X-Timeout-S"):
                    timeout_s = float(self.headers["X-Timeout-S"])
                if callback_url is None and self.headers.get("X-Callback-Url"):
                    callback_url = self.headers.get("X-Callback-Url")

                resp = self._engine.execute_customer_op(
                    session_id,
                    customer_op,
                    customer_payload,
                    client_request_id=(str(client_request_id) if client_request_id is not None else None),
                    async_mode=(bool(async_mode) if async_mode is not None else None),
                    timeout_s=(float(timeout_s) if timeout_s is not None else None),
                    callback_url=(str(callback_url) if callback_url is not None else None),
                    transport="http",
                )
                resp = self._engine.customer_response(session_id, resp)
                self._send_json(_response_http_status(resp), resp.to_dict())
                return

            # POST /v1/sessions/{session_id}/jobs/{job_id}/cancel
            if (
                len(segments) == 6
                and segments[0] == "v1"
                and segments[1] == "sessions"
                and segments[3] == "jobs"
                and segments[5] == "cancel"
            ):
                session_id = segments[2]
                job_id = segments[4]
                resp = self._engine.cancel_job(session_id, job_id, transport="http")
                resp = self._engine.customer_response(session_id, resp)
                self._send_json(_response_http_status(resp), resp.to_dict())
                return

            # POST /v1/sessions/{session_id}/operations/{operation_id}/confirm
            if (
                len(segments) == 6
                and segments[0] == "v1"
                and segments[1] == "sessions"
                and segments[3] == "operations"
                and segments[5] == "confirm"
            ):
                session_id = segments[2]
                operation_id = segments[4]
                resp = self._engine.confirm_receipt(session_id, operation_id, transport="http")
                resp = self._engine.customer_response(session_id, resp)
                self._send_json(_response_http_status(resp), resp.to_dict())
                return

            # POST /v1/sessions/{session_id}/time/advance
            if (
                len(segments) == 5
                and segments[0] == "v1"
                and segments[1] == "sessions"
                and segments[3] == "time"
                and segments[4] == "advance"
            ):
                session_id = segments[2]
                if "duration_s" in body:
                    duration_s = float(body["duration_s"])
                elif "duration_ms" in body:
                    duration_s = float(body["duration_ms"]) / 1000.0
                else:
                    self._send_error_json(400, "INVALID_ARGUMENT", "advance requires 'duration_s' or 'duration_ms'")
                    return
                resp = self._engine.advance_time(session_id, duration_s, transport="http")
                resp = self._engine.customer_response(session_id, resp)
                self._send_json(_response_http_status(resp), resp.to_dict())
                return

            # POST /v1/sessions/{session_id}/disconnect
            if (
                len(segments) == 4
                and segments[0] == "v1"
                and segments[1] == "sessions"
                and segments[3] == "disconnect"
            ):
                session_id = segments[2]
                res = self._engine.disconnect(session_id, transport="http")
                self._send_json(200, {"ok": True, **res})
                return

            # POST /v1/sessions/{session_id}/reconnect
            if (
                len(segments) == 4
                and segments[0] == "v1"
                and segments[1] == "sessions"
                and segments[3] == "reconnect"
            ):
                session_id = segments[2]
                res = self._engine.reconnect(session_id, transport="http")
                res["undelivered_notifications"] = [
                    customer_notification(note) for note in res["undelivered_notifications"]
                ]
                self._send_json(200, {"ok": True, **res})
                return

            # POST /v1/sessions/{session_id}/export-native-log
            if (
                len(segments) == 4
                and segments[0] == "v1"
                and segments[1] == "sessions"
                and segments[3] == "export-native-log"
            ):
                session_id = segments[2]
                if "path" in body:
                    self._send_error_json(400, "INVALID_ARGUMENT", "Save the returned content on the client")
                    return
                with tempfile.TemporaryDirectory(prefix="validate_log_") as tmp:
                    out_path = self._engine.export_native_action_log(session_id, Path(tmp) / "native.jsonl")
                    content = out_path.read_text(encoding="utf-8")
                self._send_json(200, {"ok": True, "session_id": session_id, "content": content})
                return

            # POST /v1/sessions/{session_id}/restart
            if (
                len(segments) == 4
                and segments[0] == "v1"
                and segments[1] == "sessions"
                and segments[3] == "restart"
            ):
                session_id = segments[2]
                res = self._engine.restart_session(session_id, transport="http")
                self._send_json(200, {"ok": True, **res})
                return

            self._send_error_json(404, "NOT_FOUND", f"Unknown POST route: {self.path}")
        except Exception as exc:  # noqa: BLE001
            self._handle_exception(exc)

    # ------------------------------------------------------------------ DELETE

    def do_DELETE(self) -> None:  # noqa: N802
        segments, _query = self._split_route()
        try:
            if not self._check_auth():
                return
            if len(segments) == 3 and segments[0] == "v1" and segments[1] == "sessions":
                session_id = segments[2]
                if not self._engine.has_session(session_id):
                    self._send_error_json(404, "SESSION_NOT_FOUND", f"Unknown session_id: {session_id!r}")
                    return
                self._engine.close_session(session_id)
                self._send_json(200, {"ok": True, "session_id": session_id, "closed": True})
                return
            self._send_error_json(404, "NOT_FOUND", f"Unknown DELETE route: {self.path}")
        except Exception as exc:  # noqa: BLE001
            self._handle_exception(exc)


class ValidateHTTPServer:
    """Local REST virtual-device server backed by ValidateRuntimeEngine."""

    def __init__(
        self,
        config: ServerConfig | None = None,
        *,
        adapter: BaseCustomerAdapter | None = None,
        webhook_sender: WebhookSender | None = None,
        generation: int = 1,
        _owned_temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        base_config = config or ServerConfig()
        self._owned_temp_dir: tempfile.TemporaryDirectory[str] | None = _owned_temp_dir
        if base_config.state_dir is None:
            if self._owned_temp_dir is None:
                self._owned_temp_dir = tempfile.TemporaryDirectory(prefix="labdojo_validate_http_")
            effective_config = replace(base_config, state_dir=self._owned_temp_dir.name)
        else:
            effective_config = base_config

        self._config = effective_config
        self._adapter_override = adapter
        self._webhook_sender = webhook_sender
        self._generation = int(generation)
        self._engine = ValidateRuntimeEngine(
            self._config,
            adapter=adapter,
            webhook_sender=webhook_sender,
            cleanup_temp_state=False,
        )
        self._lock = threading.RLock()
        self._httpd: _ValidateThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._bound_host: str = self._config.host
        self._bound_port: int = self._config.port
        self._running = False
        self._stopped = False

    def __enter__(self) -> ValidateHTTPServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    @property
    def config(self) -> ServerConfig:
        return self._config

    @property
    def engine(self) -> ValidateRuntimeEngine:
        return self._engine

    @property
    def state_dir(self) -> Path:
        return self._engine.state_dir

    @property
    def host(self) -> str:
        return self._bound_host

    @property
    def port(self) -> int:
        return self._bound_port

    @property
    def base_url(self) -> str:
        return f"http://{self._bound_host}:{self._bound_port}"

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def generation(self) -> int:
        return self._generation

    def start(self) -> ValidateHTTPServer:
        """Bind socket and start serving HTTP requests in a background daemon thread."""
        with self._lock:
            if self._running:
                return self
            if self._stopped or self._engine.closed:
                raise RuntimeError("Cannot restart a stopped ValidateHTTPServer in place; use restart()")

            try:
                httpd = _ValidateThreadingHTTPServer(
                    (self._config.host, self._config.port),
                    _ValidateHTTPRequestHandler,
                    owner=self,
                )
            except OSError:
                self.stop()
                raise
            sock_host, sock_port = httpd.server_address[:2]
            self._httpd = httpd
            self._bound_host = str(sock_host)
            self._bound_port = int(sock_port)
            self._running = True

            thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.05},
                name=f"labdojo-validate-http-{self._bound_port}",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return self

    def stop(self, *, cleanup_temp_state: bool = True) -> None:
        """Gracefully shut down HTTP server, release port, and close engine & sessions."""
        with self._lock:
            httpd = self._httpd
            thread = self._thread
            self._httpd = None
            self._thread = None
            self._running = False
            self._stopped = True

        if httpd is not None:
            try:
                httpd.shutdown()
            finally:
                httpd.server_close()

        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)

        if not self._engine.closed:
            self._engine.close()

        if cleanup_temp_state and self._owned_temp_dir is not None:
            self._owned_temp_dir.cleanup()
            self._owned_temp_dir = None

    def restart(
        self,
        session_ids: Sequence[str] | None = None,
        *,
        reuse_port: bool = False,
    ) -> tuple[ValidateHTTPServer, dict[str, dict[str, Any]]]:
        """Real service restart: tear down old HTTP server & engine, launch a brand-new
        ValidateHTTPServer on the same state_dir, and recover sessions from SQLite.
        """
        with self._lock:
            if session_ids is None:
                target_sessions = list(self._engine.list_session_ids())
            else:
                target_sessions = [str(sid) for sid in session_ids]
            preserved_temp_dir = self._owned_temp_dir
            self._owned_temp_dir = None
            state_dir_str = str(self._engine.state_dir)
            next_port = self._bound_port if reuse_port else self._config.port
            next_config = replace(self._config, state_dir=state_dir_str, port=next_port)
            adapter_override = self._adapter_override
            webhook_sender = self._webhook_sender
            next_gen = self._generation + 1

        # Completely stop old server, close listening socket, and dispose of all in-memory state.
        self.stop(cleanup_temp_state=False)

        # Boot a brand-new ValidateHTTPServer instance on the persisted state_dir.
        new_server = ValidateHTTPServer(
            next_config,
            adapter=adapter_override,
            webhook_sender=webhook_sender,
            generation=next_gen,
            _owned_temp_dir=preserved_temp_dir,
        )
        new_server.start()

        recoveries: dict[str, dict[str, Any]] = {}
        try:
            for sid in target_sessions:
                recoveries[sid] = new_server.engine.recover_session(sid, transport="http")
        except Exception:
            new_server.stop(cleanup_temp_state=True)
            raise

        return new_server, recoveries


__all__ = [
    "MAX_REQUEST_BODY_BYTES",
    "ValidateHTTPServer",
]
