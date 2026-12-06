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


def call(method, path="/mcp", headers=None, body=None, timeout=10):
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

    delivered = False

    async def receive():
        # First the body; after that, behave like a client that gives up
        # after `timeout` seconds and disconnects (as Claude does). Without
        # this, an endless event stream would hang the test run.
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await anyio.sleep(timeout)
        return {"type": "http.disconnect"}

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


def test_request_log_shows_shape_but_never_arguments_or_secret(fake, caplog):
    fake.payloads["sleep_range"] = lambda *_a: []
    with caplog.at_level("INFO", logger="garmin-mcp"):
        r = rpc("tools/call", {"name": "get_sleep", "arguments": {"start_date": "2026-11-22", "end_date": "2026-11-23"},
                               "_meta": {"progressToken": "p1"}})
    assert r.status_code == 200 and fake.calls  # body still reached the tool after being logged
    text = caplog.text
    assert "rpc=request:tools/call(get_sleep) meta=['progressToken']" in text
    assert "mcp-protocol-version='2025-06-18'" in text
    assert "mcp response-start status=200" in text
    assert "finished=True" in text
    for leaked in ("2026-11-22", SECRET, "p1"):  # argument values, the secret, the token value
        assert leaked not in text


def test_describe_rpc_shapes():
    assert app._describe_rpc(b'{"jsonrpc":"2.0","method":"notifications/initialized"}') == \
        "notification:notifications/initialized"
    assert app._describe_rpc(b'{"jsonrpc":"2.0","id":3,"result":{}}') == "client-response"
    assert app._describe_rpc(b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]') == "batch request:ping"
    assert app._describe_rpc(b"not json") == "unparseable bytes=8"


# Protocol 2026-07-28, as Claude ("Claude-User") speaks it since late Nov 2026:
# no initialize; every request carries the version and client info in _meta.
MODERN = "2026-07-28"
MODERN_META = {"io.modelcontextprotocol/protocolVersion": MODERN,
               "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
               "io.modelcontextprotocol/clientCapabilities": {}}


def modern_rpc(method, params=None):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": {**(params or {}), "_meta": MODERN_META}})
    headers = {**MCP_HEADERS, "MCP-Protocol-Version": MODERN, "Mcp-Method": method,
               "Authorization": f"Bearer {SECRET}"}
    if params and "name" in params:
        headers["Mcp-Name"] = params["name"]  # the 2026 wire repeats the tool name as a header
    return call("POST", headers=headers, body=body, timeout=3)


def test_modern_discover_does_not_offer_change_notifications():
    caps = modern_rpc("server/discover").json()["result"]["capabilities"]
    assert not (caps.get("tools") or {}).get("listChanged")  # nothing to subscribe to


def test_modern_listen_is_refused_not_streamed():
    # The production hang: the SDK answered subscriptions/listen with an endless
    # text/event-stream, which on Lambda runs to the 29 s timeout. Our tools never
    # change at runtime, so the server must not serve listen at all.
    r = modern_rpc("subscriptions/listen", {"notifications": {"toolsListChanged": True}})
    assert r.headers["content-type"].startswith("application/json")
    assert r.json()["error"]["code"] == -32601  # method not found


def test_modern_tools_list_and_call_still_work(fake):
    assert len(modern_rpc("tools/list").json()["result"]["tools"]) == 14
    r = modern_rpc("tools/call", {"name": "get_hr_zones", "arguments": {}}).json()
    assert "result" in r and r["result"]["isError"] is False, r


def test_log_path_and_detail_mask_dates_ids_and_tokens():
    assert garmin_client.log_path("https://g.example/hrv-service/hrv/daily/2026-12-01/2026-12-06?x=1") == \
        "/hrv-service/hrv/daily/#-#-#/#-#-#"
    assert garmin_client.log_path("https://g.example/activity-service/activity/21234567890/details") == \
        "/activity-service/activity/#/details"
    detail = garmin_client.log_detail('{"error": "boom",\n "token": "eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl", '
                                      '"key": "' + "k" * 60 + '"}' + " pad" * 100)
    assert "eyJ" not in detail and "k" * 40 not in detail
    assert detail.startswith('{"error": "boom", "token": "<jwt>", "key": "<long-token>"}')
    assert len(detail) == 200


def _garmin_failure(status, body):
    url = "https://g.example/usersummary-service/usersummary/daily?calendarDate=2026-12-06"
    def fail(*_a):
        raise garmin_client.GarminAPIError(f"GET {url} -> HTTP {status}: {body}", status=status,
                                           path=garmin_client.log_path(url),
                                           detail=garmin_client.log_detail(body))
    return fail


def test_garmin_5xx_logs_path_and_detail_and_flags_tool_error(fake, caplog):
    # The 2026-12-06 outage: every Garmin call answered 500, every MCP response
    # was HTTP 200 with isError inside, and the logs showed only "status=500".
    jwt = "eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl"
    fake.payloads["daily_summary"] = _garmin_failure(500, f'{{"message": "Internal error", "echo": "{jwt}"}}')
    with caplog.at_level("INFO", logger="garmin-mcp"):
        r = rpc("tools/call", {"name": "get_daily_summary", "arguments": {"day": "2026-12-06"}})
    assert r.status_code == 200 and r.json()["result"]["isError"] is True
    text = caplog.text
    assert "garmin_error=http status=500 path=/usersummary-service/usersummary/daily detail=" in text
    assert "Internal error" in text
    assert "tool_error=True" in text
    for leaked in (jwt, "2026-12-06", "calendarDate"):  # token, date argument, query string
        assert leaked not in text


def test_garmin_4xx_logs_path_without_body(fake, caplog):
    fake.payloads["daily_summary"] = _garmin_failure(404, '{"message": "not found"}')
    with caplog.at_level("INFO", logger="garmin-mcp"):
        rpc("tools/call", {"name": "get_daily_summary", "arguments": {"day": "2026-12-06"}})
    assert "status=404 path=/usersummary-service/usersummary/daily" in caplog.text
    assert "not found" not in caplog.text and "detail=" not in caplog.text


def test_successful_tool_logs_tool_error_false(fake, caplog):
    with caplog.at_level("INFO", logger="garmin-mcp"):
        r = rpc("tools/call", {"name": "get_hr_zones", "arguments": {}})
    assert r.json()["result"]["isError"] is False
    assert "tool_error=False" in caplog.text and "tool_error=True" not in caplog.text
