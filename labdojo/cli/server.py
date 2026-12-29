"""阶段 1 会话服务：单进程持有单个 Session，经 0600 Unix socket 提供公开命令。

评估方能力（真值、评分与完整动作日志）不经过 socket，仅通过进程内 Python 接口
Service.evaluator_log() 获取。
"""

from __future__ import annotations

import argparse
import errno
from collections.abc import Callable
import json
import os
from pathlib import Path
import secrets
import signal
import socketserver
import sys
import threading
from time import monotonic

from labdojo.labworld import CONNECTED_LAYOUT_ID, named_commands
from labdojo.labworld.transport import MODES as TRANSPORT_MODES, NAMED_VERSION

from .core import Core
from .receipt import (
    EXIT_COMMUNICATION_ERROR,
    EXIT_UNSUPPORTED_ACTION,
    EXIT_VALIDATION_ERROR,
    canonical_json,
)
from . import session as session_config
from .session import DEFAULT_SCENARIO, Session
from .unified_world import UnifiedWorldConfigError


DEFAULT_CALLER_ID = "agent"
SOCKET_MODE = 0o600
TOKEN_FILE_MODE = 0o600
MAX_LINE_BYTES = 16 * 1024 * 1024
DELIVERY_ACK_TIMEOUT_S = 5.0
MAX_DELIVERY_ACK_BYTES = 256
ALLOWED_REQUEST_KEYS = frozenset(("token", "argv", "files", "interface", "confirm_delivery"))
RESERVED_ADMIN_COMMANDS = frozenset(("admin", "evaluator", "evaluator_log", "new_session", "reset_session"))


def _error_response(exit_code: int, *, error_class: str, error_id: str, message: str, fix: str | None = None) -> dict:
    payload = {
        "ok": False,
        "error": {
            "class": error_class,
            "error_id": error_id,
            "parameter": None,
            "fix": fix,
            "message": message,
        },
    }
    return {"receipt": payload, "exit_code": exit_code}


def _response(receipt):
    return {"receipt": receipt.to_dict(), "exit_code": receipt.exit_code}


def _unlink_owned(path: Path, created: os.stat_result | None) -> None:
    """Never remove a different endpoint that has taken over the same path."""
    if created is None:
        return
    try:
        current = path.lstat()
        if os.path.samestat(created, current) and current.st_ctime_ns == created.st_ctime_ns:
            path.unlink()
    except FileNotFoundError:
        pass


def _write_token_file(path: Path, token: str) -> os.stat_result:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Reserve the credential before advertising the socket. A live pair, a
    # symlink or a token file left by somebody else must never be truncated.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, TOKEN_FILE_MODE)
    try:
        os.fchmod(fd, TOKEN_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as handle:
            handle.write(token + "\n")
        return os.fstat(fd)
    except BaseException:
        _unlink_owned(path, os.fstat(fd))
        raise
    finally:
        os.close(fd)


class _UnixSessionServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, socket_path: str, service: Service):
        self.service = service
        super().__init__(socket_path, _SessionRequestHandler, bind_and_activate=False)
        self.created = None
        try:
            self.server_bind()
            self.server_activate()
        except BaseException:
            self.server_close()
            _unlink_owned(Path(socket_path), self.created)
            raise

    def server_bind(self) -> None:
        path = Path(self.server_address)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Rely on the kernel's exclusive bind, including concurrent launches.
        old_umask = os.umask(0o177)
        try:
            super().server_bind()
            self.created = path.lstat()
            os.chmod(path, SOCKET_MODE)
            self.created = path.lstat()
        finally:
            os.umask(old_umask)


class _SessionRequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        service: Service = self.server.service  # type: ignore[attr-defined]
        sent = None

        def publish(response: dict) -> bool | None:
            nonlocal sent
            sent = self._send(response)
            if not sent or "delivery_id" not in response:
                return sent
            # A bridged connection carries one receipt and its acknowledgment.
            sent = False
            return self._read_delivery_ack(response["delivery_id"])

        while True:
            try:
                raw_line = self.rfile.readline(MAX_LINE_BYTES + 1)
            except OSError:
                break
            if not raw_line:
                break
            if len(raw_line) > MAX_LINE_BYTES:
                response = _error_response(
                    EXIT_COMMUNICATION_ERROR,
                    error_class="FrameworkError",
                    error_id="MessageTooLarge",
                    message="Request line exceeds the maximum size.",
                    fix="reduce request size",
                )
                self._send(response)
                break
            sent = None
            response = service.handle_raw_line(raw_line, publish=publish)
            if not (self._send(response) if sent is None else sent):
                break

    def _read_delivery_ack(self, delivery_id: str) -> bool | None:
        deadline = monotonic() + DELIVERY_ACK_TIMEOUT_S
        line = bytearray()
        try:
            while len(line) < MAX_DELIVERY_ACK_BYTES:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return None
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(MAX_DELIVERY_ACK_BYTES - len(line))
                if not chunk:
                    return None
                line.extend(chunk)
                if b"\n" in chunk:
                    break
            if not line.endswith(b"\n"):
                return None
            ack = json.loads(line.decode("utf-8"))
        except (OSError, ValueError):
            return None
        if (not isinstance(ack, dict) or set(ack) != {"delivery_id", "written"}
                or ack["delivery_id"] != delivery_id or type(ack["written"]) is not bool):
            return None
        return ack["written"]

    def _send(self, response: dict) -> bool:
        try:
            encoded = (canonical_json(response) + "\n").encode("utf-8")
            if self.wfile.write(encoded) != len(encoded):
                return False
            self.wfile.flush()
            return True
        except OSError:
            return False


class Service:
    """单会话宿主服务。持有单个 Session，断线重连接回同一会话。"""

    def __init__(
        self,
        socket_path: str | Path,
        token_file: str | Path,
        scenario: str | Path | None = None,
        *,
        caller_id: str = DEFAULT_CALLER_ID,
        session: Session | None = None,
        allow_mcp: bool = False,
        transport_mode: str | None = None,
        named_devices: bool = False,
    ):
        if session is not None and transport_mode is not None:
            raise UnifiedWorldConfigError("InvalidConfig", "An existing session owns its transport mode")
        self.socket_path = Path(socket_path)
        self.token_file = Path(token_file)
        self.scenario = Path(DEFAULT_SCENARIO if scenario is None else scenario)
        self.caller_id = caller_id
        self.allow_mcp = allow_mcp
        self.session = session if session is not None else Session(scenario, transport_mode=transport_mode)
        # Host-embedded legacy benchmarks keep their frozen wire protocol.
        # Interactive CLI launches also name devices in custom workcells.
        world = getattr(self.session, "unified_session", None)
        self.named_devices = named_devices or (
            world is not None and world.layout_id == CONNECTED_LAYOUT_ID
            and self.session.task_version >= NAMED_VERSION)
        self.token = secrets.token_hex(32)
        self._credential = None
        try:
            self._credential = _write_token_file(self.token_file, self.token)
            self._server = _UnixSessionServer(str(self.socket_path), self)
        except BaseException:
            _unlink_owned(self.token_file, self._credential)
            if session is None:
                self.session.close(reason="disconnected", interface="cli")
            raise
        self._thread: threading.Thread | None = None
        self._lifecycle = threading.Condition()
        self._active_requests = 0
        self._serving = False
        self._closing = False
        self._closed = False

    def evaluator_log(self) -> str:
        """进程内评估方接口：返回完整动作日志 JSONL，不经过 socket。"""
        return self.session.evaluator_jsonl()

    def handle_raw_line(self, raw_line: bytes, *, publish: Callable[[dict], bool | None] | None = None) -> dict:
        try:
            text = raw_line.decode("utf-8")
            message = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _error_response(
                EXIT_COMMUNICATION_ERROR,
                error_class="FrameworkError",
                error_id="InvalidProtocolMessage",
                message="Request must be a single valid UTF-8 JSON object per line.",
                fix="send one JSON object per line",
            )
        return self.handle_request(message, publish=publish)

    def handle_request(self, message: object, *, publish: Callable[[dict], bool | None] | None = None) -> dict:
        if not isinstance(message, dict):
            return _error_response(
                EXIT_COMMUNICATION_ERROR,
                error_class="FrameworkError",
                error_id="InvalidProtocolMessage",
                message="Request payload must be a JSON object.",
                fix="send a JSON object with token and argv",
            )
        token = message.get("token")
        if not isinstance(token, str) or not secrets.compare_digest(token, self.token):
            return _error_response(
                EXIT_COMMUNICATION_ERROR,
                error_class="FrameworkError",
                error_id="Unauthorized",
                message="Invalid or missing agent token.",
                fix="provide the token from the configured token file",
            )
        extra_keys = set(message) - ALLOWED_REQUEST_KEYS
        if extra_keys:
            return _error_response(
                EXIT_UNSUPPORTED_ACTION,
                error_class="FrameworkError",
                error_id="UnsupportedAction",
                message="Unsupported request field on public socket.",
                fix="use only public command fields (token, argv, files, interface)",
            )
        interface = message.get("interface", "cli")
        if interface != "cli" and (interface != "mcp" or not self.allow_mcp):
            return _error_response(
                EXIT_UNSUPPORTED_ACTION,
                error_class="FrameworkError",
                error_id="UnsupportedAction",
                message="Request interface is not enabled on this service.",
                fix="use the CLI interface",
            )
        confirm_delivery = "confirm_delivery" in message
        if confirm_delivery and (interface != "mcp" or message["confirm_delivery"] is not True):
            return _error_response(
                EXIT_VALIDATION_ERROR,
                error_class="ValidationError",
                error_id="InvalidDeliveryConfirmation",
                message="Delivery confirmation is only available for the MCP bridge.",
                fix="omit confirm_delivery for other clients",
            )
        files = message.get("files")
        if files is not None and (
            not isinstance(files, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items())
        ):
            return _error_response(
                EXIT_VALIDATION_ERROR,
                error_class="ValidationError",
                error_id="InvalidFiles",
                message="Optional files field must be a string-to-string mapping.",
                fix="omit files or provide a JSON object of string contents",
            )
        argv = message.get("argv")
        if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
            return _error_response(
                EXIT_VALIDATION_ERROR,
                error_class="ValidationError",
                error_id="InvalidArgv",
                message="Request argv must be a list of strings.",
                fix="provide command tokens as a JSON array of strings",
            )
        if argv and argv[0].strip().lower() in RESERVED_ADMIN_COMMANDS:
            return _error_response(
                EXIT_UNSUPPORTED_ACTION,
                error_class="FrameworkError",
                error_id="UnsupportedAction",
                message="Administrative operations are not available on the agent socket.",
                fix="use public lab commands only",
            )
        with self._lifecycle:
            if self._closing:
                return _error_response(
                    EXIT_COMMUNICATION_ERROR,
                    error_class="FrameworkError",
                    error_id="ServiceClosing",
                    message="The lab session service is shutting down.",
                )
            self._active_requests += 1
        try:
            def publish_receipt(receipt):
                response = _response(receipt)
                if confirm_delivery:
                    response["delivery_id"] = secrets.token_hex(16)
                written = publish(response)
                if interface == "mcp" and not confirm_delivery and written:
                    return None
                return written

            execute = named_commands.execute if self.named_devices and interface == "cli" else Core.execute
            receipt = execute(self.session, argv, interface=interface, caller=self.caller_id,
                              publish=publish_receipt if publish is not None else None)
            return _response(receipt)
        finally:
            with self._lifecycle:
                self._active_requests -= 1
                self._lifecycle.notify_all()

    def serve_forever(self) -> None:
        with self._lifecycle:
            if self._closing or self._serving:
                return
            self._serving = True
        try:
            self._server.serve_forever(poll_interval=0.1)
        finally:
            with self._lifecycle:
                self._serving = False

    def start_in_thread(self) -> threading.Thread:
        with self._lifecycle:
            if self._closing:
                raise RuntimeError("The lab session service is closing or closed.")
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self.serve_forever, name="lab-session-service", daemon=True)
                self._thread.start()
            return self._thread

    def shutdown(self) -> None:
        with self._lifecycle:
            if self._closing:
                self._lifecycle.wait_for(lambda: self._closed)
                return
            self._closing = True
            serving = self._serving
        try:
            if serving:
                self._server.shutdown()
            self._server.server_close()
        finally:
            try:
                with self._lifecycle:
                    self._lifecycle.wait_for(lambda: self._active_requests == 0)
                self.session.close(reason="disconnected", interface="cli")
            finally:
                try:
                    try:
                        _unlink_owned(self.socket_path, self._server.created)
                    finally:
                        _unlink_owned(self.token_file, self._credential)
                finally:
                    with self._lifecycle:
                        self._closed = True
                        self._lifecycle.notify_all()

    def __enter__(self) -> Service:
        self.start_in_thread()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.shutdown()


def add_service_options(parser):
    """Only builds that supply the legacy service may opt in to it."""
    parser.set_defaults(allow_mcp=False)
    if getattr(session_config, "ENABLE_LEGACY_SERVICE", False):
        parser.add_argument("--allow-mcp", action="store_true", help=argparse.SUPPRESS)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="labdojo serve",
        description="Run a LabDojo CLI session on a local Unix socket.",
    )
    parser.add_argument("--socket", required=True, help="Unix domain socket path (created with 0600 permissions).")
    add_service_options(parser)
    parser.add_argument("--token-file", required=True, help="Path to write the generated 0600 agent token file.")
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--scenario",
        default=None,
        help="Use a scenario TOML with its own transport policy.",
    )
    source.add_argument(
        "--transport-mode",
        choices=TRANSPORT_MODES,
        default=None,
        help="Plate transport for a new full lab session. Defaults to auto.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if "LAB_SOCKET" in os.environ or "LAB_TOKEN_FILE" in os.environ:
        print("labdojo serve: Use the host-assigned connection directly. [AssignedConnection]", file=sys.stderr)
        return EXIT_VALIDATION_ERROR
    try:
        service = Service(
            args.socket,
            args.token_file,
            args.scenario,
            allow_mcp=args.allow_mcp,
            transport_mode=args.transport_mode,
            named_devices=True,
        )
    except OSError as error:
        if error.errno in (errno.EADDRINUSE, errno.EEXIST, errno.ELOOP):
            print("labdojo serve: Use a fresh socket and token file. [EndpointInUse]", file=sys.stderr)
            return EXIT_VALIDATION_ERROR
        print("labdojo serve: Cannot create local endpoints. [SessionUnavailable]", file=sys.stderr)
        return EXIT_COMMUNICATION_ERROR
    except UnifiedWorldConfigError as error:
        message = {
            "MissingConfig": "Scenario or layout file or required field is missing.",
            "InvalidToml": "Scenario or layout TOML is malformed.",
        }.get(error.error_id, "Invalid scenario or layout configuration.")
        print(f"labdojo serve: {message} [{error.error_id}]", file=sys.stderr)
        return EXIT_VALIDATION_ERROR

    def _stop(_signum, _frame) -> None:
        threading.Thread(target=service.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        service.serve_forever()
    finally:
        service.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
