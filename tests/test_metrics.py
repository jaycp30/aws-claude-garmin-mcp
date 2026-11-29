"""Phase 2: new tools and fields. All data here is synthetic."""
from datetime import datetime

import app

NEED = {"calendarDate": "2026-11-22", "baseline": 480, "actual": 500, "feedback": "INCREASED",
        "recommendedBedtimeStartMins": 1310, "recommendedBedtimeEndMins": 1330}


def test_hhmm():
    assert app.hhmm(1310) == "21:50"
    assert app.hhmm(5) == "00:05"
    assert app.hhmm(None) is None


def test_sleep_need_kept_on_nights_without_sleep(fake):
    fake.payloads["sleep_range"] = [{"calendarDate": None, "sleepNeed": NEED}]
    day = app.get_sleep("2026-11-22", "2026-11-22")["days"][0]
    assert day["note"] == "no data"
    assert day["sleep_need_minutes"] == 500 and day["recommended_bedtime"] == "21:50-22:10"


def test_effort_scales_rpe_and_names_feel():
    assert app._effort({"directWorkoutRpe": 40, "directWorkoutFeel": 75}) == {
        "perceived_exertion_1_to_10": 4.0, "feel": "strong"}
    assert app._effort({}) == {}


def test_split_summaries_readable_types():
    detail = {"splitSummaries": [
        {"splitType": "RWD_RUN", "noOfSplits": 15, "distance": 5800.4, "averageHR": 155.0, "startLatitude": 1.0},
        {"splitType": "SOMETHING_NEW", "noOfSplits": 1},
    ]}
    rows = app._split_summaries(detail)
    assert rows[0] == {"type": "run", "segments": 15, "distance": 5800.4, "averageHR": 155.0}
    assert rows[1]["type"] == "something_new"


def test_get_activity_adds_dynamics_effort_and_splits(fake):
    listed = {"activityId": 5, "activityType": {"typeKey": "running"}, "avgPower": 186.0,
              "avgGroundContactTime": 305.0, "fastestSplit_1000": 446.0, "endLatitude": 9.9}
    fake.payloads["activities"] = [listed]
    fake.payloads["activity"] = {"activityId": 5, "summaryDTO": {
        "startTimeLocal": "2026-11-29T18:00:00.0", "directWorkoutRpe": 40, "normalizedPower": 201.0,
        "endLatitude": 9.9}, "splitSummaries": [{"splitType": "RWD_WALK", "noOfSplits": 15}]}
    out = app.get_activity(5)
    assert (out["avgPower"], out["avgGroundContactTime"], out["fastestSplit_1000"]) == (186.0, 305.0, 446.0)
    assert out["normPower"] == 201.0  # filled from the detail endpoint under the list's name
    assert out["perceived_exertion_1_to_10"] == 4.0
    assert out["split_summaries"] == [{"type": "walk", "segments": 15}]
    assert "endLatitude" not in out


def test_get_hr_zones(fake):
    out = app.get_hr_zones()
    assert out["count"] == 2 and out["zone_sets"]["RUNNING"]["zones"]["zone_5"]["max_bpm"] is None


def test_vo2max_flattens_and_sorts(fake):
    fake.payloads["vo2max_range"] = [
        {"generic": {"calendarDate": "2026-11-22", "vo2MaxPreciseValue": 42.6, "vo2MaxValue": 43.0}, "cycling": None},
        {"generic": {"calendarDate": "2026-11-15", "vo2MaxPreciseValue": 42.9, "vo2MaxValue": 43.0}, "cycling": None},
    ]
    out = app.get_vo2max("2026-11-01", "2026-11-29")
    assert [e["date"] for e in out["estimates"]] == ["2026-11-15", "2026-11-22"]
    assert out["estimates"][0] == {"date": "2026-11-15", "kind": "running", "vo2MaxPreciseValue": 42.9, "vo2MaxValue": 43.0}


def test_fitness_age_components(fake):
    fake.payloads["fitness_age"] = {"chronologicalAge": 40, "fitnessAge": 36.123, "components": {
        "rhr": {"value": 60, "targetValue": 55, "unexpected": "x"}}}
    out = app.get_fitness_age("2026-11-29")
    assert out["fitnessAge"] == 36.12
    assert out["components"] == {"rhr": {"value": 60, "targetValue": 55}}


def _ms(hh, mm):
    return int(datetime(2026, 11, 29, hh, mm, tzinfo=app.USER_TZ).timestamp() * 1000)


def test_daily_heart_rate_buckets_in_local_time(fake):
    fake.payloads["daily_heart_rate"] = {"restingHeartRate": 60, "heartRateValues": [
        [_ms(8, 0), 70], [_ms(8, 2), 80], [_ms(8, 14), None], [_ms(8, 16), 100]]}
    out = app.get_daily_heart_rate("2026-11-29", bucket_minutes=15)
    assert out["buckets"] == [
        {"start": "08:00", "avg": 75, "min": 70, "max": 80},
        {"start": "08:15", "avg": 100, "min": 100, "max": 100},
    ]


def test_daily_heart_rate_buckets_align_to_local_midnight(fake):
    fake.payloads["daily_heart_rate"] = {"heartRateValues": [[_ms(0, 40), 50], [_ms(0, 50), 70]]}
    out = app.get_daily_heart_rate("2026-11-29", bucket_minutes=45)
    assert [b["start"] for b in out["buckets"]] == ["00:00", "00:45"]


def test_daily_heart_rate_clamps_bucket_size(fake):
    fake.payloads["daily_heart_rate"] = {"restingHeartRate": 60, "heartRateValues": []}
    assert app.get_daily_heart_rate("2026-11-29", bucket_minutes=1)["bucket_minutes"] == 5


def test_spo2_off_is_no_data(fake):
    fake.payloads["spo2"] = {"averageSpO2": None, "spO2HourlyAverages": [[_ms(1, 0), None, 36.8]]}
    out = app.get_spo2("2026-11-29")
    assert out["note"] == "no data" and "Pulse Ox" in out["hint"]


def test_fitness_age_accepts_documented_array_and_uses_newest(fake):
    fake.payloads["fitness_age"] = [
        {"fitnessAge": 40.0, "lastUpdated": "2026-11-01T00:00:00.0"},
        {"fitnessAge": 36.0, "lastUpdated": "2026-11-29T00:00:00.0"},
    ]
    assert app.get_fitness_age("2026-11-29")["fitnessAge"] == 36.0


def test_fitness_age_empty_is_no_data(fake):
    fake.payloads["fitness_age"] = []
    assert app.get_fitness_age("2026-11-29")["note"] == "no data"


def test_vo2max_keeps_rowing_estimate(fake):
    fake.payloads["vo2max_range"] = [
        {"generic": None, "cycling": None, "rowing": {"calendarDate": "2026-11-20", "vo2MaxPreciseValue": 48.1}},
    ]
    out = app.get_vo2max("2026-11-01", "2026-11-29")
    assert out["estimates"] == [{"date": "2026-11-20", "kind": "rowing", "vo2MaxPreciseValue": 48.1}]
