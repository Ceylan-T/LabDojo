"""Unit tests for the standalone Harbor Unix-socket CLI client."""

from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import socket
import subprocess
import sys
import unittest
from unittest import mock


CLIENT_PATH = pathlib.Path(__file__).resolve().parents[1] / "evalkit" / "world" / "client.py"


def _load_client_module():
    spec = importlib.util.spec_from_file_location("labdojo_evalkit_world_client", CLIENT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


client = _load_client_module()


class FakeUnixSocket:
    """In-memory mock Unix socket with no real networking or filesystem I/O."""

    def __init__(
        self,
        *,
        chunks: list[bytes] | None = None,
        connect_error: BaseException | None = None,
        sendall_error: BaseException | None = None,
        recv_error: BaseException | None = None,
        on_recv=None,
    ) -> None:
        self.chunks = list(chunks or [])
        self.connect_error = connect_error
        self.sendall_error = sendall_error
        self.recv_error = recv_error
        self.on_recv = on_recv
        self.connected_path: str | None = None
        self.timeouts: list[float | None] = []
        self.sent = bytearray()
        self.recv_sizes: list[int] = []
        self.closed = False

    def __enter__(self) -> FakeUnixSocket:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def settimeout(self, value: float | None) -> None:
        self.timeouts.append(value)

    def connect(self, address: str) -> None:
        self.connected_path = address
        if self.connect_error is not None:
            raise self.connect_error

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)
        if self.sendall_error is not None:
            raise self.sendall_error

    def recv(self, bufsize: int) -> bytes:
        self.recv_sizes.append(bufsize)
        if self.on_recv is not None:
            return self.on_recv(bufsize)
        if self.recv_error is not None:
            raise self.recv_error
        if not self.chunks:
            return b""
        chunk = self.chunks.pop(0)
        if isinstance(chunk, BaseException):
            raise chunk
        if len(chunk) > bufsize:
            self.chunks.insert(0, chunk[bufsize:])
            return chunk[:bufsize]
        return chunk

    def close(self) -> None:
        self.closed = True


def _ok_reply(exit_code: int = 0, stdout: str = "", stderr: str = "") -> bytes:
    return (
        json.dumps(
            {"exit_code": exit_code, "stdout": stdout, "stderr": stderr},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )


class WorldClientTests(unittest.TestCase):
    def _run_with_socket(
        self,
        argv,
        fake_sock: FakeUnixSocket,
        *,
        sys_argv: list[str] | None = None,
        token_hex_value: str | None = None,
    ) -> tuple[int, str, str, mock.MagicMock]:
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        socket_factory = mock.MagicMock(return_value=fake_sock)

        patches = [
            mock.patch.object(client.socket, "socket", socket_factory),
            mock.patch.object(sys, "stdout", stdout_buf),
            mock.patch.object(sys, "stderr", stderr_buf),
        ]
        if sys_argv is not None:
            patches.append(mock.patch.object(sys, "argv", sys_argv))
        if token_hex_value is not None:
            patches.append(mock.patch.object(client.secrets, "token_hex", return_value=token_hex_value))

        for p in patches:
            p.start()
        try:
            code = client.main(argv)
        finally:
            for p in reversed(patches):
                p.stop()
        return code, stdout_buf.getvalue(), stderr_buf.getvalue(), socket_factory

    def test_shebang_and_standalone_constants(self) -> None:
        first_line = CLIENT_PATH.read_text(encoding="utf-8").splitlines()[0]
        self.assertIn(first_line, ("#!/usr/bin/python3 -I", "#!/usr/local/bin/python3 -I"))
        self.assertEqual(client.SOCKET_PATH, "/run/labdojo/kit.sock")
        self.assertEqual(client.TIMEOUT_S, 60.0)
        self.assertEqual(client.MAX_REQUEST_BYTES, 1024 * 1024)
        self.assertEqual(client.MAX_RESPONSE_BYTES, 16 * 1024 * 1024)

    def test_passthrough_uses_sys_argv_and_writes_verbatim_without_newline(self) -> None:
        sock = FakeUnixSocket(chunks=[_ok_reply(exit_code=0, stdout="raw-out", stderr="raw-err")])
        code, out, err, factory = self._run_with_socket(
            None,
            sock,
            sys_argv=["/usr/local/bin/labdojo", "status", "--json"],
        )

        self.assertEqual(code, 0)
        self.assertEqual(out, "raw-out")
        self.assertEqual(err, "raw-err")
        factory.assert_called_once_with(socket.AF_UNIX, socket.SOCK_STREAM)
        self.assertEqual(sock.connected_path, "/run/labdojo/kit.sock")
        self.assertTrue(sock.closed)
        self.assertEqual(sock.timeouts[0], 60.0)

        self.assertTrue(sock.sent.endswith(b"\n"))
        self.assertEqual(sock.sent.count(b"\n"), 1)
        req = json.loads(sock.sent[:-1].decode("utf-8"))
        self.assertEqual(set(req.keys()), {"op", "argv", "id"})
        self.assertEqual(req["op"], "cli")
        self.assertEqual(req["argv"], ["status", "--json"])
        self.assertRegex(req["id"], r"^[0-9a-f]{24}$")

    def test_submit_and_eval_submit_forward_raw_strings_verbatim(self) -> None:
        cases = [
            ["submit", "@payload.json", "-", '{"k": 1}\nline2'],
            ["eval", "submit", "--id", "nested-id", '{"answer": "中文"}'],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                sock = FakeUnixSocket(chunks=[_ok_reply(exit_code=0, stdout="ok\n", stderr="")])
                code, out, err, _ = self._run_with_socket(argv, sock, token_hex_value="0123456789abcdef01234567")
                self.assertEqual(code, 0)
                self.assertEqual(out, "ok\n")
                self.assertEqual(err, "")
                req = json.loads(sock.sent[:-1].decode("utf-8"))
                self.assertEqual(req, {"op": "cli", "argv": argv, "id": "0123456789abcdef01234567"})

    def test_empty_argv_passthrough(self) -> None:
        sock = FakeUnixSocket(chunks=[_ok_reply(exit_code=0, stdout="", stderr="")])
        with mock.patch.object(client.secrets, "token_hex", return_value="a" * 24) as mock_token:
            code, out, err, _ = self._run_with_socket([], sock)
        self.assertEqual(code, 0)
        self.assertEqual(out, "")
        self.assertEqual(err, "")
        mock_token.assert_called_once_with(12)
        req = json.loads(sock.sent[:-1].decode("utf-8"))
        self.assertEqual(req, {"op": "cli", "argv": [], "id": "a" * 24})

    def test_multiline_stdout_and_stderr_written_verbatim(self) -> None:
        sock = FakeUnixSocket(
            chunks=[_ok_reply(exit_code=3, stdout="line1\nline2", stderr="err1\nerr2\n")]
        )
        code, out, err, _ = self._run_with_socket(["inspect"], sock)
        self.assertEqual(code, 3)
        self.assertEqual(out, "line1\nline2")
        self.assertEqual(err, "err1\nerr2\n")

    def test_leading_id_extracted_and_removed_from_argv(self) -> None:
        sock = FakeUnixSocket(chunks=[_ok_reply(exit_code=0, stdout="done", stderr="")])
        code, out, err, _ = self._run_with_socket(
            ["--id", "idem-key-01", "eval", "submit", "--id", "inner-key", "{}"],
            sock,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "done")
        self.assertEqual(err, "")
        req = json.loads(sock.sent[:-1].decode("utf-8"))
        self.assertEqual(
            req,
            {
                "op": "cli",
                "argv": ["eval", "submit", "--id", "inner-key", "{}"],
                "id": "idem-key-01",
            },
        )

    def test_leading_id_only_consumed_once_and_allows_empty_remaining_argv(self) -> None:
        sock1 = FakeUnixSocket(chunks=[_ok_reply(exit_code=0)])
        code1, _, _, _ = self._run_with_socket(["--id", "only-id"], sock1)
        self.assertEqual(code1, 0)
        self.assertEqual(
            json.loads(sock1.sent[:-1].decode("utf-8")),
            {"op": "cli", "argv": [], "id": "only-id"},
        )

        sock2 = FakeUnixSocket(chunks=[_ok_reply(exit_code=0)])
        code2, _, _, _ = self._run_with_socket(["--id", "first", "--id", "second", "cmd"], sock2)
        self.assertEqual(code2, 0)
        self.assertEqual(
            json.loads(sock2.sent[:-1].decode("utf-8")),
            {"op": "cli", "argv": ["--id", "second", "cmd"], "id": "first"},
        )

    def test_non_leading_id_or_equals_form_not_stripped(self) -> None:
        for argv in (
            ["status", "--id", "not-front"],
            ["--", "--id", "after-dash"],
            ["--id=attached", "status"],
        ):
            with self.subTest(argv=argv):
                sock = FakeUnixSocket(chunks=[_ok_reply(exit_code=0)])
                code, _, _, _ = self._run_with_socket(argv, sock, token_hex_value="b" * 24)
                self.assertEqual(code, 0)
                req = json.loads(sock.sent[:-1].decode("utf-8"))
                self.assertEqual(req, {"op": "cli", "argv": argv, "id": "b" * 24})

    def test_invalid_leading_id_and_bad_args_fail_without_connecting(self) -> None:
        bad_argvs = [
            ["--id"],
            ["--id", ""],
            ["--id", "   "],
            ["--id", "two words"],
            ["--id", "x" * 129],
            ["--id", "/invalid"],
            ["--id", "secret\nline"],
            ["--id", "secret\x00nul"],
            ["--id", "\ud800"],
            ["bad\ud800arg"],
            [123],  # type: ignore[list-item]
            "not-a-list",  # type: ignore[arg-type]
        ]
        for bad_argv in bad_argvs:
            with self.subTest(bad_argv=repr(bad_argv)):
                sock = FakeUnixSocket()
                code, out, err, factory = self._run_with_socket(bad_argv, sock)
                self.assertNotEqual(code, 0)
                self.assertEqual(out, "")
                self.assertIn("labdojo:", err)
                self.assertNotIn("Traceback", err)
                self.assertNotIn("secret", err)
                factory.assert_not_called()

    def test_exit_code_range_0_to_255_and_utf8_chunked_response(self) -> None:
        for expected_code in (0, 1, 42, 255):
            with self.subTest(expected_code=expected_code):
                full = _ok_reply(exit_code=expected_code, stdout="结果✓", stderr="警告!")
                # Split mid-UTF-8 multibyte sequence across chunks.
                chunks = [full[:10], full[10:27], full[27:29], full[29:]]
                sock = FakeUnixSocket(chunks=chunks)
                code, out, err, _ = self._run_with_socket(["ping"], sock)
                self.assertEqual(code, expected_code)
                self.assertEqual(out, "结果✓")
                self.assertEqual(err, "警告!")

    def test_request_size_boundary_1_mib(self) -> None:
        probe = json.dumps(
            {"op": "cli", "argv": [""], "id": "a" * 24},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        overhead = len(probe)

        exact_arg = "x" * (client.MAX_REQUEST_BYTES - overhead)
        sock_ok = FakeUnixSocket(chunks=[_ok_reply(exit_code=0, stdout="ok")])
        code_ok, out_ok, err_ok, factory_ok = self._run_with_socket(
            [exact_arg], sock_ok, token_hex_value="a" * 24
        )
        self.assertEqual(code_ok, 0)
        self.assertEqual(out_ok, "ok")
        self.assertEqual(err_ok, "")
        self.assertEqual(len(sock_ok.sent), client.MAX_REQUEST_BYTES)
        factory_ok.assert_called_once()

        too_big_arg = "x" * (client.MAX_REQUEST_BYTES - overhead + 1)
        sock_big = FakeUnixSocket()
        code_big, out_big, err_big, factory_big = self._run_with_socket(
            [too_big_arg], sock_big, token_hex_value="a" * 24
        )
        self.assertNotEqual(code_big, 0)
        self.assertEqual(out_big, "")
        self.assertIn("request too large", err_big)
        self.assertNotIn("Traceback", err_big)
        factory_big.assert_not_called()

        # Verify byte length (not char count) is enforced for multibyte UTF-8.
        multibyte_count = (client.MAX_REQUEST_BYTES - overhead) // 3 + 1
        sock_utf8 = FakeUnixSocket()
        code_utf8, _, err_utf8, factory_utf8 = self._run_with_socket(
            ["中" * multibyte_count], sock_utf8, token_hex_value="a" * 24
        )
        self.assertNotEqual(code_utf8, 0)
        self.assertIn("request too large", err_utf8)
        factory_utf8.assert_not_called()

    def test_response_size_boundary_16_mib(self) -> None:
        prefix = b'{"exit_code":0,"stdout":"'
        suffix = b'","stderr":""}\n'
        overhead = len(prefix) + len(suffix)
        max_payload_len = client.MAX_RESPONSE_BYTES - overhead

        exact_line = prefix + (b"a" * max_payload_len) + suffix
        self.assertEqual(len(exact_line), client.MAX_RESPONSE_BYTES)
        sock_ok = FakeUnixSocket(chunks=[exact_line])
        code_ok, out_ok, err_ok, _ = self._run_with_socket(["big"], sock_ok)
        self.assertEqual(code_ok, 0)
        self.assertEqual(len(out_ok), max_payload_len)
        self.assertEqual(err_ok, "")

        # One byte over 16 MiB (with newline at byte 16 MiB + 1).
        over_line = prefix + (b"a" * (max_payload_len + 1)) + suffix
        self.assertEqual(len(over_line), client.MAX_RESPONSE_BYTES + 1)
        sock_over = FakeUnixSocket(chunks=[over_line[: 1024 * 1024], over_line[1024 * 1024 :]])
        code_over, out_over, err_over, _ = self._run_with_socket(["big"], sock_over)
        self.assertNotEqual(code_over, 0)
        self.assertEqual(out_over, "")
        self.assertIn("response too large", err_over)
        self.assertNotIn("Traceback", err_over)

        # Unterminated stream stops immediately once 16 MiB is reached without reading forever.
        reads = 0

        def stream_chunks(size: int) -> bytes:
            nonlocal reads
            reads += 1
            return b"z" * size

        sock_stream = FakeUnixSocket(on_recv=stream_chunks)
        code_stream, out_stream, err_stream, _ = self._run_with_socket(["stream"], sock_stream)
        self.assertNotEqual(code_stream, 0)
        self.assertEqual(out_stream, "")
        self.assertIn("response too large", err_stream)
        self.assertLessEqual(reads, client.MAX_RESPONSE_BYTES // client.READ_CHUNK_BYTES + 2)

    def test_reject_duplicate_keys_non_finite_and_invalid_schema(self) -> None:
        secret = "TOP_SECRET_LEAK_GUARD"
        invalid_payloads = [
            # Duplicate keys (top-level and nested)
            b'{"exit_code":0,"exit_code":1,"stdout":"","stderr":""}\n',
            b'{"exit_code":0,"stdout":"a","stdout":"b","stderr":""}\n',
            b'{"exit_code":0,"stdout":"","stderr":"","extra":{"k":1,"k":2}}\n',
            # Non-finite values and float overflow
            b'{"exit_code":NaN,"stdout":"","stderr":""}\n',
            b'{"exit_code":Infinity,"stdout":"","stderr":""}\n',
            b'{"exit_code":-Infinity,"stdout":"","stderr":""}\n',
            b'{"exit_code":1e1000,"stdout":"","stderr":""}\n',
            b'{"exit_code":-1e1000,"stdout":"","stderr":""}\n',
            # Wrong types for exit_code, stdout, stderr
            b'{"exit_code":true,"stdout":"","stderr":""}\n',
            b'{"exit_code":false,"stdout":"","stderr":""}\n',
            b'{"exit_code":-1,"stdout":"","stderr":""}\n',
            b'{"exit_code":256,"stdout":"","stderr":""}\n',
            b'{"exit_code":0.0,"stdout":"","stderr":""}\n',
            b'{"exit_code":"0","stdout":"","stderr":""}\n',
            b'{"exit_code":null,"stdout":"","stderr":""}\n',
            b'{"exit_code":0,"stdout":null,"stderr":""}\n',
            b'{"exit_code":0,"stdout":"","stderr":123}\n',
            b'{"exit_code":0,"stdout":[],"stderr":""}\n',
            # Missing or extra fields
            b'{"exit_code":0,"stdout":""}\n',
            b'{"exit_code":0,"stderr":""}\n',
            b'{"stdout":"","stderr":""}\n',
            b'{"exit_code":0,"stdout":"","stderr":"","ok":true}\n',
            # Non-object JSON
            b'[]\n',
            b'"hello"\n',
            b'0\n',
            # Framing, encoding, surrogates, corruption
            b"",
            b"\n",
            b'{"exit_code":0,"stdout":"no-newline","stderr":""}',
            b'{"exit_code":0,"stdout":"a","stderr":""}\n{"exit_code":0,"stdout":"b","stderr":""}\n',
            b'{"exit_code":0,"stdout":"' + secret.encode() + b'\xff","stderr":""}\n',
            b'\xef\xbb\xbf{"exit_code":0,"stdout":"","stderr":""}\n',
            b'{"exit_code":0,"stdout":"\\ud800","stderr":""}\n',
            b'{"exit_code":0,"stdout":"' + secret.encode() + b'", broken}\n',
            # Deeply nested JSON triggering RecursionError
            (b"[" * 2000) + (b"]" * 2000) + b"\n",
        ]

        for raw in invalid_payloads:
            with self.subTest(raw=raw[:80]):
                sock = FakeUnixSocket(chunks=[raw] if raw else [])
                code, out, err, factory = self._run_with_socket(["check"], sock)
                self.assertNotEqual(code, 0)
                self.assertEqual(out, "")
                self.assertIn("labdojo:", err)
                self.assertNotIn("Traceback", err)
                self.assertNotIn(secret, err)
                factory.assert_called_once()

    def test_second_frame_is_rejected_even_after_an_exact_line_boundary(self):
        for chunks in ([_ok_reply() + _ok_reply()], [_ok_reply(), _ok_reply()],
                       [_ok_reply(), b"x"], [_ok_reply(), TimeoutError("secret")]):
            code, out, err, factory = self._run_with_socket(["list"], FakeUnixSocket(chunks=chunks))
            self.assertNotEqual(code, 0)
            self.assertEqual(out, "")
            self.assertNotIn("secret", err)
            factory.assert_called_once()

    def test_communication_failures_and_timeout_do_not_retry_or_leak(self) -> None:
        errors = [
            ("connect", FakeUnixSocket(connect_error=FileNotFoundError("/secret/path/kit.sock")), "communication error"),
            ("connect_refused", FakeUnixSocket(connect_error=ConnectionRefusedError("internal detail")), "communication error"),
            ("connect_timeout", FakeUnixSocket(connect_error=TimeoutError("secret timeout")), "connection timed out"),
            ("sendall_broken", FakeUnixSocket(sendall_error=BrokenPipeError("broken pipe secret")), "communication error"),
            ("recv_timeout", FakeUnixSocket(recv_error=TimeoutError("recv timed out")), "connection timed out"),
            ("recv_reset", FakeUnixSocket(recv_error=ConnectionResetError("reset secret")), "communication error"),
        ]
        for name, sock, expected_msg in errors:
            with self.subTest(case=name):
                code, out, err, factory = self._run_with_socket(["run"], sock)
                self.assertNotEqual(code, 0)
                self.assertEqual(out, "")
                self.assertIn(expected_msg, err)
                self.assertNotIn("Traceback", err)
                self.assertNotIn("secret", err)
                # Verify strict no-retry behavior.
                factory.assert_called_once()
                self.assertTrue(sock.closed)

    def test_total_deadline_enforced_across_slow_chunks(self) -> None:
        clock = iter([100.0, 100.5, 130.0, 160.1])
        sock = FakeUnixSocket(chunks=[b'{"exit_code":0,', b'"stdout":"partial"'])

        with mock.patch.object(client.time, "monotonic", side_effect=lambda: next(clock)):
            code, out, err, factory = self._run_with_socket(["slow"], sock)

        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertIn("connection timed out", err)
        self.assertNotIn("Traceback", err)
        factory.assert_called_once()

    def test_standalone_isolated_cli_entrypoint_argument_error(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-IB", str(CLIENT_PATH), "--id"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("labdojo: invalid arguments", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
