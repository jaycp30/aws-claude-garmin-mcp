"""
Remote MCP server exposing read-only Garmin Connect data to Claude.

Request path:
  Claude (any client) -> Anthropic cloud -> API Gateway -> this ASGI app (uvicorn,
  via the Lambda Web Adapter) -> BearerAuth -> MCP streamable-HTTP handler -> tool
  -> garmin_client -> Garmin Personal API

Design notes:
  * Stateless JSON mode: every MCP request is independent (no session kept in
    memory), which is what Lambda needs, since any request may land on a fresh
    execution environment.
  * Auth is a single shared secret sent by Claude as "Authorization: Bearer ...",
    configured in the custom connector's "Request headers". We deliberately do
    NOT use the SDK's OAuth plumbing, which would advertise OAuth discovery
    metadata and make Claude attempt an OAuth login we don't run.
  * Tool output is trimmed: no GPS coordinates, names or photo URLs, and no
    per-minute arrays. That keeps answers small and avoids sending more
    personal data to the model than a question needs.
  * Calendar days are computed in USER_TIMEZONE, not the server clock (UTC on
    Lambda), because Garmin files data under the watch's local date.

Configuration (environment variables):
  MCP_BEARER_SECRET / MCP_BEARER_SECRET_PARAM   the connector secret, or the SSM parameter name holding it
  GARMIN_API_KEY    / GARMIN_API_KEY_PARAM      the Garmin key, or the SSM parameter name holding it
  USER_TIMEZONE                                 IANA zone for "today" (default Asia/Manila)
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

import fit_timeseries
from garmin_client import GarminAPIError, GarminClient, GarminDeadlineError, request_deadline

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
log = logging.getLogger("garmin-mcp")

USER_TZ = ZoneInfo(os.environ.get("USER_TIMEZONE", "Asia/Manila"))
DEFAULT_RANGE_DAYS = 7
# Total time all Garmin calls in one MCP request may take. Lambda stops at 29 s
# (template.yaml); the rest is headroom for parsing and sending a clean error.
REQUEST_BUDGET_SECONDS = 24


# Secrets: env var for local runs, SSM Parameter Store on Lambda.

def load_secret(name: str) -> str:
    """Return secret `name` from the env var of that name, else from SSM.

    For SSM, the env var `<name>_PARAM` holds the parameter name. boto3 ships
    with the Lambda runtime, so it's imported only when actually needed.
    """
    direct = os.environ.get(name, "").strip()
    if direct:
        return direct
    param = os.environ.get(f"{name}_PARAM", "").strip()
    if not param:
        raise RuntimeError(f"Set {name} (local) or {name}_PARAM (SSM parameter name).")
    import boto3

    resp = boto3.client("ssm").get_parameter(Name=param, WithDecryption=True)
    value = resp["Parameter"]["Value"].strip()
    if not value:
        raise RuntimeError(f"SSM parameter {param} is empty.")
    return value


# Auth: constant-time bearer check in front of everything except /health.

class BearerAuth:
    """Pure-ASGI middleware: reject any HTTP request without the right bearer secret.

    hmac.compare_digest takes the same time whether the first or last character
    differs, so response timing can't be used to guess the secret one
    character at a time.
    """

    def __init__(self, app: Any, secret: str) -> None:
        self.app = app
        self._expected = f"Bearer {secret}".encode()

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        # Lifespan events (startup/shutdown) carry no headers; pass them through.
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Unauthenticated liveness probe for the Lambda Web Adapter. It reveals nothing.
        if scope["path"] == "/health":
            await _send_json(send, 200, {"status": "ok"})
            return

        headers = dict(scope.get("headers") or [])
        presented = headers.get(b"authorization", b"")
        if not hmac.compare_digest(presented, self._expected):
            log.warning("auth rejected path=%s", scope["path"])
            await _send_json(send, 401, {"error": "unauthorized"}, extra=[(b"www-authenticate", b"Bearer")])
            return

        # Only POST carries MCP messages here. Left to the SDK, a GET opens a
        # long-lived server-to-client event stream even in stateless mode; on
        # Lambda that hangs until the 29s timeout (seen in production on
        # 2026-11-29). The MCP spec says a server without that stream MUST
        # answer GET with 405, and DELETE (session teardown) is meaningless
        # with no sessions, so both get 405.
        if scope.get("method") != "POST":
            await _send_json(send, 405, {"error": "method not allowed"}, extra=[(b"allow", b"POST")])
            return

        # One time budget for every Garmin call this request makes (see garmin_client).
        with request_deadline(REQUEST_BUDGET_SECONDS):
            await _logged(self.app, scope, receive, send, headers)


# Request diagnostics: one line in, one line out, no arguments or bodies.

# Headers worth seeing when a client misbehaves. None of them can carry the
# secret (that's `authorization`, deliberately absent) or health data.
_DIAG_HEADERS = (b"accept", b"content-type", b"mcp-protocol-version", b"user-agent")


def _describe_rpc(body: bytes) -> str:
    """Summarize a JSON-RPC body by shape only: method names, whether ids are
    present, and the tool name for tools/call. Never arguments or results."""
    try:
        msg = json.loads(body)
    except ValueError:
        return f"unparseable bytes={len(body)}"
    msgs = msg if isinstance(msg, list) else [msg]
    parts = []
    for m in msgs:
        if not isinstance(m, dict):
            parts.append("non-object")
            continue
        if "method" in m:
            kind = "request" if "id" in m else "notification"
            label = f"{kind}:{m['method']}"
            params = m.get("params")
            if m["method"] == "tools/call" and isinstance(params, dict):
                label += f"({params.get('name')})"
            if isinstance(params, dict) and isinstance(params.get("_meta"), dict):
                label += f" meta={sorted(params['_meta'])}"
        else:
            # A client answering a server request, e.g. a sampling or elicitation reply.
            label = "client-response" if ("result" in m or "error" in m) else "unknown"
        parts.append(label)
    return ("batch " if isinstance(msg, list) else "") + ",".join(parts)


# "isError":true is the last field of a tool result, so the response's final
# bytes are enough to spot it. An escaped copy inside a tool's text content
# reads \"isError\" and does not match.
_TAIL_BYTES = 256
_IS_ERROR = re.compile(rb'"isError"\s*:\s*true')


async def _logged(app_: Any, scope: dict, receive: Any, send: Any, headers: dict) -> None:
    """Run one MCP request, logging what it was and how the response went.

    The body is read up front (MCP requests are small JSON) so its method can
    be logged BEFORE the app runs: a request that hangs until Lambda kills it
    never reaches the closing line, so the opening line is the evidence. The
    buffered messages are then replayed to the app unchanged, and any later
    receive() (e.g. waiting for a disconnect) goes to the real channel.
    """
    started = time.monotonic()
    buffered = []
    body = b""
    while True:
        message = await receive()
        buffered.append(message)
        if message["type"] != "http.request":
            break
        body += message.get("body", b"")
        if not message.get("more_body", False):
            break

    hdrs = " ".join(f"{h.decode()}={headers[h].decode(errors='replace')!r}" for h in _DIAG_HEADERS if h in headers)
    flags = [name for name in (b"mcp-session-id", b"last-event-id") if name in headers]
    log.info("mcp request rpc=%s %s%s", _describe_rpc(body), hdrs,
             "".join(f" has-{f.decode()}" for f in flags))

    async def replay() -> dict:
        return buffered.pop(0) if buffered else await receive()

    status, ctype, chunks, size, finished = None, None, 0, 0, False
    tail = b""  # last bytes of the response body, where the SDK writes "isError"

    async def watch(message: dict) -> None:
        nonlocal status, ctype, chunks, size, finished, tail
        if message["type"] == "http.response.start":
            status = message["status"]
            ctype = dict(message.get("headers") or []).get(b"content-type", b"").decode()
            # Logged as it happens: if the body then never finishes, this line
            # shows the response had already started (and as what).
            log.info("mcp response-start status=%s content-type=%s after=%.2fs",
                     status, ctype, time.monotonic() - started)
        elif message["type"] == "http.response.body":
            chunks += 1
            size += len(message.get("body", b""))
            tail = (tail + message.get("body", b""))[-_TAIL_BYTES:]
            finished = not message.get("more_body", False)
        await send(message)

    try:
        await app_(scope, replay, watch)
    finally:
        # A failed tool still returns HTTP 200: the failure is "isError": true
        # inside the JSON-RPC result. Without this flag, a connector whose every
        # Garmin call fails looks perfectly healthy in this line.
        tool_error = bool(_IS_ERROR.search(tail))
        log.info("mcp done status=%s content-type=%s chunks=%d bytes=%d finished=%s tool_error=%s duration=%.2fs",
                 status, ctype, chunks, size, finished, tool_error, time.monotonic() - started)


async def _send_json(send: Any, status: int, body: dict, extra: list | None = None) -> None:
    payload = json.dumps(body).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers + (extra or [])})
    await send({"type": "http.response.body", "body": payload})


# Helpers: dates in the user's time zone, Garmin client reuse, safe errors.

def today_local() -> date:
    return datetime.now(USER_TZ).date()


def parse_range(start_date: str | None, end_date: str | None, default_days: int = DEFAULT_RANGE_DAYS) -> tuple[date, date]:
    """Turn optional 'YYYY-MM-DD' strings into a date range ending today by default."""
    try:
        end = date.fromisoformat(end_date) if end_date else today_local()
        start = date.fromisoformat(start_date) if start_date else end - timedelta(days=default_days - 1)
    except ValueError:
        raise ToolError("Dates must be in YYYY-MM-DD format.") from None
    if start > end:
        raise ToolError("start_date must be on or before end_date.")
    return start, end


def parse_day(value: str | None, field: str) -> date | None:
    """Parse one optional 'YYYY-MM-DD' string, turning bad input into a clear ToolError."""
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"{field} must be in YYYY-MM-DD format.") from None


def each_day(start: date, end: date) -> list[str]:
    """Every date from start to end inclusive, as 'YYYY-MM-DD' strings."""
    return [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]


def fill_days(rows_by_date: dict[str, dict], start: date, end: date) -> list[dict]:
    """One row per date in the range, with an explicit no-data marker for gaps.

    Garmin is inconsistent about missing days: some endpoints send an empty
    placeholder, others leave the day out. Filling every date here means the
    model can always tell "no data that day" from "not returned".
    """
    return [rows_by_date.get(day) or no_data(day) for day in each_day(start, end)]


def range_result(start: date, end: date, days: list[dict]) -> dict:
    """Common envelope for range tools: one JSON object, never a bare list.

    A bare list is sent as one content block per item, which interleaves with
    other tools' output when a client calls several tools in parallel.
    """
    with_data = sum(1 for d in days if d.get("note") != "no data")
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "count": len(days),
        "days_with_data": with_data,
        "days": days,
    }


_client: GarminClient | None = None


def garmin() -> GarminClient:
    """One client per execution environment, so a warm Lambda reuses its 24h token."""
    global _client
    if _client is None:
        _client = GarminClient(api_key=load_secret("GARMIN_API_KEY"))
    return _client


def call_garmin(label: str, fn: Any) -> Any:
    """Run a Garmin call, log only the tool name and timing, and convert errors to ToolError."""
    started = time.monotonic()
    try:
        return fn()
    except ValueError as err:  # our own range-limit checks
        raise ToolError(str(err)) from None
    # Never log the error text itself: it carries the full Garmin URL (dates,
    # activity ids) and the raw response body. Log the HTTP status and the
    # endpoint path with digits masked, which shows whether the token exchange
    # or a data call failed. On 5xx also log a short, redacted excerpt of
    # Garmin's reply, the only clue to why Garmin's side failed.
    except GarminDeadlineError:
        log.error("tool=%s garmin_error=timeout", label)
        raise ToolError("Garmin is responding slowly; try again or ask for less data.") from None
    except GarminAPIError as err:
        status = err.status if err.status is not None else "network"
        if err.status is not None and err.status >= 500:
            log.error("tool=%s garmin_error=http status=%s path=%s detail=%r", label, status, err.path, err.detail)
        else:
            log.error("tool=%s garmin_error=http status=%s path=%s", label, status, err.path)
        if err.status == 404:
            raise ToolError("Garmin has no such item. Check the id or date.") from None
        raise ToolError("Garmin request failed. Try again shortly or narrow the date range.") from None
    finally:
        log.info("tool=%s ms=%d", label, (time.monotonic() - started) * 1000)


# Heart-rate zones: Garmin keeps one zone set per sport (e.g. RUNNING) plus a
# DEFAULT set that every other sport uses. An activity's hrTimeInZone_N
# seconds are counted against the set for its sport, so a walk is scored on
# DEFAULT zones even when custom running zones exist. We return the set used
# next to the seconds, so the numbers can't be misread.

ZONE_CACHE_SECONDS = 900
_zone_cache: tuple[float, dict[str, dict]] | None = None

# Substring of Garmin's activity typeKey -> the zone set's "sport" value.
SPORT_ZONE_MATCH = (("running", "RUNNING"), ("cycling", "CYCLING"), ("biking", "CYCLING"),
                    ("swimming", "SWIMMING"), ("rowing", "ROWING"))


def _valid_floor(value: Any) -> bool:
    # Garmin uses 0 (or omits the key) for "not set"; neither is a real bpm.
    return isinstance(value, (int, float)) and value > 0


def zones_from_floors(z: dict) -> dict:
    """Turn Garmin's zone floors into explicit inclusive bpm ranges; zone 5 has no upper bound.

    A zone is included only when both its bounds are known (for zone 5, just its
    floor). A half-defined range like {min_bpm: null, max_bpm: 163} would look
    real next to an activity's zone seconds, so it's left out instead.
    """
    floors = [z.get(f"zone{i}Floor") for i in range(1, 6)]
    zones = {}
    for i, floor in enumerate(floors):
        if not _valid_floor(floor):
            continue
        if i == 4:
            zones["zone_5"] = {"min_bpm": floor, "max_bpm": None}
        elif _valid_floor(floors[i + 1]):
            zones[f"zone_{i + 1}"] = {"min_bpm": floor, "max_bpm": floors[i + 1] - 1}
    return zones


def hr_zone_sets() -> dict[str, dict]:
    """Zone sets keyed by sport, cached briefly because they rarely change."""
    global _zone_cache
    if _zone_cache and time.monotonic() - _zone_cache[0] < ZONE_CACHE_SECONDS:
        return _zone_cache[1]
    raw = call_garmin("hr_zones", lambda: garmin().hr_zones()) or []
    sets = {}
    for z in raw:
        if not (isinstance(z, dict) and z.get("sport")):
            continue
        zones = zones_from_floors(z)
        entry = {
            "sport": z["sport"],
            "method": z.get("trainingMethod"),
            "max_hr_used": z.get("maxHeartRateUsed"),
            "resting_hr_used": z.get("restingHeartRateUsed"),
            # Garmin sends 0 when no lactate threshold is set; 0 bpm isn't a real value.
            "lactate_threshold_hr_used": z.get("lactateThresholdHeartRateUsed") or None,
            "zones": zones,
        }
        if len(zones) < 5:
            entry["note"] = "Garmin omitted some zone floors; zones with unknown bounds are left out."
        sets[z["sport"]] = entry
    _zone_cache = (time.monotonic(), sets)
    return sets


def zone_set_for(type_key: str | None, sets: dict[str, dict]) -> str | None:
    """Which zone set Garmin scores this activity type against: its sport's set, else DEFAULT."""
    key = (type_key or "").lower()
    for needle, sport in SPORT_ZONE_MATCH:
        if needle in key and sport in sets:
            return sport
    return "DEFAULT" if "DEFAULT" in sets else None


def pick(record: dict | None, keys: list[str]) -> dict:
    """Keep only `keys` that are present and not None, rounding floats to 2 places."""
    if not record:
        return {}
    return {k: _tidy(record[k]) for k in keys if record.get(k) is not None}


def _tidy(value: Any) -> Any:
    # 1206.5699462890625 -> 1206.57: same meaning, fewer tokens for the model.
    return round(value, 2) if isinstance(value, float) else value


def no_data(day: Any) -> dict:
    """Explicit marker for a day Garmin has nothing for (watch not worn or not synced)."""
    return {"date": day, "note": "no data"}


def has_values(row: dict, ignore: tuple[str, ...] = ("date", "calendarDate", "stepGoal")) -> bool:
    return any(v is not None for k, v in row.items() if k not in ignore)


def minutes(seconds: float | None) -> int | None:
    return round(seconds / 60) if seconds is not None else None


# MCP server and tools (all read-only).

mcp = MCPServer(
    name="garmin",
    instructions=(
        "Read-only access to the user's own Garmin Connect health and activity data. "
        "Dates are YYYY-MM-DD in the user's local time zone. The daily range tools (sleep, "
        "HRV, Body Battery, stress, steps) default to the last 7 days and return one record "
        "per date; a day marked 'no data' usually means the watch wasn't worn or hasn't "
        "synced (get_daily_summary shows the last sync time). get_vo2max is different: it "
        "defaults to the last 90 days and returns one record per Garmin update, not per day. "
        "Activity HR-zone seconds are counted against the zone set named in hr_zone_set."
    ),
    # Don't serve `subscriptions/listen` (MCP 2026-07-28). It is a long-lived
    # event stream for "tool list changed" style notices; on Lambda it never
    # ends, so it ran to the 29 s timeout on every Claude conversation (seen in
    # production 2026-11-29/30; the 2026 cousin of the GET stream refused in
    # BearerAuth). Our tools are fixed in code, so there is nothing to notify.
    # With this off, server/discover stops advertising listChanged/subscribe and
    # a listen request gets an immediate "method not found".
    subscriptions=False,
)


@mcp.tool()
def get_daily_summary(day: str | None = None) -> dict:
    """Steps, calories, resting heart rate, stress, Body Battery, intensity minutes and last watch sync for one day (default today)."""
    target = parse_day(day, "day") or today_local()
    data = call_garmin("get_daily_summary", lambda: garmin().daily_summary(target))
    row = pick(data, [
        "calendarDate", "totalSteps", "dailyStepGoal", "totalDistanceMeters", "totalKilocalories",
        "activeKilocalories", "restingHeartRate", "lastSevenDaysAvgRestingHeartRate", "minHeartRate",
        "maxHeartRate", "averageStressLevel", "maxStressLevel", "stressQualifier",
        "bodyBatteryHighestValue", "bodyBatteryLowestValue", "bodyBatteryMostRecentValue",
        "bodyBatteryChargedValue", "bodyBatteryDrainedValue", "bodyBatteryAtWakeTime",
        "moderateIntensityMinutes", "vigorousIntensityMinutes", "intensityMinutesGoal",
        "floorsAscended", "averageSpo2", "lowestSpo2", "avgWakingRespirationValue",
        "lastSyncTimestampGMT",
    ])
    return row if has_values(row, ignore=("calendarDate", "dailyStepGoal", "intensityMinutesGoal")) else no_data(target.isoformat())


def hhmm(minutes_after_midnight: int | None) -> str | None:
    """1310 -> '21:50'. Garmin gives recommended bedtimes as minutes after midnight."""
    if minutes_after_midnight is None:
        return None
    m = int(minutes_after_midnight) % (24 * 60)
    return f"{m // 60:02d}:{m % 60:02d}"


def _sleep_need(night: dict) -> dict:
    """Garmin's sleep-need estimate for that night. Present even on nights with no sleep recorded."""
    need = night.get("sleepNeed") or {}
    start, end = hhmm(need.get("recommendedBedtimeStartMins")), hhmm(need.get("recommendedBedtimeEndMins"))
    fields = {
        "sleep_need_minutes": need.get("actual"),
        "sleep_need_baseline_minutes": need.get("baseline"),
        "sleep_need_feedback": need.get("feedback"),
        "recommended_bedtime": f"{start}-{end}" if start and end else None,
    }
    return {k: v for k, v in fields.items() if v is not None}


@mcp.tool()
def get_sleep(start_date: str | None = None, end_date: str | None = None) -> dict:
    """Nightly sleep, one record per date: duration, deep/light/REM/awake minutes, sleep score, sleep heart rate, respiration, plus Garmin's sleep need and recommended bedtime. Max 31 days."""
    start, end = parse_range(start_date, end_date)
    nights = call_garmin("get_sleep", lambda: garmin().sleep_range(start, end)) or []
    by_date = {}
    for n in nights:
        if not n.get("calendarDate"):
            # Garmin's placeholder for a night with no sleep recorded. Its date is
            # only inside sleepNeed; keep the need so the night isn't blank.
            day = (n.get("sleepNeed") or {}).get("calendarDate")
            if day:
                by_date[day] = {**no_data(day), **_sleep_need(n)}
            continue
        by_date[n["calendarDate"]] = {
            "date": n["calendarDate"],
            "sleep_minutes": minutes(n.get("sleepTimeSeconds")),
            "deep_minutes": minutes(n.get("deepSleepSeconds")),
            "light_minutes": minutes(n.get("lightSleepSeconds")),
            "rem_minutes": minutes(n.get("remSleepSeconds")),
            "awake_minutes": minutes(n.get("awakeSleepSeconds")),
            "awake_count": n.get("awakeCount"),
            "avg_sleep_heart_rate": n.get("avgHeartRate"),
            "avg_respiration": n.get("averageRespirationValue"),
            "avg_sleep_stress": n.get("avgSleepStress"),
            "score_feedback": n.get("sleepScoreFeedback"),
            "overall_score": ((n.get("sleepScores") or {}).get("overall") or {}).get("value"),
            **_sleep_need(n),
        }
    return range_result(start, end, fill_days(by_date, start, end))


HRV_NO_BASELINE = (
    "weekly_avg and baseline are null until Garmin has about 3 weeks of overnight HRV "
    "readings (status ONBOARDING or NONE)."
)


def _hrv_baseline(raw: Any) -> dict | None:
    """Garmin's BaselineScoreDTO, limited to its four documented fields (allowlist, like everything else)."""
    if not isinstance(raw, dict):
        return None
    return pick(raw, ["lowUpper", "balancedLow", "balancedUpper", "markerValue"]) or None


@mcp.tool()
def get_hrv(start_date: str | None = None, end_date: str | None = None) -> dict:
    """Nightly heart-rate variability, one record per date: last-night average and 5-min high, weekly average, baseline, status. Max 366 days."""
    start, end = parse_range(start_date, end_date)
    data = call_garmin("get_hrv", lambda: garmin().hrv_range(start, end)) or {}
    by_date = {}
    for s in data.get("hrvSummaries") or []:
        if not s.get("calendarDate"):
            continue
        row = {
            "date": s["calendarDate"],
            "last_night_avg": s.get("lastNightAvg"),
            "last_night_5min_high": s.get("lastNight5MinHigh"),
            # Kept as explicit nulls (not dropped) so "no baseline yet" is visible.
            "weekly_avg": s.get("weeklyAvg"),
            "baseline": _hrv_baseline(s.get("baseline")),
            "status": s.get("status"),
            "feedback": s.get("feedbackPhrase"),
        }
        by_date[row["date"]] = row
    out = range_result(start, end, fill_days(by_date, start, end))
    if any(r["weekly_avg"] is None or r["baseline"] is None for r in by_date.values()):
        out["baseline_note"] = HRV_NO_BASELINE  # once per response, not on every night
    return out


@mcp.tool()
def get_body_battery(start_date: str | None = None, end_date: str | None = None) -> dict:
    """Daily Body Battery, one record per date: charged, drained, lowest and highest value. Max 31 days. For the current Body Battery level, use get_daily_summary (bodyBatteryMostRecentValue)."""
    start, end = parse_range(start_date, end_date)
    days = call_garmin("get_body_battery", lambda: garmin().body_battery_range(start, end)) or []
    by_date = {}
    for d in days:
        # Garmin's values array is sparse (a few points per day), and for the
        # current day it can stop before the newest reading. Its min and max
        # match Garmin's own lowest/highest, but its last point is not the
        # current level, so no "latest" here; get_daily_summary has the real one.
        values = [v[1] for v in d.get("bodyBatteryValuesArray") or [] if len(v) > 1 and v[1] is not None]
        row = {
            "date": d.get("date"),
            "charged": d.get("charged"),
            "drained": d.get("drained"),
            "lowest": min(values) if values else None,
            "highest": max(values) if values else None,
        }
        if row["date"] and has_values(row):
            by_date[row["date"]] = row
    return range_result(start, end, fill_days(by_date, start, end))


@mcp.tool()
def get_stress(start_date: str | None = None, end_date: str | None = None) -> dict:
    """Daily stress, one record per date: overall level and minutes at rest / low / medium / high stress. Max 28 days."""
    start, end = parse_range(start_date, end_date)
    days = call_garmin("get_stress", lambda: garmin().stress_range(start, end)) or []
    by_date = {}
    for d in days:
        v = d.get("values") or {}
        level = v.get("overallStressLevel")
        row = {
            "date": d.get("calendarDate"),
            # Garmin uses -1 (and -2) as "not measured"; never pass those off as real levels.
            "overall_stress_level": level if isinstance(level, (int, float)) and level >= 0 else None,
            "rest_minutes": minutes(v.get("restStressDuration")),
            "low_minutes": minutes(v.get("lowStressDuration")),
            "medium_minutes": minutes(v.get("mediumStressDuration")),
            "high_minutes": minutes(v.get("highStressDuration")),
        }
        if row["date"] and has_values(row):
            by_date[row["date"]] = row
    return range_result(start, end, fill_days(by_date, start, end))


@mcp.tool()
def get_steps(start_date: str | None = None, end_date: str | None = None) -> dict:
    """Daily steps, one record per date: total steps, distance (meters) and step goal. Max 28 days."""
    start, end = parse_range(start_date, end_date)
    days = call_garmin("get_steps", lambda: garmin().steps_range(start, end)) or []
    by_date = {}
    for d in days:
        row = pick(d, ["calendarDate", "totalSteps", "totalDistance", "stepGoal"])
        if row.get("calendarDate") and has_values(row):
            row["date"] = row.pop("calendarDate")
            by_date[row["date"]] = row
    return range_result(start, end, fill_days(by_date, start, end))


# Activity fields safe and useful to share. GPS coordinates, owner name and
# profile-photo URLs are deliberately excluded. These are the names Garmin's
# activity LIST uses; get_activity maps the detail endpoint's names onto them.
ACTIVITY_FIELDS = [
    "activityId", "activityName", "startTimeLocal", "locationName", "distance", "duration",
    "movingDuration", "elevationGain", "averageSpeed", "averageHR", "maxHR", "calories", "steps",
    "averageRunningCadenceInStepsPerMinute", "aerobicTrainingEffect", "anaerobicTrainingEffect",
    "trainingEffectLabel", "activityTrainingLoad", "moderateIntensityMinutes", "vigorousIntensityMinutes",
    "hrTimeInZone_1", "hrTimeInZone_2", "hrTimeInZone_3", "hrTimeInZone_4", "hrTimeInZone_5",
]

# More list fields, shown only by get_activity so list_activities stays compact:
# running dynamics, power, grade-adjusted pace, fastest splits. Power zone
# boundaries aren't available from the Personal API, only the seconds.
ACTIVITY_DETAIL_FIELDS = [
    "elapsedDuration", "elevationLoss", "maxSpeed", "avgGradeAdjustedSpeed", "maxRunningCadenceInStepsPerMinute",
    "avgPower", "maxPower", "normPower",
    "powerTimeInZone_1", "powerTimeInZone_2", "powerTimeInZone_3", "powerTimeInZone_4", "powerTimeInZone_5",
    "avgGroundContactTime", "avgVerticalOscillation", "avgVerticalRatio", "avgStrideLength",
    "fastestSplit_1000", "fastestSplit_1609", "fastestSplit_5000",
    "aerobicTrainingEffectMessage", "anaerobicTrainingEffectMessage", "differenceBodyBattery", "lapCount",
]

# Detail-endpoint (summaryDTO) name -> list name, for fields both endpoints carry
# under different names. Used only when the list entry can't be found.
DETAIL_TO_LIST = {
    "startTimeLocal": "startTimeLocal", "distance": "distance", "duration": "duration",
    "movingDuration": "movingDuration", "elevationGain": "elevationGain", "averageSpeed": "averageSpeed",
    "averageHR": "averageHR", "maxHR": "maxHR", "calories": "calories", "steps": "steps",
    "averageRunCadence": "averageRunningCadenceInStepsPerMinute", "trainingEffect": "aerobicTrainingEffect",
    "anaerobicTrainingEffect": "anaerobicTrainingEffect", "trainingEffectLabel": "trainingEffectLabel",
    "activityTrainingLoad": "activityTrainingLoad", "moderateIntensityMinutes": "moderateIntensityMinutes",
    "vigorousIntensityMinutes": "vigorousIntensityMinutes",
    "elapsedDuration": "elapsedDuration", "elevationLoss": "elevationLoss", "maxSpeed": "maxSpeed",
    "avgGradeAdjustedSpeed": "avgGradeAdjustedSpeed", "maxRunCadence": "maxRunningCadenceInStepsPerMinute",
    "averagePower": "avgPower", "maxPower": "maxPower", "normalizedPower": "normPower",
    "groundContactTime": "avgGroundContactTime", "verticalOscillation": "avgVerticalOscillation",
    "verticalRatio": "avgVerticalRatio", "strideLength": "avgStrideLength",
    "differenceBodyBattery": "differenceBodyBattery",
}

# Only the detail endpoint has these.
DETAIL_EXTRAS = {"minHR": "minHR", "averageTemperature": "averageTemperature", "totalWork": "totalWork"}

# Garmin stores post-workout "feel" as 0/25/50/75/100 and RPE as 10x the 1-10 scale.
WORKOUT_FEEL = {0: "very weak", 25: "weak", 50: "normal", 75: "strong", 100: "very strong"}

# splitSummaries types -> readable names. Run/walk mode produces RWD_* types.
SPLIT_TYPE_NAMES = {"RWD_RUN": "run", "RWD_WALK": "walk", "RWD_STAND": "stand", "INTERVAL_ACTIVE": "whole_activity"}


def _effort(summary: dict) -> dict:
    """The athlete's own post-workout rating, if they entered one on the watch."""
    out = {}
    rpe = summary.get("directWorkoutRpe")
    if isinstance(rpe, (int, float)):
        out["perceived_exertion_1_to_10"] = round(rpe / 10, 1)
    feel = summary.get("directWorkoutFeel")
    if isinstance(feel, (int, float)):
        out["feel"] = WORKOUT_FEEL.get(int(feel), feel)
    return out


def _split_summaries(detail: dict) -> list[dict]:
    """Totals per split type, e.g. all run segments vs all walk segments of a run/walk workout."""
    out = []
    for sp in detail.get("splitSummaries") or []:
        kind = sp.get("splitType")
        row = {"type": SPLIT_TYPE_NAMES.get(kind, (kind or "").lower()), "segments": sp.get("noOfSplits")}
        row.update(pick(sp, ["distance", "duration", "movingDuration", "averageSpeed", "averageHR", "maxHR",
                             "averageRunCadence", "averagePower", "elevationGain", "elevationLoss"]))
        out.append(row)
    return out


def _activity_summary(a: dict, sets: dict[str, dict]) -> dict:
    row = pick(a, ACTIVITY_FIELDS)
    row["type"] = (a.get("activityType") or {}).get("typeKey")
    row["hr_zone_set"] = zone_set_for(row["type"], sets)
    return row


@mcp.tool()
def list_activities(limit: int = 10, start_date: str | None = None, end_date: str | None = None) -> dict:
    """Recent workouts (newest first): type, distance (m), duration (s), heart rate, training effect and seconds per HR zone.

    hr_zone_set names the zone set each activity's zone seconds were counted against;
    its bpm ranges are in hr_zone_sets. Location is a city name only.
    """
    limit = max(1, min(int(limit), 50))
    start = parse_day(start_date, "start_date")
    end = parse_day(end_date, "end_date")
    acts = call_garmin("list_activities", lambda: garmin().activities(limit=limit, start_date=start, end_date=end)) or []
    sets = hr_zone_sets()
    rows = [_activity_summary(a, sets) for a in acts]
    used = {r["hr_zone_set"] for r in rows if r.get("hr_zone_set")}
    return {"count": len(rows), "hr_zone_sets": {s: sets[s] for s in sorted(used)}, "activities": rows}


def _find_listed(activity_id: int, day: str | None) -> dict | None:
    """The activity-list entry for this id, searched on its start date (the list has zone seconds the detail lacks)."""
    if not day:
        return None
    try:
        d = date.fromisoformat(day)
    except ValueError:
        # Garmin sent an unexpected start time. Fall back to the detail-only
        # output (with its explanatory note) instead of failing the whole call.
        log.warning("tool=get_activity malformed_start_time")
        return None
    acts = call_garmin("get_activity.list", lambda: garmin().activities(limit=50, start_date=d, end_date=d)) or []
    return next((a for a in acts if a.get("activityId") == activity_id), None)


@mcp.tool()
def get_activity(activity_id: int) -> dict:
    """Everything list_activities has for one workout (same field names, HR-zone seconds) plus running dynamics, power, fastest splits, your RPE/feel and run/walk split totals. No GPS track.

    split_summaries gives totals per segment type (e.g. all run vs all walk segments);
    get_activity_timeseries has each individual segment and second-by-second data.
    """
    activity_id = int(activity_id)
    data = call_garmin("get_activity", lambda: garmin().activity(activity_id)) or {}
    if not data:
        raise ToolError(f"No activity {activity_id} found.")
    summary = data.get("summaryDTO") or {}
    listed = _find_listed(activity_id, (summary.get("startTimeLocal") or "")[:10])
    sets = hr_zone_sets()

    if listed:
        out = _activity_summary(listed, sets)
        out.update(pick(listed, ACTIVITY_DETAIL_FIELDS))
    else:
        out = {
            "activityId": data.get("activityId"),
            "activityName": data.get("activityName"),
            "locationName": data.get("locationName"),
            "type": (data.get("activityTypeDTO") or {}).get("typeKey"),
        }
        out["hr_zone_set"] = zone_set_for(out["type"], sets)
        out["note"] = "HR-zone seconds unavailable: this activity wasn't found in Garmin's activity list."
    # Fill anything the list entry lacked from the detail endpoint, under the list's name.
    for detail_key, list_key in DETAIL_TO_LIST.items():
        if out.get(list_key) is None and summary.get(detail_key) is not None:
            out[list_key] = _tidy(summary[detail_key])
    out.update({name: _tidy(summary[k]) for k, name in DETAIL_EXTRAS.items() if summary.get(k) is not None})
    out.update(_effort(summary))
    splits = _split_summaries(data)
    if splits:
        out["split_summaries"] = splits
    if out.get("hr_zone_set"):
        out["hr_zones"] = sets[out["hr_zone_set"]]["zones"]
    return {k: v for k, v in out.items() if v is not None}


@mcp.tool()
def get_hr_zones() -> dict:
    """The user's heart-rate zone sets (bpm ranges per zone), one per sport plus DEFAULT.

    Garmin scores an activity's HR-zone seconds against its sport's set (e.g. RUNNING),
    and every other activity type, walks included, against DEFAULT.
    """
    sets = hr_zone_sets()
    if not sets:
        raise ToolError("Garmin returned no heart-rate zones.")
    return {"count": len(sets), "zone_sets": sets}


# MaxMetDTO's estimate sources -> output kind. "generic" is the running/walking estimate.
VO2MAX_SOURCES = (("generic", "running"), ("cycling", "cycling"), ("rowing", "rowing"))


@mcp.tool()
def get_vo2max(start_date: str | None = None, end_date: str | None = None) -> dict:
    """VO2 max estimates (ml/kg/min) in the range, one record per update Garmin made (not per day). Default last 90 days, max 366."""
    start, end = parse_range(start_date, end_date, default_days=90)
    rows = call_garmin("get_vo2max", lambda: garmin().vo2max_range(start, end)) or []
    out = []
    for r in rows:
        for source, kind in VO2MAX_SOURCES:
            v = r.get(source) if isinstance(r, dict) else None
            if isinstance(v, dict) and v.get("calendarDate"):
                out.append({
                    "date": v["calendarDate"],
                    "kind": kind,
                    **pick(v, ["vo2MaxPreciseValue", "vo2MaxValue"]),
                })
    out.sort(key=lambda x: (x["date"], x["kind"]))
    return {"start": start.isoformat(), "end": end.isoformat(), "count": len(out), "estimates": out}


@mcp.tool()
def get_fitness_age(day: str | None = None) -> dict:
    """Garmin's fitness age vs actual age, the achievable fitness age, and the factors behind it (resting HR, vigorous activity, BMI)."""
    target = parse_day(day, "day") or today_local()
    payload = call_garmin("get_fitness_age", lambda: garmin().fitness_age(target))
    # Garmin's spec documents an array of results, but the live API returns one
    # object. Accept both, and use the most recently updated entry.
    rows = [r for r in (payload if isinstance(payload, list) else [payload]) if isinstance(r, dict) and r]
    if not rows:
        return no_data(target.isoformat())
    data = max(rows, key=lambda r: str(r.get("lastUpdated") or ""))
    out = pick(data, ["chronologicalAge", "fitnessAge", "achievableFitnessAge", "previousFitnessAge", "lastUpdated"])
    components = {}
    for name, comp in (data.get("components") or {}).items():
        if isinstance(comp, dict):
            components[name] = pick(comp, ["value", "targetValue", "improvementValue", "potentialAge",
                                           "priority", "stale", "lastMeasurementDate"])
    if components:
        out["components"] = components
    return out


def _local_hhmm(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000, USER_TZ).strftime("%H:%M")


@mcp.tool()
def get_daily_heart_rate(day: str | None = None, bucket_minutes: int = 15) -> dict:
    """All-day heart rate for one date: resting/min/max plus average, min and max bpm per time bucket (default 15 minutes, local time)."""
    target = parse_day(day, "day") or today_local()
    bucket_minutes = max(5, min(int(bucket_minutes), 120))
    data = call_garmin("get_daily_heart_rate", lambda: garmin().daily_heart_rate(target)) or {}
    out = {"date": target.isoformat(), "bucket_minutes": bucket_minutes}
    out.update(pick(data, ["restingHeartRate", "minHeartRate", "maxHeartRate", "lastSevenDaysAvgRestingHeartRate"]))
    # Bucket by minutes after LOCAL midnight, so buckets start at 00:00 your time.
    buckets: dict[int, list[int]] = {}
    for pair in data.get("heartRateValues") or []:
        if len(pair) > 1 and isinstance(pair[0], (int, float)) and isinstance(pair[1], (int, float)):
            local = datetime.fromtimestamp(pair[0] / 1000, USER_TZ)
            minute_of_day = local.hour * 60 + local.minute
            buckets.setdefault(minute_of_day // bucket_minutes * bucket_minutes, []).append(pair[1])
    out["buckets"] = [
        {"start": hhmm(m), "avg": round(sum(v) / len(v)), "min": min(v), "max": max(v)}
        for m, v in sorted(buckets.items())
    ]
    if not out["buckets"] and not out.get("restingHeartRate"):
        return no_data(target.isoformat())
    return out


@mcp.tool()
def get_spo2(day: str | None = None) -> dict:
    """Blood-oxygen (Pulse Ox) for one date: average, lowest, latest, sleep average, 7-day average and hourly averages. Empty if Pulse Ox is off on the watch."""
    target = parse_day(day, "day") or today_local()
    data = call_garmin("get_spo2", lambda: garmin().spo2(target)) or {}
    out = {"date": target.isoformat()}
    out.update(pick(data, ["averageSpO2", "lowestSpO2", "latestSpO2", "avgSleepSpO2", "lastSevenDaysAvgSpO2"]))
    hourly = [
        {"hour": _local_hhmm(h[0]), "spo2": h[1]}
        for h in data.get("spO2HourlyAverages") or []
        if len(h) > 1 and isinstance(h[0], (int, float)) and isinstance(h[1], (int, float))
    ]
    if hourly:
        out["hourly"] = hourly
    if len(out) == 1:
        return {**no_data(target.isoformat()), "hint": "Pulse Ox may be off on the watch, or it hasn't synced."}
    return out


# Downloads are ~150 KB; keep the last few so zooming into one workout with
# several calls doesn't re-download it. Per warm Lambda only.
FIT_CACHE_SIZE = 3
MAX_SERIES_POINTS = 720
_fit_cache: OrderedDict[int, bytes] = OrderedDict()


def _activity_fit(activity_id: int) -> bytes:
    if activity_id in _fit_cache:
        _fit_cache.move_to_end(activity_id)
        return _fit_cache[activity_id]
    data = call_garmin("get_activity_timeseries", lambda: garmin().activity_fit(activity_id))
    _fit_cache[activity_id] = data
    while len(_fit_cache) > FIT_CACHE_SIZE:
        _fit_cache.popitem(last=False)
    return data


@mcp.tool()
def get_activity_timeseries(
    activity_id: int,
    resolution_seconds: int = 15,
    from_second: int | None = None,
    to_second: int | None = None,
) -> dict:
    """Inside one workout, from its FIT file: every run/walk segment in order, every lap, and a time series of heart rate, cadence, speed/pace, power, distance and altitude. No GPS.

    Each series entry is one comma-separated row in series_columns order (t_s = seconds
    since start; segment = run/walk/stand in run/walk workouts; empty = no reading).
    Cadence is in cadence_unit: steps/min for running, walking and hiking, rpm for cycling.
    Default 15-second buckets, at most 720 rows. To zoom in (e.g. HR right after each
    walk-to-run restart), pass from_second/to_second with resolution_seconds=1. The
    window includes both ends; only the segments and laps it touches are returned.
    """
    activity_id = int(activity_id)
    resolution = int(resolution_seconds)
    if not 1 <= resolution <= 600:
        raise ToolError("resolution_seconds must be between 1 and 600.")
    if (from_second is not None and from_second < 0) or (to_second is not None and to_second < 0):
        raise ToolError("from_second and to_second must be 0 or more.")
    # The window is inclusive at both ends, so from_second == to_second is one second.
    if from_second is not None and to_second is not None and from_second > to_second:
        raise ToolError("from_second must not be after to_second.")
    raw = _activity_fit(activity_id)
    started = time.monotonic()
    try:
        out = fit_timeseries.summarize(raw, resolution, from_second, to_second, MAX_SERIES_POINTS)
    except fit_timeseries.FitError as err:
        _fit_cache.pop(activity_id, None)
        raise ToolError(str(err)) from None
    log.info("tool=get_activity_timeseries parse_ms=%d", (time.monotonic() - started) * 1000)
    out = {"activityId": activity_id, **{k: v for k, v in out.items() if v is not None}}
    if from_second is not None or to_second is not None:
        out["window"] = {"from_second": from_second, "to_second": to_second}
    return out


# ASGI app.

# DNS-rebinding protection exists to stop web pages in your browser from reaching
# an UNAUTHENTICATED server on localhost. This server is public, sits behind API
# Gateway (whose hostname we can't know before deploy), and every request must
# carry the bearer secret. So the protection is switched off on purpose: it would
# only reject legitimate requests by Host header.
_mcp_app = mcp.streamable_http_app(
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

app = BearerAuth(_mcp_app, load_secret("MCP_BEARER_SECRET"))
