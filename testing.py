"""In-process test client that exercises the full dispatch pipeline without
sockets.
"""

import json as jsonlib
from collections import deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .models import Headers, HTTPError, Request
from .server import App
from .websockets import (
    WebSocket,
    WebSocketClosed,
    WebSocketHandler,
    _origin_allowed,
)


@dataclass
class TestResponse:
    """Fully buffered response captured by :class:`TestClient`."""

    status: int
    headers: Headers
    body: bytes

    @property
    def text(self) -> str:
        """Body decoded as UTF-8."""
        return self.body.decode("utf-8")

    def json(self) -> Any:
        """Body parsed as JSON."""
        return jsonlib.loads(self.body)


class TestWebSocketClient(WebSocket):
    """In-process, socket-free WebSocket used by
    :meth:`TestClient.open_websocket`.
    """

    def __init__(
        self,
        *,
        app: App,
        request: Request,
        handler: WebSocketHandler,
    ) -> None:
        super().__init__(
            request=request,
            accept_key="",
            rfile=None,
            wfile=None,
            connection=None,
            max_message_bytes=handler.max_message_bytes,
        )
        self._app = app
        self._handler = handler
        self._outgoing: deque[str | bytes] = deque()
        self.accepted_subprotocol: str | None = None

    def accept(self, subprotocol: str | None = None) -> None:
        """Mark the connection accepted without writing to a socket."""
        if self._accepted:
            return
        if subprotocol is not None and subprotocol not in self.subprotocols:
            raise ValueError(
                f"Subprotocol {subprotocol!r} was not offered by client"
            )
        self.accepted_subprotocol = subprotocol
        self._accepted = True

    def send_text(self, text: str) -> None:
        """Record an outgoing text message for :meth:`receive`."""
        if not self._accepted:
            raise RuntimeError("WebSocket must be accepted before sending")
        if self.closed:
            raise WebSocketClosed("WebSocket is closed")
        self._outgoing.append(text)

    def send_bytes(self, data: bytes) -> None:
        """Record an outgoing binary message for :meth:`receive`."""
        if not self._accepted:
            raise RuntimeError("WebSocket must be accepted before sending")
        if self.closed:
            raise WebSocketClosed("WebSocket is closed")
        self._outgoing.append(data)

    def ping(self, data: bytes = b"") -> None:
        """Validate and ignore a Ping frame in-process."""
        if len(data) > 125:
            raise ValueError("Control frame payload cannot exceed 125 bytes")
        if not self._accepted:
            raise RuntimeError("WebSocket must be accepted before sending")

    def pong(self, data: bytes = b"") -> None:
        """Validate and ignore a Pong frame in-process."""
        if len(data) > 125:
            raise ValueError("Control frame payload cannot exceed 125 bytes")
        if not self._accepted:
            raise RuntimeError("WebSocket must be accepted before sending")

    def close(
        self, code: int = 1000, reason: str = "", *, force: bool = False
    ) -> None:
        """Close the in-process WebSocket and invoke `handler.on_close` once."""
        if not self._accepted:
            if force:
                return
            raise RuntimeError(
                "WebSocket is not accepted; raise HTTPError to reject it"
            )
        if self._close_sent or self._closed:
            return
        self._close_sent = True
        if self.close_code == 1005:
            self.close_code, self.close_reason = code, reason
        try:
            self._handler.on_close(self, self.close_code, self.close_reason)
        # pylint: disable=broad-exception-caught
        except Exception:
            self._app.error_log.exception(
                "Error in WebSocket on_close for %s", self.path
            )

    def send(self, message: str | bytes) -> None:
        """Deliver a client message synchronously to `handler.on_message`."""
        if self.closed:
            raise RuntimeError("WebSocket is closed")
        try:
            self._handler.on_message(self, message)
        # pylint: disable=broad-exception-caught
        except Exception as error:
            self._app.error_log.exception(
                "Unhandled error in WebSocket %s: %s", self.path, error
            )
            self.close(1011, "Internal server error")

    def send_json(self, data: Any) -> None:
        """Serialize `data` as JSON and deliver it to `handler.on_message`."""
        self.send(jsonlib.dumps(data))

    def receive(self) -> str | bytes:
        """Return the next message sent by the handler, or raise `EOFError`."""
        if not self._outgoing:
            raise EOFError("No WebSocket messages available")
        return self._outgoing.popleft()

    def receive_json(self) -> Any:
        """Pop the next outgoing message and parse it as JSON."""
        return jsonlib.loads(self.receive())

    def __enter__(self) -> "TestWebSocketClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class TestClient:
    """Drives an :class:`App` in-process without sockets for fast,
    deterministic tests.

    Example::

        client = TestClient(app)
        resp = client.post("/users", json={"name": "Ada"})
        with client.open_websocket("/ws/lobby") as ws:
            ws.send("hello")
            assert ws.receive() == "HELLO"

    :param app: The application under test.
    """

    def __init__(self, app: App):
        self._app = app

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | str | None = None,
        json: Any = None,
    ) -> TestResponse:
        """Perform a request against the app.

        :param method: HTTP method name.
        :param path: Request path, optionally with a query string.
        :param headers: Request headers.
        :param body: Raw request body (bytes or UTF-8 encoded string).
        :param json: JSON payload; sets `Content-Type: application/json`.
        :raises ValueError: If both `body` and `json` are given.
        """
        if body is not None and json is not None:
            raise ValueError("Provide either 'body' or 'json', not both")

        header_items = dict(headers or {})
        payload = b""
        if json is not None:
            payload = jsonlib.dumps(json).encode("utf-8")
            header_items.setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            payload = body.encode("utf-8")
        elif body is not None:
            payload = body

        split = urlsplit(path)
        request = Request(
            method=method.upper(),
            path=split.path,
            query_string=split.query,
            headers=Headers(header_items),
            content_length=len(payload),
            _body=payload,
        )
        response = self._app.dispatch(request)

        drained = (
            b"" if method.upper() == "HEAD" else b"".join(response.iter_body())
        )
        return TestResponse(
            status=response.status,
            headers=Headers(response.headers),
            body=drained,
        )

    def get(self, path: str, **kwargs: Any) -> TestResponse:
        """Perform a GET request; forwards keyword arguments to
        :meth:`request`.
        """
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> TestResponse:
        """Perform a POST request; forwards keyword arguments to
        :meth:`request`.
        """
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> TestResponse:
        """Perform a PUT request; forwards keyword arguments to
        :meth:`request`.
        """
        return self.request("PUT", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> TestResponse:
        """Perform a PATCH request; forwards keyword arguments to
        :meth:`request`.
        """
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> TestResponse:
        """Perform a DELETE request; forwards keyword arguments to
        :meth:`request`.
        """
        return self.request("DELETE", path, **kwargs)

    def head(self, path: str, **kwargs: Any) -> TestResponse:
        """Perform a HEAD request; forwards keyword arguments to
        :meth:`request`.
        """
        return self.request("HEAD", path, **kwargs)

    def options(self, path: str, **kwargs: Any) -> TestResponse:
        """Perform an OPTIONS request; forwards keyword arguments to
        :meth:`request`.
        """
        return self.request("OPTIONS", path, **kwargs)

    def open_websocket(
        self, path: str, *, headers: dict[str, str] | None = None
    ) -> TestWebSocketClient:
        """Open a synchronous, socket-free WebSocket session against `path`.

        :raises HTTPError: If the route is missing, Origin is rejected, or
            `on_connect` rejects before `ws.accept()`.
        """
        split = urlsplit(path)
        resolution = self._app._ws_router.resolve(split.path)
        handler = resolution.handlers["GET"]
        request = Request(
            method="GET",
            path=split.path,
            query_string=split.query,
            headers=Headers(headers or {}),
            path_params=resolution.path_params,
        )
        ws = TestWebSocketClient(app=self._app, request=request, handler=handler)
        if not _origin_allowed(ws, handler.allowed_origins):
            raise HTTPError(403, "Origin not allowed")
        try:
            handler.on_connect(ws)
        # pylint: disable=broad-exception-caught
        except Exception as error:
            if not ws.accepted:
                if isinstance(error, HTTPError):
                    raise
                self._app.error_log.exception(
                    "Unhandled error in WebSocket on_connect for %s", ws.path
                )
                raise HTTPError(500) from error
            self._app.error_log.exception(
                "Error after WebSocket accept for %s: %s", ws.path, error
            )
            ws.close(1011, "Internal server error")
            return ws
        if not ws.accepted:
            ws.accept()
        return ws
