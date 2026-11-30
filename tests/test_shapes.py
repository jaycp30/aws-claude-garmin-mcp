"""Phase 1: every tool returns one JSON object, range tools return one record per date,
and get_activity is a superset of the list entry. All data here is synthetic."""
from datetime import date

import pytest

import app
from mcp.server.mcpserver.exceptions import ToolError


def test_each_day_is_inclusive():
    assert app.each_day(date(2026, 1, 30), date(2026, 2, 1)) == ["2026-01-30", "2026-01-31", "2026-02-01"]


def test_fill_days_marks_gaps_explicitly():
    rows = app.fill_days({"2026-01-02": {"date": "2026-01-02", "x": 1}}, date(2026, 1, 1), date(2026, 1, 3))
    assert rows == [
        {"date": "2026-01-01", "note": "no data"},
        {"date": "2026-01-02", "x": 1},
        {"date": "2026-01-03", "note": "no data"},
    ]


def test_range_result_counts_days_with_data():
    days = [{"date": "a", "note": "no data"}, {"date": "b", "x": 1}]
    out = app.range_result(date(2026, 1, 1), date(2026, 1, 2), days)
    assert (out["count"], out["days_with_data"], out["days"]) == (2, 1, days)


def test_parse_day_rejects_bad_format():
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        app.parse_day("29/11/2026", "day")
    assert app.parse_day(None, "day") is None


def test_zones_from_floors_gives_inclusive_ranges():
    zones = app.zones_from_floors({"zone1Floor": 90, "zone2Floor": 130, "zone3Floor": 145,
                                   "zone4Floor": 160, "zone5Floor": 175})
    assert zones["zone_1"] == {"min_bpm": 90, "max_bpm": 129}
    assert zones["zone_4"] == {"min_bpm": 160, "max_bpm": 174}
    assert zones["zone_5"] == {"min_bpm": 175, "max_bpm": None}


def test_zones_with_missing_floors_are_left_out_not_half_defined():
    zones = app.zones_from_floors({"zone1Floor": 90, "zone2Floor": 130, "zone3Floor": None,
                                   "zone4Floor": 160, "zone5Floor": 0})
    # zone 2 lost its upper bound (zone 3 missing), zone 3 has no floor, zone 5's floor is "not set" (0)
    assert zones == {"zone_1": {"min_bpm": 90, "max_bpm": 129}}


def test_zone_set_with_gaps_gets_a_note(fake):
    fake.payloads["hr_zones"] = [{"sport": "DEFAULT", "zone1Floor": 95, "zone2Floor": 114}]
    zset = app.get_hr_zones()["zone_sets"]["DEFAULT"]
    assert list(zset["zones"]) == ["zone_1"] and "omitted" in zset["note"]


@pytest.mark.parametrize("type_key,expected", [
    ("running", "RUNNING"), ("trail_running", "RUNNING"), ("treadmill_running", "RUNNING"),
    ("walking", "DEFAULT"), ("hiking", "DEFAULT"), ("road_biking", "DEFAULT"), (None, "DEFAULT"),
])
def test_zone_set_for_falls_back_to_default(type_key, expected):
    sets = {"DEFAULT": {}, "RUNNING": {}}  # no CYCLING set configured -> cycling uses DEFAULT
    assert app.zone_set_for(type_key, sets) == expected


def test_zone_set_for_without_any_sets():
    assert app.zone_set_for("running", {}) is None


def test_sleep_returns_every_night_in_range(fake):
    placeholder = {"calendarDate": None, "sleepNeed": {"calendarDate": "2026-11-22"}}
    night = {"calendarDate": "2026-11-23", "sleepTimeSeconds": 25200, "deepSleepSeconds": 3600,
             "sleepScores": {"overall": {"value": 80}}}
    fake.payloads["sleep_range"] = [placeholder, night]
    out = app.get_sleep("2026-11-22", "2026-11-24")
    assert out["count"] == 3 and out["days_with_data"] == 1
    assert [d["date"] for d in out["days"]] == ["2026-11-22", "2026-11-23", "2026-11-24"]
    assert out["days"][0]["note"] == "no data"
    assert out["days"][1]["sleep_minutes"] == 420 and out["days"][1]["overall_score"] == 80


def test_hrv_fills_missing_nights_and_explains_null_baseline(fake):
    fake.payloads["hrv_range"] = {"hrvSummaries": [
        {"calendarDate": "2026-11-23", "lastNightAvg": 40, "weeklyAvg": None, "baseline": None, "status": "ONBOARDING"},
    ]}
    out = app.get_hrv("2026-11-22", "2026-11-23")
    assert out["days"][0] == {"date": "2026-11-22", "note": "no data"}
    night = out["days"][1]
    assert night["weekly_avg"] is None and night["baseline"] is None  # explicit, not dropped
    assert "3 weeks" in out["baseline_note"] and "baseline_note" not in night


def test_body_battery_empty_day_is_no_data(fake):
    fake.payloads["body_battery_range"] = [
        {"date": "2026-11-22", "charged": None, "drained": None, "bodyBatteryValuesArray": []},
        {"date": "2026-11-23", "charged": 30, "drained": 40, "bodyBatteryValuesArray": [[1, 50], [2, 20], [3, 35]]},
    ]
    out = app.get_body_battery("2026-11-22", "2026-11-23")
    assert out["days"][0]["note"] == "no data"
    assert out["days"][1] == {"date": "2026-11-23", "charged": 30, "drained": 40, "lowest": 20, "highest": 50}


def test_body_battery_has_no_latest_and_points_to_daily_summary(fake):
    # Real case, 2026-11-30: today's array ended at a 100 peak during sleep, while
    # the true current level (daily summary) was 91. The array's last point is not
    # "latest", so the tool must not offer one, and must say where the real one is.
    fake.payloads["body_battery_range"] = [
        {"date": "2026-11-30", "charged": 47, "drained": 9,
         "bodyBatteryValuesArray": [[1, 53], [2, 65], [3, 91], [4, 100]]},
    ]
    day = app.get_body_battery("2026-11-30", "2026-11-30")["days"][0]
    assert "latest" not in day and (day["lowest"], day["highest"]) == (53, 100)
    assert "get_daily_summary" in app.get_body_battery.__doc__


def test_stress_hides_garmin_sentinels(fake):
    fake.payloads["stress_range"] = [{"calendarDate": "2026-11-22", "values": {"overallStressLevel": -1}}]
    out = app.get_stress("2026-11-22", "2026-11-22")
    assert out["days"] == [{"date": "2026-11-22", "note": "no data"}]


def test_steps_renames_date_key(fake):
    fake.payloads["steps_range"] = [{"calendarDate": "2026-11-22", "totalSteps": 5000, "stepGoal": 7000}]
    out = app.get_steps("2026-11-22", "2026-11-22")
    assert out["days"] == [{"date": "2026-11-22", "totalSteps": 5000, "stepGoal": 7000}]


LISTED_RUN = {
    "activityId": 111, "activityName": "Morning Run", "startTimeLocal": "2026-11-29 06:00:00",
    "activityType": {"typeKey": "running"}, "averageHR": 150.0, "averageRunningCadenceInStepsPerMinute": 160.5,
    "aerobicTrainingEffect": 3.1, "hrTimeInZone_2": 1200.4, "startLatitude": 1.23, "ownerFullName": "Someone",
}
DETAIL_RUN = {
    "activityId": 111, "activityName": "Morning Run", "activityTypeDTO": {"typeKey": "running"},
    "summaryDTO": {"startTimeLocal": "2026-11-29T06:00:00.0", "averageHR": 150.0, "averageRunCadence": 160.5,
                   "trainingEffect": 3.1, "minHR": 90.0, "averagePower": 250.0, "maxPower": 400.0,
                   "startLatitude": 1.23},
}


def test_list_activities_is_one_object_with_zone_sets(fake):
    walk = {"activityId": 222, "activityType": {"typeKey": "walking"}}
    fake.payloads["activities"] = [LISTED_RUN, walk]
    out = app.list_activities(limit=5)
    assert out["count"] == 2
    assert [a["hr_zone_set"] for a in out["activities"]] == ["RUNNING", "DEFAULT"]
    assert set(out["hr_zone_sets"]) == {"RUNNING", "DEFAULT"}
    assert "startLatitude" not in out["activities"][0] and "ownerFullName" not in out["activities"][0]


def test_get_activity_is_superset_of_list_entry(fake):
    fake.payloads["activity"] = DETAIL_RUN
    fake.payloads["activities"] = [LISTED_RUN]
    out = app.get_activity(111)
    listed = app.list_activities(limit=1)["activities"][0]
    assert set(listed) <= set(out)  # every list field is present, under the same name
    assert out["hrTimeInZone_2"] == 1200.4
    assert out["averageRunningCadenceInStepsPerMinute"] == 160.5 and "averageRunCadence" not in out
    assert (out["minHR"], out["avgPower"], out["maxPower"]) == (90.0, 250.0, 400.0)
    assert out["hr_zones"]["zone_2"] == {"min_bpm": 130, "max_bpm": 144}
    assert "startLatitude" not in out


def test_get_activity_falls_back_to_detail_names(fake):
    fake.payloads["activity"] = DETAIL_RUN
    fake.payloads["activities"] = []  # not found in the list
    out = app.get_activity(111)
    assert out["aerobicTrainingEffect"] == 3.1 and out["averageRunningCadenceInStepsPerMinute"] == 160.5
    assert "zone seconds unavailable" in out["note"].lower()


def test_get_activity_survives_malformed_start_time(fake):
    detail = {**DETAIL_RUN, "summaryDTO": {**DETAIL_RUN["summaryDTO"], "startTimeLocal": "not-a-date"}}
    fake.payloads["activity"] = detail
    fake.payloads["activities"] = [LISTED_RUN]
    out = app.get_activity(111)
    assert out["activityId"] == 111 and "note" in out  # detail-only fallback, not an error
    assert not any(c[0] == "activities" for c in fake.calls)  # never searched with a bad date


def test_get_activity_unknown_id(fake):
    fake.payloads["activity"] = None
    with pytest.raises(ToolError, match="No activity"):
        app.get_activity(999)


def test_garmin_404_becomes_not_found(fake):
    from garmin_client import GarminAPIError

    def missing(_id):
        raise GarminAPIError("GET x -> HTTP 404: {}", status=404)

    fake.payloads["activity"] = missing
    with pytest.raises(ToolError, match="no such item"):
        app.get_activity(1)


def test_hrv_baseline_is_allowlisted(fake):
    fake.payloads["hrv_range"] = {"hrvSummaries": [{
        "calendarDate": "2026-11-23", "lastNightAvg": 60, "weeklyAvg": 58, "status": "BALANCED",
        "baseline": {"lowUpper": 50, "balancedLow": 55, "balancedUpper": 70, "markerValue": 0.4,
                     "ownerFullName": "Someone"},
    }]}
    night = app.get_hrv("2026-11-23", "2026-11-23")["days"][0]
    assert night["baseline"] == {"lowUpper": 50, "balancedLow": 55, "balancedUpper": 70, "markerValue": 0.4}


def test_hrv_rejects_huge_range_before_calling_garmin(monkeypatch):
    import garmin_client
    client = garmin_client.GarminClient(api_key="unused")
    monkeypatch.setattr(app, "_client", client)
    monkeypatch.setattr(client, "get", lambda *a, **k: pytest.fail("Garmin must not be called"))
    with pytest.raises(ToolError, match="at most 366"):
        app.get_hrv("0001-01-01", "9999-12-31")


def test_garmin_error_log_has_no_url_or_body(fake, caplog):
    from garmin_client import GarminAPIError

    def boom(_day):
        raise GarminAPIError("GET https://example.invalid/x/2026-11-29 -> HTTP 500: private-marker", status=500)

    fake.payloads["daily_summary"] = boom
    with caplog.at_level("INFO", logger="garmin-mcp"), pytest.raises(ToolError):
        app.get_daily_summary("2026-11-29")
    text = caplog.text
    assert "status=500" in text
    assert "example.invalid" not in text and "private-marker" not in text and "2026-11-29" not in text


def test_malformed_start_time_log_has_no_activity_id(fake, caplog):
    detail = {**DETAIL_RUN, "activityId": 987654321,
              "summaryDTO": {**DETAIL_RUN["summaryDTO"], "startTimeLocal": "not-a-date"}}
    fake.payloads["activity"] = detail
    with caplog.at_level("WARNING", logger="garmin-mcp"):
        app.get_activity(987654321)
    assert "malformed_start_time" in caplog.text and "987654321" not in caplog.text


@pytest.mark.parametrize("type_key", ["rowing", "indoor_rowing"])
def test_rowing_uses_rowing_zones_when_configured(type_key):
    assert app.zone_set_for(type_key, {"DEFAULT": {}, "ROWING": {}}) == "ROWING"
    assert app.zone_set_for(type_key, {"DEFAULT": {}}) == "DEFAULT"
