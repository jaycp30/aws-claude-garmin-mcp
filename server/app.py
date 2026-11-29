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
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from garmin_client import GarminAPIError, GarminClient

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
log = logging.getLogger("garmin-mcp")

USER_TZ = ZoneInfo(os.environ.get("USER_TIMEZONE", "Asia/Manila"))
DEFAULT_RANGE_DAYS = 7


# ---------------------------------------------------------------------------
# Secrets: env var for local runs, SSM Parameter Store on Lambda
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Auth: constant-time bearer check in front of everything except /health
# ---------------------------------------------------------------------------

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

        await self.app(scope, receive, send)


async def _send_json(send: Any, status: int, body: dict, extra: list | None = None) -> None:
    payload = json.dumps(body).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers + (extra or [])})
    await send({"type": "http.response.body", "body": payload})


# ---------------------------------------------------------------------------
# Helpers: dates in the user's time zone, Garmin client reuse, safe errors
# ---------------------------------------------------------------------------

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
    except GarminAPIError as err:
        log.error("tool=%s garmin_error=%s", label, err)
        raise ToolError("Garmin request failed. Try again shortly or narrow the date range.") from None
    finally:
        log.info("tool=%s ms=%d", label, (time.monotonic() - started) * 1000)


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


# ---------------------------------------------------------------------------
# MCP server and tools (all read-only)
# ---------------------------------------------------------------------------

mcp = MCPServer(
    name="garmin",
    instructions=(
        "Read-only access to the user's own Garmin Connect health and activity data. "
        "Dates are YYYY-MM-DD in the user's local time zone; omit them for the last 7 days. "
        "An empty result for a day usually means the watch wasn't worn or hasn't synced."
    ),
)


@mcp.tool()
def get_daily_summary(day: str | None = None) -> dict:
    """Steps, calories, resting heart rate, stress, Body Battery and intensity minutes for one day (default today)."""
    target = date.fromisoformat(day) if day else today_local()
    data = call_garmin("get_daily_summary", lambda: garmin().daily_summary(target))
    return pick(data, [
        "calendarDate", "totalSteps", "dailyStepGoal", "totalDistanceMeters", "totalKilocalories",
        "activeKilocalories", "restingHeartRate", "lastSevenDaysAvgRestingHeartRate", "minHeartRate",
        "maxHeartRate", "averageStressLevel", "maxStressLevel", "stressQualifier",
        "bodyBatteryHighestValue", "bodyBatteryLowestValue", "bodyBatteryMostRecentValue",
        "bodyBatteryChargedValue", "bodyBatteryDrainedValue", "bodyBatteryAtWakeTime",
        "moderateIntensityMinutes", "vigorousIntensityMinutes", "intensityMinutesGoal",
        "floorsAscended", "averageSpo2", "lowestSpo2", "avgWakingRespirationValue",
    ])


@mcp.tool()
def get_sleep(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Nightly sleep: duration, deep/light/REM/awake minutes, sleep score feedback, sleep heart rate and respiration. Max 31 days."""
    start, end = parse_range(start_date, end_date)
    nights = call_garmin("get_sleep", lambda: garmin().sleep_range(start, end)) or []
    out = []
    for n in nights:
        if not n.get("calendarDate"):  # Garmin returns empty placeholders for unrecorded nights
            continue
        out.append({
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
        })
    return out or [{"note": f"No sleep recorded between {start} and {end}."}]


@mcp.tool()
def get_hrv(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Nightly heart-rate variability: last-night average, weekly average, baseline and status."""
    start, end = parse_range(start_date, end_date)
    data = call_garmin("get_hrv", lambda: garmin().hrv_range(start, end)) or {}
    rows = [pick(s, ["calendarDate", "lastNightAvg", "lastNight5MinHigh", "weeklyAvg", "baseline", "status"])
            for s in data.get("hrvSummaries") or []]
    return rows or [{"note": f"No HRV readings between {start} and {end} (needs overnight wear)."}]


@mcp.tool()
def get_body_battery(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Daily Body Battery: charged, drained, lowest, highest and latest value. Max 31 days."""
    start, end = parse_range(start_date, end_date)
    days = call_garmin("get_body_battery", lambda: garmin().body_battery_range(start, end)) or []
    out = []
    for d in days:
        values = [v[1] for v in d.get("bodyBatteryValuesArray") or [] if len(v) > 1 and v[1] is not None]
        row = {
            "date": d.get("date"),
            "charged": d.get("charged"),
            "drained": d.get("drained"),
            "lowest": min(values) if values else None,
            "highest": max(values) if values else None,
            "latest": values[-1] if values else None,
        }
        out.append(row if has_values(row) else no_data(row["date"]))
    return out


@mcp.tool()
def get_stress(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Daily stress level and minutes at rest / low / medium / high stress. Max 28 days."""
    start, end = parse_range(start_date, end_date)
    days = call_garmin("get_stress", lambda: garmin().stress_range(start, end)) or []
    out = []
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
        out.append(row if has_values(row) else no_data(row["date"]))
    return out


@mcp.tool()
def get_steps(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Daily step totals, distance (meters) and step goal. Max 28 days."""
    start, end = parse_range(start_date, end_date)
    days = call_garmin("get_steps", lambda: garmin().steps_range(start, end)) or []
    rows = [pick(d, ["calendarDate", "totalSteps", "totalDistance", "stepGoal"]) for d in days]
    return [r if has_values(r) else no_data(r.get("calendarDate")) for r in rows]


# Activity fields safe and useful to share. GPS coordinates, owner name and
# profile-photo URLs are deliberately excluded.
ACTIVITY_FIELDS = [
    "activityId", "activityName", "startTimeLocal", "locationName", "distance", "duration",
    "movingDuration", "elevationGain", "averageSpeed", "averageHR", "maxHR", "calories", "steps",
    "averageRunningCadenceInStepsPerMinute", "aerobicTrainingEffect", "anaerobicTrainingEffect",
    "trainingEffectLabel", "activityTrainingLoad", "moderateIntensityMinutes", "vigorousIntensityMinutes",
    "hrTimeInZone_1", "hrTimeInZone_2", "hrTimeInZone_3", "hrTimeInZone_4", "hrTimeInZone_5",
]


def _activity_summary(a: dict) -> dict:
    row = pick(a, ACTIVITY_FIELDS)
    row["type"] = (a.get("activityType") or {}).get("typeKey")
    return row


@mcp.tool()
def list_activities(limit: int = 10, start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Recent workouts (newest first): type, distance (m), duration (s), heart rate, training effect. Location is city name only."""
    limit = max(1, min(int(limit), 50))
    start = date.fromisoformat(start_date) if start_date else None
    end = date.fromisoformat(end_date) if end_date else None
    acts = call_garmin("list_activities", lambda: garmin().activities(limit=limit, start_date=start, end_date=end)) or []
    return [_activity_summary(a) for a in acts]


@mcp.tool()
def get_activity(activity_id: int) -> dict:
    """Detail for one activity by id (from list_activities): summary metrics only, no GPS track."""
    data = call_garmin("get_activity", lambda: garmin().activity(activity_id)) or {}
    summary = data.get("summaryDTO") or {}
    out = {
        "activityId": data.get("activityId"),
        "activityName": data.get("activityName"),
        "type": (data.get("activityTypeDTO") or {}).get("typeKey"),
        "locationName": data.get("locationName"),
    }
    out.update(pick(summary, [
        "startTimeLocal", "distance", "duration", "movingDuration", "elevationGain", "averageSpeed",
        "averageHR", "maxHR", "minHR", "calories", "steps", "averageRunCadence", "trainingEffect",
        "anaerobicTrainingEffect", "trainingEffectLabel", "activityTrainingLoad", "averagePower",
        "maxPower", "differenceBodyBattery", "moderateIntensityMinutes", "vigorousIntensityMinutes",
        "averageTemperature",
    ]))
    return {k: v for k, v in out.items() if v is not None}


# ---------------------------------------------------------------------------
# ASGI app
# ---------------------------------------------------------------------------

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
