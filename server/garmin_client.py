#!/usr/bin/env python3
"""
Minimal client for the Garmin Connect Personal API (your own data only).

How auth works (per developer.garmin.com/gc-developer-program/personal/):
  1. You create a Personal API key on Garmin Connect Web. It is long-lived
     (30 days to 1 year). It comes from the GARMIN_API_KEY env var or the macOS
     Keychain, never from a file in this repo.
     Gotcha: the interactive `security add-generic-password ... -w` prompt
     silently truncates input at 128 characters, and Garmin keys are longer.
     Store it with `-w "$(pbpaste)"` instead of typing at the prompt.
  2. The key is exchanged for an OAuth2 access token valid for 24 hours.
     There are no refresh tokens: when it expires you simply ask for a new one.
  3. Every data request sends that token as "Authorization: Bearer <token>".

The token is kept in memory only, so each run of this script fetches a fresh
one. That avoids writing a live credential to disk.

Endpoint reference: Garmin's Personal API docs at
https://developer.garmin.com/gc-developer-program/personal/ (their spec isn't
redistributed in this repo).

Usage:
  python3 server/garmin_client.py smoke [--days N]      quick end-to-end check
  python3 server/garmin_client.py get <path> [k=v ...]   call any GET endpoint raw

Config (environment variables, all optional):
  GARMIN_API_KEY           the Personal API key; if unset, read from the Keychain
  GARMIN_KEYCHAIN_SERVICE  Keychain item name (default: garmin-personal-api-key)
  GARMIN_API_BASE          API host (default: https://personal.connectapi.garmin.com;
                           use https://personal.connectapi.garmin.cn for China accounts)
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import contextvars
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from typing import Any

KEYCHAIN_SERVICE = os.environ.get("GARMIN_KEYCHAIN_SERVICE", "garmin-personal-api-key")
API_BASE = os.environ.get("GARMIN_API_BASE", "https://personal.connectapi.garmin.com").rstrip("/")
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"

# Garmin caps how many days some range endpoints accept per call (from the spec).
MAX_DAYS_SLEEP = 31
MAX_DAYS_BODY_BATTERY = 31
MAX_DAYS_STRESS = 28
MAX_DAYS_STEPS = 28
MAX_DAYS_VO2MAX = 366  # verified live: 366 days works, 400 returns HTTP 400
MAX_DAYS_HRV = 366  # verified live: 366 days works, 400 returns HTTP 400

# Per-call cap. The server also sets an overall per-request deadline (see
# request_deadline) so several sequential calls can't add up past Lambda's
# 29 s timeout; each call gets whichever is shorter.
HTTP_TIMEOUT_SECONDS = 20
MIN_CALL_SECONDS = 1.0  # don't start a call with less time than this left

# Absolute time.monotonic() deadline for the current MCP request, or None (CLI use).
# A ContextVar, so it follows the request into the worker thread a sync tool runs in.
_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar("garmin_deadline", default=None)


@contextlib.contextmanager
def request_deadline(seconds: float):
    """Bound all Garmin calls made inside this block to `seconds` in total."""
    token = _deadline.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _deadline.reset(token)


def _call_timeout() -> float:
    """Seconds this call may take: the per-call cap, or less if the request deadline is near."""
    deadline = _deadline.get()
    if deadline is None:
        return HTTP_TIMEOUT_SECONDS
    remaining = deadline - time.monotonic()
    if remaining < MIN_CALL_SECONDS:
        raise GarminDeadlineError("Out of time for this request before calling Garmin.")
    return min(HTTP_TIMEOUT_SECONDS, remaining)


class GarminAPIError(RuntimeError):
    """Raised for any non-success response, with the status and a short body excerpt."""

    def __init__(self, message: str, status: int | None = None, path: str | None = None,
                 detail: str | None = None) -> None:
        super().__init__(message)
        self.status = status  # HTTP status, or None for network errors
        self.path = path      # endpoint path with digits masked (safe to log), see log_path()
        self.detail = detail  # short, redacted excerpt of Garmin's error body, see log_detail()


def log_path(url: str) -> str:
    """The URL's path only, with every digit run masked: no query string, dates or activity ids.

    "/hrv-service/hrv/daily/2026-12-01/2026-12-06?x=1" -> "/hrv-service/hrv/daily/#-#-#/#-#-#"
    """
    return re.sub(r"\d+", "#", urllib.parse.urlsplit(url).path)


def log_detail(body: str, limit: int = 200) -> str:
    """A loggable excerpt of an error body: whitespace collapsed, anything token-like masked, cut to `limit`.

    Garmin's 5xx bodies are generic error text, but this still runs before logging
    so a token echoed back in an error can never reach CloudWatch.
    """
    text = " ".join(body.split())
    text = re.sub(r"eyJ[\w-]+\.[\w-]+\.[\w-]*", "<jwt>", text)  # JWT access tokens
    text = re.sub(r"[A-Za-z0-9+/_=-]{40,}", "<long-token>", text)  # API keys and other long secrets
    return text[:limit]


class GarminDeadlineError(GarminAPIError):
    """The request's time budget ran out (before a call, or as a call timed out)."""


def read_api_key() -> str:
    """Return the API key: GARMIN_API_KEY env var if set, else the Keychain item."""
    env_key = os.environ.get("GARMIN_API_KEY", "").strip()
    return env_key or read_api_key_from_keychain()


def read_api_key_from_keychain(service: str = KEYCHAIN_SERVICE) -> str:
    """Read the Personal API key from the login Keychain.

    `security find-generic-password -w` prints only the secret. macOS may show
    an "allow access" prompt the first time python reads this item.
    """
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError:
        # Deliberately not echoing stderr details beyond the hint: nothing secret
        # is in them, but the useful fix is always the same.
        raise GarminAPIError(
            f"No Keychain item named '{service}'. Store your key with:\n"
            f"  security add-generic-password -a \"$USER\" -s {service} -w"
        ) from None
    key = result.stdout.strip()
    if not key:
        raise GarminAPIError(f"Keychain item '{service}' exists but is empty.")
    return key


def _build_ssl_context() -> ssl.SSLContext:
    """Default TLS context, plus certifi's CA bundle when the default has none.

    The python.org macOS installer ships Python without a CA bundle, so every
    HTTPS call fails with CERTIFICATE_VERIFY_FAILED. Adding certifi's roots
    keeps verification ON (never disable it). On Lambda the system bundle is
    present and this fallback is a no-op.
    """
    ctx = ssl.create_default_context()
    if ctx.cert_store_stats()["x509_ca"] == 0:
        try:
            import certifi  # optional dependency, only needed on bare Pythons

            ctx.load_verify_locations(certifi.where())
        except ImportError:
            pass  # fall through: the request will fail loudly with the TLS error
    return ctx


_SSL_CONTEXT = _build_ssl_context()


def _request(method: str, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
    """Send one HTTP request and return (status, body). Raises GarminAPIError on 4xx/5xx."""
    req = urllib.request.Request(url, method=method, headers=headers)
    timeout = _call_timeout()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CONTEXT) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        body = err.read()[:500].decode("utf-8", errors="replace")
        raise GarminAPIError(f"{method} {url} -> HTTP {err.code}: {body}", status=err.code,
                             path=log_path(url), detail=log_detail(body)) from None
    except TimeoutError:
        raise GarminDeadlineError(f"{method} {url} -> timed out after {timeout:.1f}s") from None
    except urllib.error.URLError as err:
        if isinstance(err.reason, TimeoutError):
            raise GarminDeadlineError(f"{method} {url} -> timed out after {timeout:.1f}s") from None
        raise GarminAPIError(f"{method} {url} -> network error: {err.reason}") from None


class GarminClient:
    def __init__(self, api_key: str | None = None, base_url: str = API_BASE) -> None:
        self._api_key = api_key or read_api_key()
        self._base = base_url
        self._token: str | None = None
        self._token_expires_at = 0.0  # epoch seconds

    # Auth.

    def _fetch_token(self) -> None:
        """Exchange the API key for a 24h access token.

        The endpoint answers with the bare token as text/plain (verified live;
        Garmin's docs don't say). Sending "Accept: application/json" here gets
        HTTP 406, so ask for text/plain explicitly.
        """
        _, body = _request(
            "POST",
            self._base + TOKEN_PATH,
            {"Authorization": f"ApiKey {self._api_key}", "Accept": "text/plain"},
        )
        token = body.decode("utf-8").strip()
        if not token or any(c.isspace() for c in token):
            raise GarminAPIError(f"Token response is not a bare token (length {len(token)}).")
        self._token = token
        # Renew 5 minutes early so a request never races the expiry.
        self._token_expires_at = _jwt_expiry(token, fallback_seconds=24 * 3600) - 300

    def _auth_header(self) -> dict[str, str]:
        if self._token is None or time.time() >= self._token_expires_at:
            self._fetch_token()
        return {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}

    # Generic GET.

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET a JSON endpoint. Returns None when Garmin answers 204 (no data)."""
        url = self._base + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            url += "?" + urllib.parse.urlencode(clean, doseq=True)
        status, body = _request("GET", url, self._auth_header())
        if status == 204 or not body:
            return None
        return json.loads(body)

    # Convenience wrappers (dates are datetime.date).

    def profile_settings(self) -> Any:
        return self.get("/userprofile-service/userprofile/settings")

    def daily_summary(self, day: date) -> Any:
        return self.get("/usersummary-service/usersummary/daily", {"calendarDate": day.isoformat()})

    def sleep_range(self, start: date, end: date) -> Any:
        _check_range(start, end, MAX_DAYS_SLEEP, "sleep")
        return self.get(
            "/sleep-service/sleep/dailySleepSummariesByDate",
            {"startDate": start.isoformat(), "endDate": end.isoformat()},
        )

    def hrv_range(self, start: date, end: date) -> Any:
        _check_range(start, end, MAX_DAYS_HRV, "HRV")
        return self.get(f"/hrv-service/hrv/daily/{start.isoformat()}/{end.isoformat()}")

    def body_battery_range(self, start: date, end: date) -> Any:
        _check_range(start, end, MAX_DAYS_BODY_BATTERY, "Body Battery")
        return self.get(
            "/wellness-service/wellness/bodyBattery/reports/daily",
            {"startDate": start.isoformat(), "endDate": end.isoformat()},
        )

    def stress_range(self, start: date, end: date) -> Any:
        _check_range(start, end, MAX_DAYS_STRESS, "stress")
        return self.get(f"/usersummary-service/stats/stress/daily/{start.isoformat()}/{end.isoformat()}")

    def steps_range(self, start: date, end: date) -> Any:
        _check_range(start, end, MAX_DAYS_STEPS, "steps")
        return self.get(f"/usersummary-service/stats/steps/daily/{start.isoformat()}/{end.isoformat()}")

    def activities(
        self,
        limit: int = 20,
        start: int = 0,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> Any:
        return self.get(
            "/activitylist-service/activities/search/activities",
            {
                "limit": limit,
                "start": start,
                "startDate": start_date.isoformat() if start_date else None,
                "endDate": end_date.isoformat() if end_date else None,
            },
        )

    def activity(self, activity_id: int) -> Any:
        return self.get(f"/activity-service/activity/{int(activity_id)}")

    def hr_zones(self) -> Any:
        """Heart-rate zone sets: one per sport the user configured, plus DEFAULT."""
        return self.get("/biometric-service/heartRateZones/v2")

    def vo2max_range(self, start: date, end: date) -> Any:
        """VO2 max ("MaxMet") estimates; Garmin records one per update, not one per day."""
        _check_range(start, end, MAX_DAYS_VO2MAX, "VO2 max")
        return self.get(f"/metrics-service/metrics/maxmet/daily/{start.isoformat()}/{end.isoformat()}")

    def fitness_age(self, day: date) -> Any:
        return self.get(f"/fitnessage-service/fitnessage/v2/{day.isoformat()}")

    def daily_heart_rate(self, day: date) -> Any:
        """All-day heart rate: [epoch_ms, bpm] pairs, about every 2 minutes."""
        return self.get("/wellness-service/wellness/dailyHeartRate", {"date": day.isoformat()})

    def activity_fit(self, activity_id: int) -> bytes:
        """The activity's original FIT file, as Garmin's download zip (bytes, not JSON)."""
        headers = {**self._auth_header(), "Accept": "application/octet-stream, application/zip, */*"}
        _, body = _request("GET", f"{self._base}/download-service/files/activity/{int(activity_id)}", headers)
        return body

    def spo2(self, day: date) -> Any:
        """Pulse-ox summary and hourly averages for one day (empty if Pulse Ox is off)."""
        return self.get(f"/wellness-service/wellness/daily/spo2acclimation/{day.isoformat()}")


def _jwt_expiry(token: str, fallback_seconds: int) -> float:
    """Read the `exp` claim (epoch seconds) from a JWT without verifying it.

    A JWT is header.payload.signature, each part base64url-encoded. We only
    need the payload's expiry to know when to renew; verifying the signature is
    the server's job, not ours. If the token isn't a JWT, assume the documented
    lifetime instead.
    """
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)  # restore stripped padding
        exp = json.loads(base64.urlsafe_b64decode(payload_b64))["exp"]
        return float(exp)
    except (IndexError, ValueError, KeyError, TypeError):
        return time.time() + fallback_seconds


def _check_range(start: date, end: date, max_days: int, label: str) -> None:
    """Fail before calling Garmin if a range breaks its documented per-call limit."""
    days = (end - start).days + 1
    if days < 1:
        raise ValueError(f"{label}: end date is before start date")
    if days > max_days:
        raise ValueError(f"{label}: {days} days requested, Garmin allows at most {max_days} per call")


# CLI.

def _describe(label: str, data: Any) -> None:
    """Print a short, readable view of a response: shape, keys, first record."""
    print(f"\n== {label} ==")
    if data is None:
        print("  (no data: HTTP 204)")
        return
    sample = data
    if isinstance(data, list):
        print(f"  list of {len(data)} item(s)")
        sample = data[0] if data else None
    elif isinstance(data, dict):
        print(f"  object with {len(data)} field(s)")
    if sample is not None:
        text = json.dumps(sample, indent=2, default=str)
        print("  first record:" if isinstance(data, list) else "  body:")
        print("\n".join("    " + line for line in text.splitlines()[:40]))
        if text.count("\n") >= 40:
            print("    ... (truncated)")


def cmd_smoke(days: int) -> int:
    client = GarminClient()
    end = date.today()
    start = end - timedelta(days=days - 1)
    checks = [
        ("profile settings", client.profile_settings),
        (f"sleep {start}..{end}", lambda: client.sleep_range(start, end)),
        (f"HRV {start}..{end}", lambda: client.hrv_range(start, end)),
        (f"Body Battery {start}..{end}", lambda: client.body_battery_range(start, end)),
    ]
    failures = 0
    for label, call in checks:
        try:
            _describe(label, call())
        except (GarminAPIError, ValueError) as err:
            failures += 1
            print(f"\n== {label} ==\n  FAILED: {err}")
    print(f"\n{len(checks) - failures}/{len(checks)} checks passed")
    return 1 if failures else 0


def cmd_get(path: str, pairs: list[str]) -> int:
    params = dict(p.split("=", 1) for p in pairs)
    print(json.dumps(GarminClient().get(path, params), indent=2, default=str))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    smoke = sub.add_parser("smoke", help="end-to-end check against your account")
    smoke.add_argument("--days", type=int, default=7)
    raw = sub.add_parser("get", help="GET any endpoint, e.g. get /hrv-service/hrv/2026-11-28")
    raw.add_argument("path")
    raw.add_argument("params", nargs="*", help="query params as key=value")
    args = parser.parse_args()

    try:
        if args.cmd == "smoke":
            return cmd_smoke(args.days)
        return cmd_get(args.path, args.params)
    except GarminAPIError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
