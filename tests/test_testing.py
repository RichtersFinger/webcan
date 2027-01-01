"""Tests for module `webcan.testing`."""

import logging
import unittest

from ..handlers import Handler
from ..models import HTTPError, Request, Response
from ..server import App
from ..testing import TestClient
from ..websockets import WebSocket, WebSocketHandler


_LOGGER = logging.getLogger("webcan.test_testing")
_LOGGER.addHandler(logging.NullHandler())
_LOGGER.propagate = False


class _Inspect(Handler):
    path = "/inspect"

    def get(self, request: Request) -> Response:
        return Response.json(
            {"query": request.query, "header": request.headers.get("X-Token")}
        )

    def post(self, request: Request) -> Response:
        return Response.json(
            {"received": request.json(), "content_type": request.content_type}
        )


class _Named(Handler):
    path = "/items/{name}"

    def get(self, request: Request) -> Response:
        return Response.text(request.path_params["name"])


class TestClientBehaviour(unittest.TestCase):
    """Tests for `TestClient` request building and response capture."""

    def setUp(self):
        app = App()
        app.register(None, _Inspect())
        self.client = TestClient(app)

    def test_query_and_headers_are_forwarded(self):
        """`TestClient.get` parses the query string and forwards headers."""
        response = self.client.get("/inspect?a=1", headers={"X-Token": "t"})
        self.assertEqual(response.json(), {"query": {"a": "1"}, "header": "t"})

    def test_json_payload_sets_content_type(self):
        """`TestClient.request` encodes `json` and sets the content type."""
        response = self.client.post("/inspect", json={"k": 1})
        self.assertEqual(
            response.json(),
            {"received": {"k": 1}, "content_type": "application/json"},
        )

    def test_body_and_json_are_mutually_exclusive(self):
        """`TestClient.request` rejects passing both `body` and `json`."""
        with self.assertRaises(ValueError):
            self.client.post("/inspect", body=b"x", json={})

    def test_response_headers_are_case_insensitive(self):
        """`TestResponse.headers` supports case-insensitive lookup."""
        response = self.client.get("/inspect")
        self.assertEqual(response.headers["content-type"], "application/json")


class TestClientPathHandling(unittest.TestCase):
    """Tests that `TestClient` forwards the raw path, matching the server."""

    def setUp(self):
        app = App()
        app.register(None, _Named())
        self.client = TestClient(app)

    def test_percent_encoded_segment_is_unquoted_once(self):
        """The client leaves decoding to the router (no double-unquote)."""
        response = self.client.get("/items/a%2Fb")
        self.assertEqual((response.status, response.text), (200, "a/b"))


class _ChatSocket(WebSocketHandler):
    path = "/ws/{room}"

    def __init__(self) -> None:
        self.closed: list[tuple[int, str]] = []

    def on_connect(self, ws: WebSocket) -> None:
        if ws.query.get("deny") == "1":
            raise HTTPError(403, "Forbidden")
        ws.accept()
        ws.send_text(f"joined:{ws.path_params['room']}")

    def on_message(self, ws: WebSocket, message: str | bytes) -> None:
        if message == "crash":
            raise RuntimeError("boom")
        if isinstance(message, str):
            ws.send_text(message.upper())
        else:
            ws.send_bytes(message)

    def on_close(self, ws: WebSocket, code: int, reason: str) -> None:
        self.closed.append((code, reason))


class TestClientWebSocket(unittest.TestCase):
    """Tests for synchronous, socket-free `TestClient.open_websocket`."""

    def setUp(self):
        self.handler = _ChatSocket()
        app = App(log=_LOGGER, access_log=_LOGGER, error_log=_LOGGER)
        app.register_ws(None, self.handler)
        self.client = TestClient(app)

    def test_websocket_lifecycle_and_messages(self):
        """`TestClient.open_websocket` supports connect, send/receive, and close."""
        with self.client.open_websocket("/ws/lobby") as ws:
            self.assertEqual(ws.receive(), "joined:lobby")
            ws.send("hello")
            self.assertEqual(ws.receive(), "HELLO")
            ws.send(b"\x01\x02")
            self.assertEqual(ws.receive(), b"\x01\x02")
        self.assertEqual(self.handler.closed, [(1000, "")])

    def test_websocket_rejections_and_errors(self):
        """Missing routes, bad origins, `on_connect` rejections, and `on_message`
        crashes behave like the server lifecycle."""
        with self.assertRaises(HTTPError) as ctx:
            self.client.open_websocket("/missing")
        self.assertEqual(ctx.exception.status, 404)

        with self.assertRaises(HTTPError) as ctx:
            self.client.open_websocket("/ws/a?deny=1")
        self.assertEqual(ctx.exception.status, 403)

        with self.assertRaises(HTTPError) as ctx:
            self.client.open_websocket(
                "/ws/a", headers={"Origin": "https://evil.com"}
            )
        self.assertEqual(ctx.exception.status, 403)

        with self.client.open_websocket("/ws/a") as ws:
            ws.receive()
            ws.send("crash")
            self.assertTrue(ws.closed)
        self.assertEqual(self.handler.closed[-1], (1011, "Internal server error"))
