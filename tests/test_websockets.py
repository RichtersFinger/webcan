"""Tests for module `webcan.websockets` and WebSocket wire handling."""

import base64
import hashlib
import logging
import os
import struct
import socket
import threading
import unittest
from unittest import mock

from ..models import HTTPError
from ..server import App, _AppRequestHandler, _Server
from ..websockets import WebSocket, WebSocketClosed, WebSocketHandler


_LOGGER = logging.getLogger("webcan.ws")
_LOGGER.addHandler(logging.NullHandler())
_LOGGER.propagate = False

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_frame(
    opcode: int,
    payload: bytes = b"",
    *,
    fin: bool = True,
    masked: bool = True,
    rsv: int = 0,
) -> bytes:
    """Build a client-to-server WebSocket frame."""
    b1 = (0x80 if fin else 0) | (rsv << 4) | opcode
    mask_bit = 0x80 if masked else 0
    length = len(payload)
    if length <= 125:
        header = struct.pack("!BB", b1, mask_bit | length)
    elif length <= 0xFFFF:
        header = struct.pack("!BBH", b1, mask_bit | 126, length)
    else:
        header = struct.pack("!BBQ", b1, mask_bit | 127, length)
    if not masked:
        return header + payload
    mask = os.urandom(4)
    masked_payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return header + mask + masked_payload


def _recv_exact(rfile, count: int) -> bytes:
    data = rfile.read(count)
    if len(data) < count:
        raise EOFError("Socket closed")
    return data


def _read_server_frame(rfile) -> tuple[bool, int, bytes]:
    """Read one unmasked server-to-client WebSocket frame."""
    b1, b2 = _recv_exact(rfile, 2)
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _recv_exact(rfile, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _recv_exact(rfile, 8))
    return fin, opcode, _recv_exact(rfile, length)


def _read_http_head(rfile) -> tuple[int, dict[str, str]]:
    status_line = rfile.readline()
    status = int(status_line.split(b" ")[1])
    headers: dict[str, str] = {}
    while True:
        line = rfile.readline()
        if line in (b"", b"\r\n"):
            break
        name, _, value = line.partition(b":")
        headers[name.decode().strip().lower()] = value.decode().strip()
    return status, headers


class _EchoSocket(WebSocketHandler):
    path = "/ws/{room}"
    max_message_bytes = 64

    def __init__(self) -> None:
        self.closed: list[tuple[int, str]] = []
        self.closed_event = threading.Event()
        self.connected_event = threading.Event()
        self.last_ws: WebSocket | None = None

    def on_connect(self, ws: WebSocket) -> None:
        if ws.query.get("deny") == "1":
            raise HTTPError(403, "Forbidden")
        if ws.query.get("crash_in_connect") == "1":
            raise RuntimeError("boom")
        if ws.query.get("close_before_accept") == "1":
            ws.close(1008, "Unauthorized")
            return
        proto = "chat" if "chat" in ws.subprotocols else None
        ws.accept(subprotocol=proto)
        self.last_ws = ws
        self.connected_event.set()
        if ws.query.get("fail_after_accept") == "1":
            raise HTTPError(500, "Late failure")
        ws.send_text(f"joined:{ws.path_params['room']}")

    def on_message(self, ws: WebSocket, message: str | bytes) -> None:
        if isinstance(message, str):
            if message == "quit":
                ws.close(1000, "done")
                return
            if message == "crash":
                raise RuntimeError("boom")
            ws.send_text(message.upper())
        else:
            ws.send_bytes(message)

    def on_close(self, ws: WebSocket, code: int, reason: str) -> None:
        self.closed.append((code, reason))
        self.closed_event.set()


class _OriginSocket(WebSocketHandler):
    path = "/ws-origin"
    allowed_origins = ("https://example.com",)

    def on_connect(self, ws: WebSocket) -> None:
        # Override without super() to ensure origin check still runs.
        ws.accept()


class TestWebSockets(unittest.TestCase):
    """Wire-level tests for RFC 6455 WebSocket support."""

    def setUp(self) -> None:
        self.echo = _EchoSocket()
        self.app = App(log=_LOGGER, access_log=_LOGGER, error_log=_LOGGER)
        self.app.register_ws(None, self.echo)
        self.app.register_ws(None, _OriginSocket())

        handler_cls = type("Bound", (_AppRequestHandler,), {"app": self.app})
        self.server = _Server(("127.0.0.1", 0), handler_cls)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.host, self.port = self.server.server_address

    def tearDown(self) -> None:
        self.app._close_active_websockets()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def _connect(
        self,
        path: str = "/ws/lobby",
        extra_headers: list[str] | None = None,
        method: str = "GET",
    ) -> tuple[socket.socket, object, int, dict[str, str], str]:
        sock = socket.create_connection((self.host, self.port), timeout=1.0)
        rfile = sock.makefile("rb")
        self.addCleanup(sock.close)
        self.addCleanup(rfile.close)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        lines = [
            f"{method} {path} HTTP/1.1",
            f"Host: {self.host}:{self.port}",
            "Upgrade: websocket",
            "Connection: keep-alive, Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        if extra_headers:
            lines.extend(extra_headers)
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        status, headers = _read_http_head(rfile)
        expected_accept = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        return sock, rfile, status, headers, expected_accept

    def test_handshake_validation_and_subprotocol(self):
        """Validates RFC 6455 handshake, 403/426/400/404 rejections, and
        subprotocols."""
        _, _, status, headers, expected = self._connect(
            "/ws/general",
            extra_headers=[
                "Sec-WebSocket-Protocol: json",
                "Sec-WebSocket-Protocol: chat",
            ],
        )
        self.assertEqual(status, 101)
        self.assertEqual(headers["sec-websocket-accept"], expected)
        self.assertEqual(headers["sec-websocket-protocol"], "chat")

        sock = socket.create_connection((self.host, self.port), timeout=1.0)
        rfile = sock.makefile("rb")
        self.addCleanup(sock.close)
        self.addCleanup(rfile.close)
        sock.sendall(
            b"GET /ws/a HTTP/1.1\r\nHost: x\r\nUpgrade: foo, websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            b"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.assertEqual(_read_http_head(rfile)[0], 101)

        self.assertEqual(self._connect("/ws/a?deny=1")[2], 403)
        self.assertEqual(self._connect("/ws/a?crash_in_connect=1")[2], 500)
        self.assertEqual(self._connect("/ws/a?close_before_accept=1")[2], 500)
        self.assertEqual(self._connect("/missing")[2], 404)

        sock, rfile, status, _, _ = self._connect("/ws/a?fail_after_accept=1")
        self.assertEqual(status, 101)
        _, opcode, payload = _read_server_frame(rfile)
        self.assertEqual(opcode, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1011)
        rfile.close()
        sock.close()
        self.assertEqual(self._connect("/ws/a", method="POST")[2], 400)
        self.assertEqual(
            self._connect(
                "/ws/a", extra_headers=["Content-Length: 5"]
            )[2],
            400,
        )

        # Missing Connection: Upgrade, invalid Sec-WebSocket-Key, and bad version.
        for req_bytes, expected_status in (
            (
                b"GET /ws/a HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\n"
                b"Connection: keep-alive\r\n"
                b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                b"Sec-WebSocket-Version: 13\r\n\r\n",
                400,
            ),
            (
                b"GET /ws/a HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Key: short\r\n"
                b"Sec-WebSocket-Version: 13\r\n\r\n",
                400,
            ),
        ):
            sock = socket.create_connection((self.host, self.port), timeout=1.0)
            rfile = sock.makefile("rb")
            self.addCleanup(sock.close)
            self.addCleanup(rfile.close)
            sock.sendall(req_bytes)
            status, _ = _read_http_head(rfile)
            self.assertEqual(status, expected_status)

        sock = socket.create_connection((self.host, self.port), timeout=1.0)
        rfile = sock.makefile("rb")
        self.addCleanup(sock.close)
        self.addCleanup(rfile.close)
        sock.sendall(
            b"GET /ws/a HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            b"Sec-WebSocket-Version: 12\r\n\r\n"
        )
        status, headers = _read_http_head(rfile)
        self.assertEqual(status, 426)
        self.assertEqual(headers["sec-websocket-version"], "13")

    def test_origin_check(self):
        """`allowed_origins` rejects ambiguous, mismatched, or opaque Origin with
        403, normalizes origins, and admits non-browser clients."""
        self.assertEqual(self._connect("/ws-origin")[2], 101)
        self.assertEqual(
            self._connect(
                "/ws-origin",
                extra_headers=[
                    "Origin: https://example.com",
                    "Origin: https://evil.com",
                ],
            )[2],
            403,
        )
        for origin, expected in (
            ("https://example.com", 101),
            ("https://EXAMPLE.com:443", 101),
            ("https://example.co", 403),
            ("null", 403),
        ):
            with self.subTest(origin=origin):
                self.assertEqual(
                    self._connect(
                        "/ws-origin", extra_headers=[f"Origin: {origin}"]
                    )[2],
                    expected,
                )

    def test_default_policy_is_same_origin(self):
        """Without `allowed_origins`, only an Origin matching Host is accepted."""
        same = f"Origin: http://{self.host}:{self.port}"
        self.assertEqual(self._connect("/ws/a", extra_headers=[same])[2], 101)
        self.assertEqual(
            self._connect("/ws/a", extra_headers=["Origin: https://evil.com"])[2],
            403,
        )

    def test_single_string_allowed_origins_rejected(self):
        """A bare string (missing tuple comma) fails at registration."""

        class Bad(WebSocketHandler):
            path = "/bad"
            allowed_origins = ("https://example.com")  # missing comma

        with self.assertRaises(ValueError):
            App().register_ws(None, Bad())

    def test_text_binary_fragmentation_and_interleaved_ping(self):
        """Echoes text/binary, reassembles fragments, and answers Ping."""
        sock, rfile, status, _, _ = self._connect("/ws/room1")
        self.assertEqual(status, 101)
        self.assertEqual(_read_server_frame(rfile), (True, 0x1, b"joined:room1"))

        sock.sendall(_ws_frame(0x1, b"he", fin=False))
        sock.sendall(_ws_frame(0x9, b"hb"))
        sock.sendall(_ws_frame(0x0, b"llo", fin=True))

        self.assertEqual(_read_server_frame(rfile), (True, 0xA, b"hb"))
        self.assertEqual(_read_server_frame(rfile), (True, 0x1, b"HELLO"))

        sock.sendall(_ws_frame(0x2, b"\x00\x01\x02"))
        self.assertEqual(_read_server_frame(rfile), (True, 0x2, b"\x00\x01\x02"))

        sock.sendall(_ws_frame(0x8, struct.pack("!H", 1000) + b"bye"))
        fin, opcode, payload = _read_server_frame(rfile)
        self.assertEqual((fin, opcode), (True, 0x8))
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1000)
        self.assertTrue(self.echo.closed_event.wait(timeout=1.0))
        self.assertEqual(self.echo.closed[-1], (1000, "bye"))

    def test_linger_delivers_close_code_despite_unread_payload(self):
        """Lingering half-close lets client read 1009 even with unread bytes."""
        sock, rfile, status, _, _ = self._connect("/ws/linger")
        self.assertEqual(status, 101)
        _read_server_frame(rfile)

        sock.sendall(_ws_frame(0x2, b"x" * 200))
        _, opcode, payload = _read_server_frame(rfile)
        self.assertEqual(opcode, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1009)
        rfile.close()
        sock.close()
        self.assertTrue(self.echo.closed_event.wait(timeout=1.0))
        self.assertEqual(self.echo.closed[-1][:1], (1009,))

    def test_protocol_errors_close_with_expected_codes(self):
        """Unmasked frames, RSV bits, invalid UTF-8, and oversized payloads
        close with 1002/1007/1009."""
        non_minimal_16 = (
            struct.pack("!BBH", 0x81, 0x80 | 126, 5)
            + b"\x00\x00\x00\x00hello"
        )
        cases = [
            (_ws_frame(0x1, b"hi", masked=False), 1002),
            (_ws_frame(0x1, b"hi", rsv=1), 1002),
            (non_minimal_16, 1002),
            (_ws_frame(0x8, struct.pack("!H", 2999)), 1002),
            (_ws_frame(0x1, b"\xff\xfe"), 1007),
            (_ws_frame(0x2, b"x" * 65), 1009),
        ]
        for frame, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                sock, rfile, status, _, _ = self._connect("/ws/err")
                self.assertEqual(status, 101)
                self.assertEqual(
                    _read_server_frame(rfile), (True, 0x1, b"joined:err")
                )
                sock.sendall(frame)
                _, opcode, payload = _read_server_frame(rfile)
                self.assertEqual(opcode, 0x8)
                self.assertEqual(struct.unpack("!H", payload[:2])[0], expected_code)
                rfile.close()
                sock.close()

    def test_server_shutdown_closes_active_websockets(self):
        """`_close_active_websockets` sends 1001 and unblocks handler threads."""
        _, rfile, status, _, _ = self._connect("/ws/shut")
        self.assertEqual(status, 101)
        _read_server_frame(rfile)

        self.app._close_active_websockets()
        _, opcode, payload = _read_server_frame(rfile)
        self.assertEqual(opcode, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1001)
        self.assertTrue(self.echo.closed_event.wait(timeout=1.0))
        self.assertEqual(self.echo.closed[-1], (1001, "Server shutting down"))

    def test_local_close_stops_message_delivery(self):
        """After `ws.close()`, further data frames are ignored until peer Close."""
        sock, rfile, status, _, _ = self._connect("/ws/local-close")
        self.assertEqual(status, 101)
        _read_server_frame(rfile)

        sock.sendall(_ws_frame(0x1, b"quit"))
        _, opcode, payload = _read_server_frame(rfile)
        self.assertEqual(opcode, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1000)

        sock.sendall(_ws_frame(0x1, b"after-close"))
        sock.sendall(_ws_frame(0x8, struct.pack("!H", 1000) + b"ack"))
        self.assertTrue(self.echo.closed_event.wait(timeout=1.0))
        self.assertEqual(self.echo.closed[-1], (1000, "ack"))

    def test_on_message_crash_reports_1011_to_on_close(self):
        """Unhandled `on_message` errors send 1011 and pass (1011, ...) to `on_close`."""
        sock, rfile, status, _, _ = self._connect("/ws/crash-msg")
        self.assertEqual(status, 101)
        _read_server_frame(rfile)

        sock.sendall(_ws_frame(0x1, b"crash"))
        _, opcode, payload = _read_server_frame(rfile)
        self.assertEqual(opcode, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1011)
        rfile.close()
        sock.close()
        self.assertTrue(self.echo.closed_event.wait(timeout=1.0))
        self.assertEqual(self.echo.closed[-1], (1011, "Internal server error"))

    def test_empty_peer_close_preserves_1005_in_on_close(self):
        """An empty Close frame replies with 1000 but reports 1005 to `on_close`."""
        sock, rfile, status, _, _ = self._connect("/ws/empty-close")
        self.assertEqual(status, 101)
        _read_server_frame(rfile)

        sock.sendall(_ws_frame(0x8, b""))
        _, opcode, payload = _read_server_frame(rfile)
        self.assertEqual(opcode, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1000)
        self.assertTrue(self.echo.closed_event.wait(timeout=1.0))
        self.assertEqual(self.echo.closed[-1], (1005, ""))

    def test_send_on_dropped_socket_raises_websocket_closed(self):
        """I/O errors during send raise `WebSocketClosed`, mark `closed`, and wake reader."""
        _, rfile, status, _, _ = self._connect("/ws/drop")
        self.assertEqual(status, 101)
        _read_server_frame(rfile)
        self.assertTrue(self.echo.connected_event.wait(timeout=1.0))
        ws = self.echo.last_ws
        assert ws is not None
        self.assertFalse(ws.closed)

        with mock.patch.object(
            ws._wfile, "write", side_effect=BrokenPipeError("broken")
        ):
            with self.assertRaises(WebSocketClosed):
                ws.send_text("hello")

        self.assertTrue(ws.closed)
        ws.send_text("ignored")
        self.assertTrue(self.echo.closed_event.wait(timeout=1.0))
        self.assertEqual(self.echo.closed[-1], (1006, ""))

    def test_send_failure_in_on_message_reports_1006(self):
        """A `WebSocketClosed` on this socket inside `on_message` reports 1006."""
        sock, rfile, status, _, _ = self._connect("/ws/send-fail")
        self.assertEqual(status, 101)
        _read_server_frame(rfile)
        self.assertTrue(self.echo.connected_event.wait(timeout=1.0))
        ws = self.echo.last_ws
        assert ws is not None

        with mock.patch.object(
            ws._wfile, "write", side_effect=BrokenPipeError("broken")
        ):
            sock.sendall(_ws_frame(0x1, b"hello"))
            self.assertTrue(self.echo.closed_event.wait(timeout=1.0))
        self.assertEqual(self.echo.closed[-1], (1006, ""))

    def test_non_forced_close_from_other_thread_aborts_unresponsive_peer(self):
        """A non-forced `close()` from another thread unblocks `recv()` via watchdog."""
        _, rfile, status, _, _ = self._connect("/ws/hang")
        self.assertEqual(status, 101)
        _read_server_frame(rfile)
        self.assertTrue(self.echo.connected_event.wait(timeout=1.0))
        ws = self.echo.last_ws
        assert ws is not None

        orig_timer = threading.Timer
        with mock.patch(
            "webcan.websockets.threading.Timer",
            side_effect=lambda _delay, fn: orig_timer(0.05, fn),
        ):
            ws.close(1000, "bye")

        _, opcode, payload = _read_server_frame(rfile)
        self.assertEqual(opcode, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1000)
        self.assertTrue(self.echo.closed_event.wait(timeout=1.0))
        self.assertEqual(self.echo.closed[-1], (1000, "bye"))

    def test_linger_delivers_close_code_despite_unread_payload(self):
        """Lingering half-close lets client read 1009 even with unread bytes."""
        sock, rfile, status, _, _ = self._connect("/ws/linger")
        self.assertEqual(status, 101)
        _read_server_frame(rfile)

        sock.sendall(_ws_frame(0x2, b"x" * 200))
        _, opcode, payload = _read_server_frame(rfile)
        self.assertEqual(opcode, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1009)
        rfile.close()
        sock.close()
        self.assertTrue(self.echo.closed_event.wait(timeout=1.0))
        self.assertEqual(self.echo.closed[-1][:1], (1009,))
