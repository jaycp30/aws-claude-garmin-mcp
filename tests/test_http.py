"""HTTP-level behaviour of the deployed ASGI app: auth, /health, 405, and the
per-request Garmin deadline reaching the tool. Runs the real app in-process
through a minimal ASGI driver, with FakeGarmin in place of the Garmin API."""
import json
import time

import anyio
import anyio.from_thread
import pytest

import app
import garmin_client
from mcp.server.mcpserver.exceptions import ToolError

SECRET = "test-secret-not-real"  # set by conftest before app was imported
MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": "2025-06-18"}


class Response:
    def __init__(self, status, headers, body):
        self.status_code = status
        self.headers = {k.decode().lower(): v.decode() for k, v in headers}
        self.body = body

    def json(self):
        return json.loads(self.body)


@pytest.fixture(scope="module", autouse=True)
def server():
    """Start the app's lifespan (MCP session manager) once for the module.

    The session manager can only be started once per process, so it runs in a
    background event-loop thread (an anyio portal) shared by every test here.
    """
    global _portal
    with anyio.from_thread.start_blocking_portal() as portal:
        with portal.wrap_async_context_manager(app._mcp_app.router.lifespan_context(app._mcp_app)):
            _portal = portal
            yield
    _portal = None


_portal = None


def call(method, path="/mcp", headers=None, body=None):
    """Run one request through the full ASGI app (no HTTP library needed)."""
    payload = (body or "").encode()
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
                   + [(b"host", b"test"), (b"content-length", str(len(payload)).encode())],
        "client": ("127.0.0.1", 1), "server": ("test", 80),
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    async def send(message):
        sent.append(message)

    _portal.call(app.app, scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body_bytes = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return Response(start["status"], start.get("headers", []), body_bytes)


def rpc(method, params, secret=SECRET):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    return call("POST", headers={**MCP_HEADERS, "Authorization": f"Bearer {secret}"}, body=body)


def test_health_needs_no_auth():
    r = call("GET", "/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


@pytest.mark.parametrize("auth", [None, "Bearer wrong", f"bearer {SECRET}", SECRET])
def test_bad_or_missing_secret_is_401(auth):
    headers = {**MCP_HEADERS, **({"Authorization": auth} if auth else {})}
    r = call("POST", headers=headers, body="{}")
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("method", ["GET", "DELETE", "PUT"])
def test_authenticated_non_post_is_405(method):
    r = call(method, headers={"Authorization": f"Bearer {SECRET}"})
    assert r.status_code == 405 and r.headers["allow"] == "POST"


def test_unauthenticated_get_is_401_not_405():
    assert call("GET").status_code == 401  # auth first: method handling reveals nothing


def test_tool_call_runs_with_request_deadline(fake):
    seen = {}

    def zones():
        seen["deadline"] = garmin_client._deadline.get()
        return []

    fake.payloads["hr_zones"] = zones
    r = rpc("tools/call", {"name": "get_hr_zones", "arguments": {}})
    assert r.status_code == 200
    remaining = seen["deadline"] - time.monotonic()
    assert 0 < remaining <= app.REQUEST_BUDGET_SECONDS  # set by the middleware, inherited by the tool thread


def test_call_timeout_uses_remaining_budget():
    with garmin_client.request_deadline(5):
        assert garmin_client._call_timeout() <= 5
    with garmin_client.request_deadline(60):
        assert garmin_client._call_timeout() == garmin_client.HTTP_TIMEOUT_SECONDS
    assert garmin_client._call_timeout() == garmin_client.HTTP_TIMEOUT_SECONDS  # no deadline (CLI)


def test_out_of_time_fails_cleanly_before_calling_garmin(fake):
    with garmin_client.request_deadline(0):
        with pytest.raises(garmin_client.GarminDeadlineError):
            garmin_client._call_timeout()

    def slow(*_a):
        raise garmin_client.GarminDeadlineError("timed out")

    fake.payloads["daily_summary"] = slow
    with pytest.raises(ToolError, match="responding slowly"):
        app.get_daily_summary("2026-11-29")


def test_budget_fits_inside_lambda_timeout():
    template = open(app.__file__.replace("server/app.py", "template.yaml")).read()
    lambda_timeout = int(template.split("Timeout:")[1].split()[0])
    assert app.REQUEST_BUDGET_SECONDS + 3 <= lambda_timeout
    assert garmin_client.HTTP_TIMEOUT_SECONDS < app.REQUEST_BUDGET_SECONDS
