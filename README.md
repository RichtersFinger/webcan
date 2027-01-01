 ![Tests](https://github.com/RichtersFinger/webcan/actions/workflows/tests.yml/badge.svg?branch=main)

# WebCan

Simple, stdlib-only, threaded HTTP micro-framework.
Zero runtime dependencies and easy to use as git submodule/drop-in package.

## Usage as a git submodule

The repository root is the package; internal imports are relative, so the
import name equals the submodule directory name:

```bash
# ssh
git submodule add git@github.com:RichtersFinger/webcan.git webcan
# http
git submodule add https://github.com/RichtersFinger/webcan webcan
```


## Full demo app

```python
"""Example application demonstrating the WebCan framework."""

import json
import logging
import threading
from pathlib import Path

from webcan import (
    App,
    Handler,
    HTTPError,
    Request,
    Response,
    WebSocket,
    WebSocketClosed,
    WebSocketHandler,
    run_dev,
)


USERS: dict[str, dict[str, str]] = {
    "1": {"id": "1", "name": "Ada Lovelace"},
    "2": {"id": "2", "name": "Alan Turing"},
}
SUBSCRIBERS: set[WebSocket] = set()
SUBSCRIBERS_LOCK = threading.Lock()


def notify_users(event: str, user: dict[str, str]) -> None:
    """Broadcast a user-change event to all connected WebSocket clients.

    Runs synchronously in the calling request thread; offload to a background
    thread if slow clients must not delay HTTP responses.
    """
    payload = json.dumps({"event": event, "user": user})
    with SUBSCRIBERS_LOCK:
        clients = list(SUBSCRIBERS)
    for ws in clients:
        try:
            ws.send_text(payload)
        except WebSocketClosed:
            pass  # reader thread will run on_close and unsubscribe


class UserListHandler(Handler):
    """Collection endpoint: list and create users."""

    path = "/users"

    def get(self, request: Request) -> Response:
        return Response.json(list(USERS.values()))

    def post(self, request: Request) -> Response:
        data = request.json()
        if not isinstance(data, dict) or "name" not in data:
            raise HTTPError(400, "Expected a JSON object with a 'name' field")
        user_id = str(max((int(key) for key in USERS), default=0) + 1)
        user = {"id": user_id, "name": str(data["name"])}
        USERS[user_id] = user
        notify_users("created", user)
        return Response.json(user, status=201)


class UserHandler(Handler):
    """Single-user endpoint with a path placeholder."""

    path = "/users/{user_id}"

    def get(self, request: Request) -> Response:
        user = USERS.get(request.path_params["user_id"])
        if user is None:
            raise HTTPError(404, "Unknown user")
        return Response.json(user)

    def delete(self, request: Request) -> Response:
        user = USERS.pop(request.path_params["user_id"], None)
        if user is None:
            raise HTTPError(404, "Unknown user")
        notify_users("deleted", user)
        return Response.no_content()


class UserEventsSocket(WebSocketHandler):
    """WebSocket endpoint streaming user creation/deletion notifications."""

    path = "/ws/users"

    def on_connect(self, ws: WebSocket) -> None:
        ws.accept()
        with SUBSCRIBERS_LOCK:
            SUBSCRIBERS.add(ws)

    def on_close(self, ws: WebSocket, code: int, reason: str) -> None:
        with SUBSCRIBERS_LOCK:
            SUBSCRIBERS.discard(ws)


def create_app() -> App:
    """Build and configure the demo application."""
    app_ = App()
    app_.register(None, UserListHandler())
    app_.register(None, UserHandler())
    app_.register_ws(None, UserEventsSocket())

    static_dir = Path("public")
    if static_dir.is_dir():
        app_.serve_static("/", static_dir / "index.html")
        app_.serve_static("/", static_dir)
    return app_


app = create_app()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Dev entry point with hot reload; use app.run(host, port) directly
    # in production.
    run_dev(app, port=8000, reload=True, watch_paths=["main.py"])
    # app.run(host="0.0.0.0", port=8000)
```

## What it offers (and what it doesn't)

Offers:
- HTTP/1.1 with keep-alive, threaded connection handling
- Class-based handlers with path templates (`/users/{id}`, `{path:multisegment}`)
- Automatic HEAD and OPTIONS
- JSON / text / redirect / file responses, streamed bodies
- Static file serving with ETag, Last-Modified, conditional GET and byte ranges
- Strict request parsing (rejects chunked bodies, header folding, oversized input)
- Hot-reload dev server
- RFC 6455 WebSockets (text/binary, ping/pong, close handshake, fragmentation, origin checks)
- a socket-free test client
- Zero runtime dependencies

Doesn't:
- No HTTPS/TLS (put it behind a reverse proxy)
- No HTTP/2
- No async
- No middleware, sessions, templating, ORM or auth

## For developers

This sections provides a starting point for future development.

### The building blocks

- **`models.py`**, HTTP "primitives"
  - `Request`, `Response`,`Headers`, and `HTTPError`
  - essentially these are data records with a bit of convenience like `JSON`-handling.
- **`handlers.py`**
  - a `Handler` describes an API-resource.
  - defines a path template `path`
  - defines all required HTTP verbs `GET`, `POST`, .. (overriding methods `get`, `post`, ...)
  - `StaticHandler` is a built-in handler to serve files or directory trees, including conditional `GET` (ETag / Last-Modified) and single byte-range requests.
- **`routing.py`**
  - `Route` compiles a path template like `/users/{user_id}` into a regex.
  - `Router` keeps the registry and resolves a path to a `RoutingResult` (handlers-by-method + extracted path params).
  - First matching route wins, by insertion order.
- **`server.py`**, wiring:
  - `App` ties registration, routing and dispatch together.
  - internal `_AppRequestHandler` is the HTTP/1.1 parser that interacts directly with the socket; all of the wire-level logic (parsing, header writing, connection handling) is done here
  - `_Server` is a threaded TCP server
- **`runner.py`**
  - contains `load_app("module:attr")` and the hot-reload dev supervisor (through `run_dev`).
  - reloading works by re-spawning the process as a child passing along settings as environment variables
- **`testing.py`**, `TestClient` drives an `App` through `dispatch` directly, no sockets involved.
  Intended for fast, deterministic tests of the app's handler-wiring.
- **`websockets.py`**, `WebSocket`, `WebSocketHandler`, and `serve_websocket` implementing RFC 6455 framing and connection lifecycle.

### Runtime view: a normal request

Below is a brief overview for information flow during a request:

```
# loops per keep-alive connection
_AppRequestHandler.handle()
  |  # returns whether to keep alive
  └─ _AppRequestHandler._serve_next_request()
       ├─ _AppRequestHandler._read_request()
       |  # never raises
       ├─ App.dispatch(request)
       │    └─ App._handle(request)
       │         ├─ Router.resolve(path)
       │         │    └─ Route.match(path)
       │         └─ Handler.handle(request)
       │              └─ handler.get/post/...
       └─ _AppRequestHandler._send_response
```

### Running the framework tests

Run discovery from the parent directory of the package:

```bash
python3 -m unittest discover webcan/tests -t .
```

Or a subset as, e.g.,
```bash
python3 -m unittest webcan.tests.test_server_wire.TestBodyAndSmuggling
```

Or use Docker through the provided `Makefile` target `test`.

### Building

Run the build in Docker with
```bash
make build
```
