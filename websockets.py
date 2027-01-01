"""RFC 6455 WebSocket protocol, connection wrapper, and handler base class."""

from __future__ import annotations

import abc
import logging
import socket
import struct
import threading
from collections.abc import Collection
from typing import BinaryIO, Literal
from urllib.parse import urlsplit

from .models import Headers, HTTPError, Request


_OP_CONTINUATION = 0x0
_OP_TEXT = 0x1
_OP_BINARY = 0x2
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA

_DATA_OPCODES = {_OP_CONTINUATION, _OP_TEXT, _OP_BINARY}
_CONTROL_OPCODES = {_OP_CLOSE, _OP_PING, _OP_PONG}

_MAX_CONTROL_PAYLOAD = 125
_MAX_MESSAGE_BYTES = 10 * 1024 * 1024
_WRITE_TIMEOUT = 10.0

ANY_ORIGIN = "*"
"""`allowed_origins` value that disables the Origin check entirely."""

_DEFAULT_PORTS = {"http": 80, "https": 443}

# Close codes defined for wire use per RFC 6455 section 7.4.1 / IANA.
_VALID_PROTOCOL_CLOSE_CODES = {
    1000,
    1001,
    1002,
    1003,
    1007,
    1008,
    1009,
    1010,
    1011,
    1012,
    1013,
    1014,
}


class _ProtocolError(Exception):
    """Internal RFC 6455 framing/protocol error mapped to a close status code."""

    def __init__(self, code: int, reason: str = "") -> None:
        self.code = code
        self.reason = reason
        super().__init__(reason)


class WebSocketClosed(Exception):
    """Raised when sending on a WebSocket whose connection is gone."""


def _is_valid_wire_close_code(code: int) -> bool:
    """Return True if `code` is valid on the wire per RFC 6455 section 7.4."""
    return code in _VALID_PROTOCOL_CLOSE_CODES or 3000 <= code <= 4999


def _unmask(payload: bytes, mask: bytes) -> bytes:
    """XOR-unmask `payload` with 4-byte `mask`."""
    n = len(payload)
    if not n:
        return b""
    key = int.from_bytes((mask * (n // 4 + 1))[:n], "big")
    return (int.from_bytes(payload, "big") ^ key).to_bytes(n, "big")


class WebSocket:
    """Active RFC 6455 WebSocket connection passed to :class:`WebSocketHandler`.

    Exposes upgrade request metadata (`path`, `path_params`, `query`,
    `query_params`, `cookies`, `headers`, `client_ip`, `subprotocols`) and
    connection state (`accepted`, `closed`, `close_code`, `close_reason`).

    Sending (`send_text`, `send_bytes`, `ping`, `close`) is thread-safe and
    writes synchronously (blocking until flushed or `_WRITE_TIMEOUT`). Sending
    on a closed or broken connection raises :class:`WebSocketClosed`.
    """

    def __init__(
        self,
        *,
        request: Request,
        accept_key: str,
        rfile: BinaryIO,
        wfile: BinaryIO,
        connection: socket.socket,
        max_message_bytes: int = _MAX_MESSAGE_BYTES,
    ) -> None:
        self.request = request
        self._accept_key = accept_key
        self._rfile = rfile
        self._wfile = wfile
        self._connection = connection
        self._max_message_bytes = max_message_bytes

        self._write_lock = threading.Lock()
        self._accepted = False
        self._close_sent = False
        self._closed = False
        self.close_code = 1005
        self.close_reason = ""

    @property
    def path(self) -> str:
        """Request path."""
        return self.request.path

    @property
    def path_params(self) -> dict[str, str]:
        """Extracted route path parameters."""
        return self.request.path_params

    @property
    def query(self) -> dict[str, str]:
        """First value per query parameter."""
        return self.request.query

    @property
    def query_params(self) -> dict[str, list[str]]:
        """All values per query parameter."""
        return self.request.query_params

    @property
    def cookies(self) -> dict[str, str]:
        """Parsed request cookies."""
        return self.request.cookies

    @property
    def headers(self) -> Headers:
        """Upgrade request headers."""
        return self.request.headers

    @property
    def client_ip(self) -> str:
        """Client IP address."""
        return self.request.client_ip

    @property
    def subprotocols(self) -> list[str]:
        """Subprotocols offered by the client in `Sec-WebSocket-Protocol`."""
        return [
            proto.strip()
            for val in self.request.headers.get_all("Sec-WebSocket-Protocol")
            for proto in val.split(",")
            if proto.strip()
        ]

    @property
    def accepted(self) -> bool:
        """Whether `101 Switching Protocols` has been sent."""
        return self._accepted

    @property
    def closed(self) -> bool:
        """Whether the connection is closing or closed."""
        return self._close_sent or self._closed

    def accept(self, subprotocol: str | None = None) -> None:
        """Send `101 Switching Protocols` to complete the WebSocket handshake."""
        with self._write_lock:
            if self._accepted:
                return
            if subprotocol is not None and subprotocol not in self.subprotocols:
                raise ValueError(
                    f"Subprotocol {subprotocol!r} was not offered by client"
                )
            lines = [
                "HTTP/1.1 101 Switching Protocols",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Accept: {self._accept_key}",
            ]
            if subprotocol is not None:
                lines.append(f"Sec-WebSocket-Protocol: {subprotocol}")
            self._wfile.write(
                ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
            )
            self._wfile.flush()
            self._accepted = True

    def send_text(self, text: str) -> None:
        """Send a UTF-8 text message synchronously (blocks until flushed).

        :raises WebSocketClosed: If the underlying socket write fails.
        """
        self._send_frame(_OP_TEXT, text.encode("utf-8"))

    def send_bytes(self, data: bytes) -> None:
        """Send a binary message synchronously (blocks until flushed).

        :raises WebSocketClosed: If the underlying socket write fails.
        """
        self._send_frame(_OP_BINARY, data)

    def ping(self, data: bytes = b"") -> None:
        """Send a Ping control frame (max 125 bytes)."""
        if len(data) > _MAX_CONTROL_PAYLOAD:
            raise ValueError("Control frame payload cannot exceed 125 bytes")
        self._send_frame(_OP_PING, data)

    def pong(self, data: bytes = b"") -> None:
        """Send a Pong control frame (max 125 bytes)."""
        if len(data) > _MAX_CONTROL_PAYLOAD:
            raise ValueError("Control frame payload cannot exceed 125 bytes")
        self._send_frame(_OP_PONG, data)

    def close(
        self, code: int = 1000, reason: str = "", *, force: bool = False
    ) -> None:
        """Send a Close frame if not already sent, and optionally abort socket."""
        if not self._accepted and not force:
            raise RuntimeError(
                "WebSocket is not accepted; raise HTTPError to reject it"
            )
        payload = b""
        if _is_valid_wire_close_code(code):
            reason_bytes = reason.encode("utf-8")
            while len(reason_bytes) > _MAX_CONTROL_PAYLOAD - 2:
                reason = reason[:-1]
                reason_bytes = reason.encode("utf-8")
            payload = struct.pack("!H", code) + reason_bytes

        # On forced shutdown, bound the wait for _write_lock so a stalled write
        # cannot hang shutdown; send Close best-effort and always shut down.
        acquired = (
            self._write_lock.acquire(timeout=0.1)
            if force
            else self._write_lock.acquire()
        )
        if acquired:
            try:
                if self._accepted and not self._close_sent and not self._closed:
                    self._close_sent = True
                    if self.close_code == 1005:
                        # Locally initiated close: report what we sent.
                        self.close_code, self.close_reason = code, reason
                    try:
                        self._write_frame_unlocked(_OP_CLOSE, payload)
                    except OSError:
                        pass
                    if not force:
                        # Bound the wait for the peer's Close from *any* thread.
                        timer = threading.Timer(5.0, self._abort)
                        timer.daemon = True
                        timer.start()
            finally:
                self._write_lock.release()

        if force:
            self._abort()

    def _abort(self) -> None:
        self._closed = True
        try:
            self._connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _linger(self, timeout: float = 2.0) -> None:
        """Half-close and drain so the peer receives our Close frame (no RST)."""
        try:
            self._connection.shutdown(socket.SHUT_WR)
        except OSError:
            return
        timer = threading.Timer(timeout, self._abort)
        timer.daemon = True
        timer.start()
        try:
            while self._rfile.read1(65536):
                pass
        except (OSError, ValueError):
            pass
        finally:
            timer.cancel()

    def recv(self) -> str | bytes | None:
        """Receive the next complete text/binary message, or `None` on close."""
        message_opcode: int | None = None
        buffer = bytearray()

        while True:
            fin, opcode, payload = self._read_frame()

            if opcode in _CONTROL_OPCODES:
                if opcode == _OP_PING:
                    if not self.closed:
                        self.pong(payload)
                elif opcode == _OP_CLOSE:
                    code, reason = self._parse_close_payload(payload)
                    if not self._close_sent:
                        self.close(code if code != 1005 else 1000, reason)
                    self.close_code = code
                    self.close_reason = reason
                    return None
                # Pong frames are ignored; control frames may interleave fragments.
                continue

            # After a local close(), discard data frames until peer Close.
            if self._close_sent:
                continue

            if opcode == _OP_CONTINUATION:
                if message_opcode is None:
                    raise _ProtocolError(1002, "Unexpected continuation frame")
            else:
                if message_opcode is not None:
                    raise _ProtocolError(
                        1002, "Expected continuation frame before new message"
                    )
                message_opcode = opcode

            if len(buffer) + len(payload) > self._max_message_bytes:
                raise _ProtocolError(1009, "Message too big")
            buffer.extend(payload)

            if fin:
                if message_opcode == _OP_TEXT:
                    try:
                        return buffer.decode("utf-8")
                    except UnicodeDecodeError as e:
                        raise _ProtocolError(1007, "Invalid UTF-8") from e
                return bytes(buffer)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        with self._write_lock:
            if not self._accepted:
                raise RuntimeError("WebSocket must be accepted before sending")
            if self._close_sent or self._closed:
                raise WebSocketClosed("WebSocket is closed")
            try:
                self._write_frame_unlocked(opcode, payload)
            except OSError as e:
                self._abort()
                raise WebSocketClosed(
                    f"Connection to {self.client_ip} lost"
                ) from e

    def _write_frame_unlocked(self, opcode: int, payload: bytes) -> None:
        """Encode and flush a single unmasked server-to-client frame."""
        first_byte = 0x80 | opcode  # FIN=1, RSV1-3=0
        length = len(payload)
        if length <= 125:
            header = struct.pack("!BB", first_byte, length)
        elif length <= 0xFFFF:
            header = struct.pack("!BBH", first_byte, 126, length)
        else:
            header = struct.pack("!BBQ", first_byte, 127, length)

        timer = threading.Timer(_WRITE_TIMEOUT, self._abort)
        timer.daemon = True
        timer.start()
        try:
            self._wfile.write(header + payload)
            self._wfile.flush()
        finally:
            timer.cancel()

    def _read_exact(self, count: int) -> bytes:
        if count == 0:
            return b""
        data = self._rfile.read(count)
        if len(data) < count:
            raise EOFError("Unexpected EOF reading WebSocket frame")
        return data

    def _read_frame(self) -> tuple[bool, int, bytes]:
        """Read and validate one RFC 6455 frame."""
        b1, b2 = self._read_exact(2)
        fin = bool(b1 & 0x80)
        if b1 & 0x70:
            raise _ProtocolError(1002, "Non-zero RSV bits without extension")
        opcode = b1 & 0x0F
        if opcode not in _DATA_OPCODES and opcode not in _CONTROL_OPCODES:
            raise _ProtocolError(1002, f"Unsupported opcode {opcode:#x}")

        masked = bool(b2 & 0x80)
        if not masked:
            raise _ProtocolError(1002, "Client frames must be masked")

        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._read_exact(2))
            if length < 126:
                raise _ProtocolError(1002, "Non-minimal 16-bit payload length")
        elif length == 127:
            (length,) = struct.unpack("!Q", self._read_exact(8))
            if (length >> 63) or length <= 0xFFFF:
                raise _ProtocolError(1002, "Non-minimal 64-bit payload length")

        if opcode in _CONTROL_OPCODES:
            if not fin:
                raise _ProtocolError(1002, "Control frames must not be fragmented")
            if length > _MAX_CONTROL_PAYLOAD:
                raise _ProtocolError(1002, "Control frame payload too large")
        elif length > self._max_message_bytes:
            raise _ProtocolError(1009, "Frame too big")

        mask = self._read_exact(4)
        payload = _unmask(self._read_exact(length), mask)
        return fin, opcode, payload

    @staticmethod
    def _parse_close_payload(payload: bytes) -> tuple[int, str]:
        if not payload:
            return 1005, ""
        if len(payload) == 1:
            raise _ProtocolError(1002, "Invalid 1-byte close payload")
        (code,) = struct.unpack("!H", payload[:2])
        if not _is_valid_wire_close_code(code):
            raise _ProtocolError(1002, f"Invalid close code {code}")
        try:
            reason = payload[2:].decode("utf-8")
        except UnicodeDecodeError as e:
            raise _ProtocolError(1007, "Invalid UTF-8 in close reason") from e
        return code, reason


class WebSocketHandler(abc.ABC):
    """Base class for WebSocket endpoints bound to a path template.

    Subclasses set `path` (e.g. `"/ws/{room}"`) and override any of:

    - :meth:`on_connect`: Inspect headers/cookies/query; raise :class:`HTTPError`
      *before* `ws.accept()` to reject. Calling `ws.accept()` is optional
      (auto-accepted on return if not called).
    - :meth:`on_message`: Handle incoming `str` (UTF-8 text frame) or `bytes`
      (binary frame); check with `isinstance(...)`. Unhandled exceptions close
      the socket with `1011`.
    - :meth:`on_close`: Cleanup hook called once after disconnect.

    By default `allowed_origins` enforces same-origin (`Origin` == `Host`) for
    browsers; set `allowed_origins = ("https://app.example",)` or
    `ANY_ORIGIN` to customize.

    Example::

        class ChatSocket(WebSocketHandler):
            path = "/ws/{room}"

            def on_connect(self, ws: WebSocket) -> None:
                if "session" not in ws.cookies:
                    raise HTTPError(401, "Unauthorized")
                room = ws.path_params["room"]
                ws.accept()
                ws.send_text(f"joined:{room}")
                SUBSCRIBERS.add(ws)

            def on_message(self, ws: WebSocket, message: str | bytes) -> None:
                if isinstance(message, str):
                    ws.send_text(f"echo: {message}")
                else:
                    ws.send_bytes(message)

            def on_close(self, ws: WebSocket, code: int, reason: str) -> None:
                SUBSCRIBERS.discard(ws)

        app.register_ws(None, ChatSocket())
    """

    path: str
    max_message_bytes: int = _MAX_MESSAGE_BYTES
    allowed_origins: Collection[str] | Literal["*"] | None = None
    """Browser origins allowed to connect:

    - `None` (default): same-origin only, i.e. `Origin` must match `Host`
    - a collection like `("https://example.com",)`: exactly these origins
    - `ANY_ORIGIN` (`"*"`): no check (only for public, cookie-free endpoints)

    Requests without an `Origin` header (non-browser clients) are always
    allowed; browsers always send it on WebSocket handshakes.
    """

    def on_connect(self, ws: WebSocket) -> None:
        """Validate upgrade request and accept the connection.

        Raise :class:`HTTPError` before calling `ws.accept()` to reject.
        """
        ws.accept()

    def on_message(self, ws: WebSocket, message: str | bytes) -> None:
        """Handle an incoming text (`str`) or binary (`bytes`) message."""

    def on_close(self, ws: WebSocket, code: int, reason: str) -> None:
        """Called once when the WebSocket connection closes."""


def _normalize_origin(origin: str) -> str:
    """Return `origin` as lowercase `scheme://host[:port]` without default port.

    :raises ValueError: If `origin` is not an http(s) origin (e.g. `"null"`).
    """
    split = urlsplit(origin.strip().lower())
    if (
        split.scheme not in _DEFAULT_PORTS
        or not split.hostname
        or split.username is not None
        or split.path.strip("/")
        or split.query
        or split.fragment
    ):
        raise ValueError(f"Invalid origin {origin!r}")
    netloc = split.netloc
    if split.port == _DEFAULT_PORTS[split.scheme]:
        netloc = netloc.rsplit(":", 1)[0]
    return f"{split.scheme}://{netloc}"


def _validate_allowed_origins(handler: WebSocketHandler) -> None:
    """Fail fast on misconfigured `allowed_origins` and normalize entries."""
    allowed = handler.allowed_origins
    if allowed is None or allowed == ANY_ORIGIN:
        return
    if isinstance(allowed, str):
        raise ValueError(
            f"{type(handler).__name__}.allowed_origins must be a collection "
            f"such as ({allowed!r},), not a single string"
        )
    handler.allowed_origins = frozenset(_normalize_origin(o) for o in allowed)


def _origin_allowed(
    ws: WebSocket, allowed: Collection[str] | str | None
) -> bool:
    """Check the handshake's `Origin` against the handler's policy."""
    origins = ws.headers.get_all("Origin")
    if not origins:
        return True  # not a browser; cross-site hijacking requires one
    if len(origins) != 1:
        return False
    if allowed == ANY_ORIGIN:
        return True
    try:
        origin = _normalize_origin(origins[0])
        if allowed is None:
            scheme = origin.split("://", 1)[0]
            return origin == _normalize_origin(
                f"{scheme}://{ws.headers.get('Host', '')}"
            )
    except ValueError:
        return False  # e.g. "null" from sandboxed iframes or file:// pages
    return origin in allowed


def serve_websocket(
    error_log: logging.Logger,
    ws: WebSocket,
    handler: WebSocketHandler,
) -> None:
    """Run the WebSocket lifecycle for an upgraded connection."""
    try:
        if not _origin_allowed(ws, handler.allowed_origins):
            error_log.warning(
                "Rejected WebSocket from origin %r for %s (Host %r, allowed: %s)",
                ws.headers.get("Origin"),
                ws.path,
                ws.headers.get("Host"),
                "same-origin"
                if handler.allowed_origins is None
                else sorted(handler.allowed_origins),
            )
            raise HTTPError(403, "Origin not allowed")
        try:
            handler.on_connect(ws)
        except WebSocketClosed as error:
            if ws._closed:
                raise  # handled below as 1006
            error_log.exception("Unhandled WebSocketClosed in %s", ws.path)
            if not ws.accepted:
                raise HTTPError(500) from error
            ws.close(1011, "Internal server error")
            ws._linger()
            return
        # pylint: disable=broad-exception-caught
        except Exception as error:
            if not ws.accepted:
                if isinstance(error, HTTPError):
                    raise  # intentional rejection
                error_log.exception(
                    "Unhandled error in WebSocket on_connect for %s", ws.path
                )
                raise HTTPError(500) from error
            error_log.exception(
                "Error after WebSocket accept for %s: %s", ws.path, error
            )
            ws.close(1011, "Internal server error")
            ws._linger()
            return
        if not ws.accepted:
            ws.accept()

        while True:
            message = ws.recv()
            if message is None:
                break
            try:
                handler.on_message(ws, message)
            except WebSocketClosed:
                if ws._closed:
                    raise  # handled below as 1006
                error_log.exception("Unhandled WebSocketClosed in %s", ws.path)
                ws.close(1011, "Internal server error")
                ws._linger()
                break
            # pylint: disable=broad-exception-caught
            except Exception as error:
                error_log.exception(
                    "Unhandled error in WebSocket %s: %s",
                    ws.path,
                    error,
                )
                ws.close(1011, "Internal server error")
                ws._linger()
                break
    except _ProtocolError as error:
        ws.close_code = error.code
        ws.close_reason = error.reason
        ws.close(error.code, error.reason)
        ws._linger()
    except (EOFError, OSError, WebSocketClosed):
        if ws.close_code == 1005:
            ws.close_code = 1006
    finally:
        if ws.accepted:
            try:
                handler.on_close(ws, ws.close_code, ws.close_reason)
            # pylint: disable=broad-exception-caught
            except Exception:
                error_log.exception(
                    "Error in WebSocket on_close for %s", ws.path
                )
