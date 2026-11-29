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
    except GarminAPIError as err:
        log.error("tool=%s garmin_error=%s", label, err)
        raise ToolError("Garmin request failed. Try again shortly or narrow the date range.") from None
    finally:
        log.info("tool=%s ms=%d", label, (time.monotonic() - started) * 1000)


# ---------------------------------------------------------------------------
# Heart-rate zones: Garmin keeps one zone set per sport (e.g. RUNNING) plus a
# DEFAULT set that every other sport uses. An activity's hrTimeInZone_N
# seconds are counted against the set for its sport, so a walk is scored on
# DEFAULT zones even when custom running zones exist. We return the set used
# next to the seconds, so the numbers can't be misread.
# ---------------------------------------------------------------------------

ZONE_CACHE_SECONDS = 900
_zone_cache: tuple[float, dict[str, dict]] | None = None

# Substring of Garmin's activity typeKey -> the zone set's "sport" value.
SPORT_ZONE_MATCH = (("running", "RUNNING"), ("cycling", "CYCLING"), ("biking", "CYCLING"), ("swimming", "SWIMMING"))


def zones_from_floors(z: dict) -> dict:
    """Turn Garmin's zone floors into explicit inclusive bpm ranges: z5 has no upper bound."""
    floors = [z.get(f"zone{i}Floor") for i in range(1, 6)]
    zones = {}
    for i, floor in enumerate(floors):
        upper = floors[i + 1] - 1 if i < 4 and floors[i + 1] is not None else None
        zones[f"zone_{i + 1}"] = {"min_bpm": floor, "max_bpm": upper}
    return zones


def hr_zone_sets() -> dict[str, dict]:
    """Zone sets keyed by sport, cached briefly because they rarely change."""
    global _zone_cache
    if _zone_cache and time.monotonic() - _zone_cache[0] < ZONE_CACHE_SECONDS:
        return _zone_cache[1]
    raw = call_garmin("hr_zones", lambda: garmin().hr_zones()) or []
    sets = {
        z["sport"]: {
            "sport": z["sport"],
            "method": z.get("trainingMethod"),
            "max_hr_used": z.get("maxHeartRateUsed"),
            "resting_hr_used": z.get("restingHeartRateUsed"),
            # Garmin sends 0 when no lactate threshold is set; 0 bpm isn't a real value.
            "lactate_threshold_hr_used": z.get("lactateThresholdHeartRateUsed") or None,
            "zones": zones_from_floors(z),
        }
        for z in raw if isinstance(z, dict) and z.get("sport")
    }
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


# ---------------------------------------------------------------------------
# MCP server and tools (all read-only)
# ---------------------------------------------------------------------------

mcp = MCPServer(
    name="garmin",
    instructions=(
        "Read-only access to the user's own Garmin Connect health and activity data. "
        "Dates are YYYY-MM-DD in the user's local time zone; omit them for the last 7 days. "
        "Range tools return one record per date; a day marked 'no data' usually means the "
        "watch wasn't worn or hasn't synced (get_daily_summary shows the last sync time). "
        "Activity HR-zone seconds are counted against the zone set named in hr_zone_set."
    ),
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


@mcp.tool()
def get_sleep(start_date: str | None = None, end_date: str | None = None) -> dict:
    """Nightly sleep, one record per date: duration, deep/light/REM/awake minutes, sleep score, sleep heart rate and respiration. Max 31 days."""
    start, end = parse_range(start_date, end_date)
    nights = call_garmin("get_sleep", lambda: garmin().sleep_range(start, end)) or []
    by_date = {}
    for n in nights:
        if not n.get("calendarDate"):  # Garmin's placeholder for a night with no sleep recorded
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
        }
    return range_result(start, end, fill_days(by_date, start, end))


HRV_NO_BASELINE = (
    "weekly_avg and baseline are null until Garmin has about 3 weeks of overnight HRV "
    "readings (status ONBOARDING or NONE)."
)


@mcp.tool()
def get_hrv(start_date: str | None = None, end_date: str | None = None) -> dict:
    """Nightly heart-rate variability, one record per date: last-night average and 5-min high, weekly average, baseline, status. Max 31 days."""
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
            "baseline": s.get("baseline"),
            "status": s.get("status"),
            "feedback": s.get("feedbackPhrase"),
        }
        if row["weekly_avg"] is None or row["baseline"] is None:
            row["baseline_note"] = HRV_NO_BASELINE
        by_date[row["date"]] = row
    return range_result(start, end, fill_days(by_date, start, end))


@mcp.tool()
def get_body_battery(start_date: str | None = None, end_date: str | None = None) -> dict:
    """Daily Body Battery, one record per date: charged, drained, lowest, highest and latest value. Max 31 days."""
    start, end = parse_range(start_date, end_date)
    days = call_garmin("get_body_battery", lambda: garmin().body_battery_range(start, end)) or []
    by_date = {}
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
}

# Only the detail endpoint has these. Mapped to list-style names (avg/max prefix).
DETAIL_EXTRAS = {
    "minHR": "minHR", "averagePower": "avgPower", "maxPower": "maxPower",
    "differenceBodyBattery": "differenceBodyBattery", "averageTemperature": "averageTemperature",
}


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
    d = date.fromisoformat(day)
    acts = call_garmin("get_activity.list", lambda: garmin().activities(limit=50, start_date=d, end_date=d)) or []
    return next((a for a in acts if a.get("activityId") == activity_id), None)


@mcp.tool()
def get_activity(activity_id: int) -> dict:
    """Everything list_activities has for one workout (same field names, including HR-zone seconds) plus min HR, power, Body Battery change and temperature. No GPS track."""
    activity_id = int(activity_id)
    data = call_garmin("get_activity", lambda: garmin().activity(activity_id)) or {}
    if not data:
        raise ToolError(f"No activity {activity_id} found.")
    summary = data.get("summaryDTO") or {}
    listed = _find_listed(activity_id, (summary.get("startTimeLocal") or "")[:10])
    sets = hr_zone_sets()

    if listed:
        out = _activity_summary(listed, sets)
    else:
        out = {
            "activityId": data.get("activityId"),
            "activityName": data.get("activityName"),
            "locationName": data.get("locationName"),
            "type": (data.get("activityTypeDTO") or {}).get("typeKey"),
        }
        out.update({list_key: _tidy(summary[k]) for k, list_key in DETAIL_TO_LIST.items() if summary.get(k) is not None})
        out["hr_zone_set"] = zone_set_for(out["type"], sets)
        out["note"] = "HR-zone seconds unavailable: this activity wasn't found in Garmin's activity list."
    out.update({name: _tidy(summary[k]) for k, name in DETAIL_EXTRAS.items() if summary.get(k) is not None})
    if out.get("hr_zone_set"):
        out["hr_zones"] = sets[out["hr_zone_set"]]["zones"]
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
