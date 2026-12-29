"""Direct local HTTP client implementing ValidateDriverProtocol.

Uses Python standard-library ``http.client.HTTPConnection`` directly against
``127.0.0.1`` so system proxy environment variables (``HTTP_PROXY``,
``HTTPS_PROXY``, ``ALL_PROXY``) are completely bypassed. Maintains exact
interface and semantic parity with ``PythonValidateDriver``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from http.client import HTTPConnection
import json
from pathlib import Path
import threading
from typing import Any
from urllib.parse import quote, urlsplit

from ..contract import (
    FaultTriggerEvidence,
    OperationError,
    OperationResponse,
    ScenarioSpec,
    TransportKind,
    ValidationEvent,
    WorkcellSpec,
    canonical_json,
)
from ..protocols import ValidateDriverProtocol
from ..scenario import load_scenario_spec
from .http_service import ValidateHTTPServer

RestartHook = Callable[[str], tuple[str, int, dict[str, Any]]]


class HTTPClientError(RuntimeError):
    """Raised when an administrative HTTP request fails unexpectedly."""

    def __init__(self, status: int, message: str, payload: Mapping[str, Any] | None = None) -> None:
        self.status = int(status)
        self.payload = dict(payload or {})
        super().__init__(f"HTTP {status}: {message}")


class HTTPValidateClient(ValidateDriverProtocol):
    """HTTP transport driver matching PythonValidateDriver 1-to-1."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int | None = None,
        base_url: str | None = None,
        session_id: str | None = None,
        auth_token: str | None = None,
        request_timeout_s: float = 10.0,
        server: ValidateHTTPServer | None = None,
        owns_server: bool = False,
        restart_hook: RestartHook | None = None,
        scenario: ScenarioSpec | Mapping[str, Any] | None = None,
        case_id: str | None = None,
        suite_path: Path | str | None = None,
        workcell: WorkcellSpec | Mapping[str, Any] | None = None,
        initial_slots: Mapping[str, str] | None = None,
        seed: int | None = None,
        run_id: str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._server = server
        self._owns_server = bool(owns_server)
        self._restart_hook = restart_hook
        self._request_timeout_s = float(request_timeout_s)

        if server is not None:
            if not server.running:
                server.start()
            resolved_host = server.host
            resolved_port = server.port
            if auth_token is None:
                auth_token = server.config.auth_token
        elif base_url is not None:
            parsed = urlsplit(base_url)
            if parsed.scheme != "http" or parsed.username is not None or parsed.hostname is None:
                raise ValueError("Validate requires a loopback HTTP URL without credentials")
            resolved_host = parsed.hostname
            resolved_port = parsed.port if parsed.port is not None else 80
        else:
            if port is None:
                raise ValueError("HTTPValidateClient requires server, base_url, or explicit port")
            resolved_host = host
            resolved_port = int(port)

        self._host = str(resolved_host)
        self._port = int(resolved_port)
        self._auth_token = auth_token
        self._last_http_status: int | None = None
        self._closed = False
        self._read_state_customer_op = "get_state"
        self._read_state_device_param = "equipment_id"

        if session_id is not None and scenario is None and case_id is None and workcell is None and initial_slots is None:
            self._session_id = str(session_id)
            self._sync_read_state_meta()
        else:
            create_payload: dict[str, Any] = {}
            if session_id is not None:
                create_payload["session_id"] = str(session_id)
            if isinstance(scenario, ScenarioSpec):
                create_payload["scenario"] = scenario.to_dict()
            elif isinstance(scenario, Mapping):
                create_payload["scenario"] = dict(scenario)
            if case_id is not None:
                create_payload["case_id"] = str(case_id)
            if suite_path is not None and case_id is not None and not create_payload.get("scenario"):
                # Resolve client files locally. HTTP never accepts a path on the server.
                create_payload["scenario"] = load_scenario_spec(case_id, suite_path=suite_path).to_dict()
            if isinstance(workcell, WorkcellSpec):
                create_payload["workcell"] = workcell.to_dict()
            elif isinstance(workcell, Mapping):
                create_payload["workcell"] = dict(workcell)
            if initial_slots is not None:
                create_payload["initial_slots"] = dict(initial_slots)
            if seed is not None:
                create_payload["seed"] = int(seed)
            if run_id is not None:
                create_payload["run_id"] = str(run_id)

            status, data = self._request_json("POST", "/v1/sessions", create_payload)
            if status not in (200, 201):
                raise HTTPClientError(status, f"Failed to create session: {data}", data)
            self._session_id = str(data["session_id"])
            if data.get("read_state_customer_op"):
                self._read_state_customer_op = str(data["read_state_customer_op"])
            if data.get("read_state_device_param"):
                self._read_state_device_param = str(data["read_state_device_param"])

    @classmethod
    def connect_server(
        cls,
        server: ValidateHTTPServer,
        *,
        scenario: ScenarioSpec | Mapping[str, Any] | None = None,
        case_id: str | None = None,
        suite_path: Path | str | None = None,
        workcell: WorkcellSpec | Mapping[str, Any] | None = None,
        initial_slots: Mapping[str, str] | None = None,
        seed: int | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        owns_server: bool = False,
        restart_hook: RestartHook | None = None,
    ) -> HTTPValidateClient:
        """Convenience constructor connecting directly to a local ValidateHTTPServer."""
        return cls(
            server=server,
            owns_server=owns_server,
            restart_hook=restart_hook,
            scenario=scenario,
            case_id=case_id,
            suite_path=suite_path,
            workcell=workcell,
            initial_slots=initial_slots,
            seed=seed,
            session_id=session_id,
            run_id=run_id,
            request_timeout_s=server.config.request_timeout_s,
        )

    def __enter__(self) -> HTTPValidateClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ properties

    @property
    def transport(self) -> TransportKind:
        return "http"

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def host(self) -> str:
        with self._lock:
            return self._host

    @property
    def port(self) -> int:
        with self._lock:
            return self._port

    @property
    def base_url(self) -> str:
        with self._lock:
            return f"http://{self._host}:{self._port}"

    @property
    def server(self) -> ValidateHTTPServer | None:
        with self._lock:
            return self._server

    @property
    def last_http_status(self) -> int | None:
        with self._lock:
            return self._last_http_status

    # ------------------------------------------------------------------ HTTP transport

    def _request_json(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        with self._lock:
            host = self._host
            port = self._port
            auth_token = self._auth_token
            timeout_s = self._request_timeout_s

        headers: dict[str, str] = {
            "Accept": "application/json",
            "Connection": "close",
        }
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"

        encoded_body: bytes | None = None
        if body is not None:
            encoded_body = canonical_json(body).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
            headers["Content-Length"] = str(len(encoded_body))

        if host not in ("127.0.0.1", "localhost"):
            raise ValueError("Validate HTTP is loopback only (127.0.0.1 or localhost)")
        conn = HTTPConnection("127.0.0.1", port, timeout=timeout_s)
        try:
            conn.request(method, path, body=encoded_body, headers=headers)
            resp = conn.getresponse()
            status = int(resp.status)
            raw = resp.read()
        finally:
            conn.close()

        with self._lock:
            self._last_http_status = status

        if not raw:
            return status, {}
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise HTTPClientError(status, f"Expected JSON object from {method} {path}, got {type(parsed).__name__}")
        return status, parsed

    def _sync_read_state_meta(self) -> None:
        try:
            meta = self.session_metadata()
            if meta.get("read_state_customer_op"):
                self._read_state_customer_op = str(meta["read_state_customer_op"])
            if meta.get("read_state_device_param"):
                self._read_state_device_param = str(meta["read_state_device_param"])
        except Exception:
            pass

    def _parse_operation_response(self, status: int, data: Mapping[str, Any], *, fallback_op: str) -> OperationResponse:
        if "operation" in data and "operation_id" in data and "attempt_id" in data and "session_id" in data:
            return OperationResponse.from_dict(dict(data))
        err_raw = data.get("error")
        err = (
            OperationError.from_dict(err_raw)
            if isinstance(err_raw, dict)
            else OperationError(
                code="INTERNAL_ERROR",
                message=f"Unexpected HTTP {status} response for {fallback_op}",
                http_status=status,
            )
        )
        return OperationResponse(
            ok=False,
            operation=fallback_op,
            operation_id="op-http-error",
            attempt_id="att-http-error",
            session_id=self._session_id,
            error=err,
            transport_delivered=True,
        )

    # ------------------------------------------------------------------ ValidateDriverProtocol

    def health(self) -> dict[str, Any]:
        status, data = self._request_json("GET", "/health")
        if status != 200:
            raise HTTPClientError(status, f"Health check failed: {data}", data)
        return data

    def call(
        self,
        customer_op: str,
        customer_payload: Mapping[str, Any] | None = None,
        *,
        client_request_id: str | None = None,
        async_mode: bool | None = None,
        timeout_s: float | None = None,
        callback_url: str | None = None,
    ) -> OperationResponse:
        envelope: dict[str, Any] = {"payload": dict(customer_payload or {})}
        if client_request_id is not None:
            envelope["client_request_id"] = str(client_request_id)
        if async_mode is not None:
            envelope["async_mode"] = bool(async_mode)
        if timeout_s is not None:
            envelope["timeout_s"] = float(timeout_s)
        if callback_url is not None:
            envelope["callback_url"] = str(callback_url)

        sid_q = quote(self._session_id, safe="")
        op_q = quote(str(customer_op), safe="")
        status, data = self._request_json("POST", f"/v1/sessions/{sid_q}/ops/{op_q}", envelope)
        return self._parse_operation_response(status, data, fallback_op=customer_op)

    def query_job(self, job_id: str) -> OperationResponse:
        sid_q = quote(self._session_id, safe="")
        jid_q = quote(str(job_id), safe="")
        status, data = self._request_json("GET", f"/v1/sessions/{sid_q}/jobs/{jid_q}")
        return self._parse_operation_response(status, data, fallback_op="query_job")

    def list_jobs(self) -> list[dict[str, Any]]:
        sid_q = quote(self._session_id, safe="")
        status, data = self._request_json("GET", f"/v1/sessions/{sid_q}/jobs")
        if status != 200:
            raise HTTPClientError(status, f"list_jobs failed: {data}", data)
        return list(data.get("jobs", ()))

    def cancel_job(self, job_id: str) -> OperationResponse:
        sid_q = quote(self._session_id, safe="")
        jid_q = quote(str(job_id), safe="")
        status, data = self._request_json("POST", f"/v1/sessions/{sid_q}/jobs/{jid_q}/cancel", {})
        return self._parse_operation_response(status, data, fallback_op="cancel_job")

    def confirm_receipt(self, operation_id: str) -> OperationResponse:
        sid_q = quote(self._session_id, safe="")
        op_q = quote(str(operation_id), safe="")
        status, data = self._request_json("POST", f"/v1/sessions/{sid_q}/operations/{op_q}/confirm", {})
        return self._parse_operation_response(status, data, fallback_op="confirm_receipt")

    def read_state(self, customer_device: str | None = None) -> OperationResponse:
        payload: dict[str, Any] = {}
        if customer_device is not None:
            payload[self._read_state_device_param] = customer_device
        return self.call(self._read_state_customer_op, payload)

    def advance_time(self, duration_s: float) -> OperationResponse:
        sid_q = quote(self._session_id, safe="")
        status, data = self._request_json(
            "POST",
            f"/v1/sessions/{sid_q}/time/advance",
            {"duration_s": float(duration_s)},
        )
        return self._parse_operation_response(status, data, fallback_op="advance_time")

    def disconnect(self) -> None:
        sid_q = quote(self._session_id, safe="")
        status, data = self._request_json("POST", f"/v1/sessions/{sid_q}/disconnect", {})
        if status != 200:
            raise HTTPClientError(status, f"disconnect failed: {data}", data)

    def reconnect(self) -> None:
        sid_q = quote(self._session_id, safe="")
        status, data = self._request_json("POST", f"/v1/sessions/{sid_q}/reconnect", {})
        if status != 200:
            raise HTTPClientError(status, f"reconnect failed: {data}", data)

    def _attach_server(self, server: ValidateHTTPServer | None) -> None:
        if server is None:
            raise RuntimeError("Cannot reattach without a running Validate server")
        with self._lock:
            self._server = server
            self._host = server.host
            self._port = server.port

    def trigger_service_restart(self) -> dict[str, Any]:
        """Restart the backing ValidateHTTPServer (or invoke restart_hook) and switch to the new instance."""
        with self._lock:
            hook = self._restart_hook
            server = self._server

        if hook is not None:
            new_host, new_port, recovery = hook(self._session_id)
            with self._lock:
                self._host = str(new_host)
                self._port = int(new_port)
            return dict(recovery)

        if server is not None:
            active_sids = list(server.engine.list_session_ids())
            if self._session_id not in active_sids:
                active_sids.append(self._session_id)
            new_server, recoveries = server.restart(active_sids)
            self._attach_server(new_server)
            return dict(recoveries[self._session_id])

        sid_q = quote(self._session_id, safe="")
        status, data = self._request_json("POST", f"/v1/sessions/{sid_q}/restart", {})
        if status != 200:
            raise HTTPClientError(status, f"restart failed: {data}", data)
        return data

    def drain_notifications(self) -> list[dict[str, Any]]:
        sid_q = quote(self._session_id, safe="")
        status, data = self._request_json("GET", f"/v1/sessions/{sid_q}/notifications?drain=true")
        if status != 200:
            raise HTTPClientError(status, f"drain_notifications failed: {data}", data)
        return [dict(item) for item in data.get("notifications", ())]

    def public_snapshot(self) -> dict[str, Any]:
        sid_q = quote(self._session_id, safe="")
        status, data = self._request_json("GET", f"/v1/sessions/{sid_q}/state")
        if status != 200:
            raise HTTPClientError(status, f"public_snapshot failed: {data}", data)
        return dict(data.get("snapshot", {}))

    def fault_evidence(self) -> tuple[FaultTriggerEvidence, ...]:
        sid_q = quote(self._session_id, safe="")
        status, data = self._request_json("GET", f"/v1/sessions/{sid_q}/faults")
        if status != 200:
            raise HTTPClientError(status, f"fault_evidence failed: {data}", data)
        return tuple(
            FaultTriggerEvidence.from_dict(dict(item))
            for item in data.get("fault_evidence", ())
        )

    def events(self) -> tuple[ValidationEvent, ...]:
        sid_q = quote(self._session_id, safe="")
        status, data = self._request_json("GET", f"/v1/sessions/{sid_q}/events")
        if status != 200:
            raise HTTPClientError(status, f"events failed: {data}", data)
        return tuple(
            ValidationEvent.from_dict(dict(item))
            for item in data.get("events", ())
        )

    def session_metadata(self) -> dict[str, Any]:
        sid_q = quote(self._session_id, safe="")
        status, data = self._request_json("GET", f"/v1/sessions/{sid_q}/state")
        if status != 200:
            raise HTTPClientError(status, f"session_metadata failed: {data}", data)
        return dict(data.get("metadata", {}))

    def export_native_action_log(self, path: Path | str) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        sid_q = quote(self._session_id, safe="")
        status, data = self._request_json("POST", f"/v1/sessions/{sid_q}/export-native-log", {})
        if status != 200:
            raise HTTPClientError(status, f"export_native_action_log failed: {data}", data)
        content = str(data.get("content", ""))
        target.write_text(content, encoding="utf-8")
        return target

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            server = self._server
            owns_server = self._owns_server

        try:
            sid_q = quote(self._session_id, safe="")
            self._request_json("DELETE", f"/v1/sessions/{sid_q}")
        except Exception:
            pass
        finally:
            if owns_server and server is not None:
                server.stop()


__all__ = [
    "HTTPClientError",
    "HTTPValidateClient",
    "RestartHook",
]
