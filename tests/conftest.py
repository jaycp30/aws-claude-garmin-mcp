"""Test setup: import the server modules without AWS, Garmin or real secrets.

app.py reads MCP_BEARER_SECRET at import time, so a dummy value is set before
any test imports it. Tools talk to a FakeGarmin instead of the real API; all
data in the tests is synthetic.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))
os.environ.setdefault("MCP_BEARER_SECRET", "test-secret-not-real")
os.environ.setdefault("USER_TIMEZONE", "Asia/Manila")

import app  # noqa: E402


class FakeGarmin:
    """Stands in for GarminClient. Set attributes to the payloads a test needs."""

    def __init__(self, **payloads):
        self.payloads = payloads
        self.calls = []

    def _ret(self, name, *args):
        self.calls.append((name, args))
        value = self.payloads.get(name)
        return value(*args) if callable(value) else value

    def daily_summary(self, day):
        return self._ret("daily_summary", day)

    def sleep_range(self, start, end):
        return self._ret("sleep_range", start, end)

    def hrv_range(self, start, end):
        return self._ret("hrv_range", start, end)

    def body_battery_range(self, start, end):
        return self._ret("body_battery_range", start, end)

    def stress_range(self, start, end):
        return self._ret("stress_range", start, end)

    def steps_range(self, start, end):
        return self._ret("steps_range", start, end)

    def activities(self, limit=20, start=0, start_date=None, end_date=None):
        return self._ret("activities", limit, start_date, end_date)

    def activity(self, activity_id):
        return self._ret("activity", activity_id)

    def hr_zones(self):
        return self._ret("hr_zones")

    def vo2max_range(self, start, end):
        return self._ret("vo2max_range", start, end)

    def fitness_age(self, day):
        return self._ret("fitness_age", day)

    def daily_heart_rate(self, day):
        return self._ret("daily_heart_rate", day)

    def spo2(self, day):
        return self._ret("spo2", day)

    def activity_fit(self, activity_id):
        return self._ret("activity_fit", activity_id)


ZONES = [
    {"sport": "DEFAULT", "trainingMethod": "HR_MAX", "maxHeartRateUsed": 190,
     "zone1Floor": 95, "zone2Floor": 114, "zone3Floor": 133, "zone4Floor": 152, "zone5Floor": 171},
    {"sport": "RUNNING", "trainingMethod": "CUSTOM", "maxHeartRateUsed": 190,
     "zone1Floor": 90, "zone2Floor": 130, "zone3Floor": 145, "zone4Floor": 160, "zone5Floor": 175},
]


@pytest.fixture
def fake(monkeypatch):
    """Install a FakeGarmin (with zone sets) as the server's client; clear the zone cache."""
    client = FakeGarmin(hr_zones=ZONES)
    monkeypatch.setattr(app, "_client", client)
    monkeypatch.setattr(app, "_zone_cache", None)
    return client
