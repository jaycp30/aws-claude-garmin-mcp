"""Phase 3: FIT download -> segments, laps and a GPS-free time series.

The FIT files here are built with Garmin's own encoder from synthetic values,
including fake GPS positions, so the tests can prove GPS never reaches output.
"""
import io
import json
import zipfile

import pytest
from garmin_fit_sdk import Encoder, Profile

import app
import fit_timeseries as ft
from mcp.server.mcpserver.exceptions import ToolError

MN = Profile["mesg_num"]
T0 = 1_100_000_000  # an arbitrary FIT-epoch timestamp
FAKE_LAT, FAKE_LONG = 123456789, 987654321


def build_fit(seconds=120, sport="running"):
    """A run/walk workout: 60 s running, then walking; one lap; GPS on every record."""
    enc = Encoder()
    enc.write_mesg({"mesg_num": MN["FILE_ID"], "type": "activity", "manufacturer": "development", "time_created": T0})
    for i in range(seconds):
        running = i < 60
        enc.write_mesg({
            "mesg_num": MN["RECORD"], "timestamp": T0 + i, "heart_rate": 150 if running else 130,
            "cadence": 80 if running else 55, "fractional_cadence": 0.5 if running else 0.0,
            "enhanced_speed": 2.5 if running else 1.25, "distance": 2.5 * i, "power": 200 if running else 100,
            "enhanced_altitude": 10.0, "position_lat": FAKE_LAT, "position_long": FAKE_LONG,
        })
    enc.write_mesg({"mesg_num": MN["SPLIT"], "split_type": "interval_active", "start_time": T0,
                    "total_timer_time": float(seconds), "timestamp": T0 + seconds})
    enc.write_mesg({"mesg_num": MN["SPLIT"], "split_type": "rwd_walk", "start_time": T0 + 60,
                    "total_timer_time": 60.0, "total_distance": 75.0, "avg_heart_rate": 130, "max_heart_rate": 140,
                    "avg_speed": 1.25, "avg_cadence": 55, "timestamp": T0 + 120})
    enc.write_mesg({"mesg_num": MN["SPLIT"], "split_type": "rwd_run", "start_time": T0,
                    "total_timer_time": 60.0, "total_distance": 150.0, "avg_heart_rate": 150, "max_heart_rate": 160,
                    "avg_speed": 2.5, "avg_cadence": 80, "timestamp": T0 + 60,
                    "end_position_lat": FAKE_LAT, "end_position_long": FAKE_LONG})
    enc.write_mesg({"mesg_num": MN["LAP"], "timestamp": T0 + seconds, "start_time": T0,
                    "total_timer_time": float(seconds), "total_distance": 2.5 * seconds, "avg_heart_rate": 140,
                    "start_position_lat": FAKE_LAT, "start_position_long": FAKE_LONG, "lap_trigger": "manual"})
    enc.write_mesg({"mesg_num": MN["SESSION"], "timestamp": T0 + seconds, "start_time": T0,
                    "total_timer_time": float(seconds), "sport": sport})
    return bytes(enc.close())


def as_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def rows_of(out):
    """Parse the CSV series back into dicts (numbers as floats, empty as None)."""
    parsed = []
    for line in out["series"]:
        vals = [None if v == "" else (v if v.isalpha() else float(v)) for v in line.split(",")]
        parsed.append(dict(zip(out["series_columns"], vals)))
    return parsed


@pytest.fixture
def run_zip():
    return as_zip({"1_ACTIVITY.fit": build_fit()})


def test_segments_are_ordered_and_named(run_zip):
    out = ft.summarize(run_zip, 15, None, None, 720)
    segs = out["segments"]
    assert [(s["index"], s["type"], s["start_s"]) for s in segs] == [(1, "run", 0), (2, "walk", 60)]
    assert segs[0]["cadence"] == 160.0 and segs[0]["pace_s_per_km"] == 400
    assert (out["sport"], out["cadence_unit"]) == ("running", "steps/min")
    assert all(s["type"] != "whole_activity" for s in segs)


def test_series_buckets_and_columns(run_zip):
    out = ft.summarize(run_zip, 30, None, None, 720)
    rows = rows_of(out)
    assert [r["t_s"] for r in rows] == [0, 30, 60, 90]
    assert [r["segment"] for r in rows] == ["run", "run", "walk", "walk"]
    assert rows[0]["hr"] == 150 and rows[0]["cadence"] == 161.0  # (80 + 0.5) per leg x 2
    assert rows[2]["speed_mps"] == 1.25 and rows[2]["pace_s_per_km"] == 800
    assert rows[-1]["distance_m"] == 298


def test_window_limits_the_series(run_zip):
    out = ft.summarize(run_zip, 1, 55, 64, 720)
    assert [r["t_s"] for r in rows_of(out)] == list(range(55, 65))
    assert [s["type"] for s in out["segments"]] == ["run", "walk"]  # both touch the window
    narrow = ft.summarize(run_zip, 1, 70, 80, 720)
    assert [s["type"] for s in narrow["segments"]] == ["walk"]


def test_resolution_is_coarsened_to_respect_max_points(run_zip):
    out = ft.summarize(run_zip, 1, None, None, 10)
    assert out["resolution_s"] == 12 and len(out["series"]) <= 10
    assert "Raised from 1s" in out["resolution_note"]


def test_no_gps_anywhere_in_output(run_zip):
    text = json.dumps(ft.summarize(run_zip, 1, None, None, 720))
    assert str(FAKE_LAT) not in text and str(FAKE_LONG) not in text
    assert "position" not in text and "lat" not in text.replace("lap", "")


def test_rejects_non_zip():
    with pytest.raises(ft.FitError, match="not a zip"):
        ft.extract_fit(b"not a zip")


def test_rejects_zip_without_fit():
    with pytest.raises(ft.FitError, match="no .fit"):
        ft.extract_fit(as_zip({"readme.txt": b"hi"}))


def test_rejects_too_many_entries():
    with pytest.raises(ft.FitError, match="Unexpected download"):
        ft.extract_fit(as_zip({f"{i}.fit": b"x" for i in range(ft.MAX_ZIP_ENTRIES + 1)}))


def test_rejects_oversized_fit(monkeypatch):
    monkeypatch.setattr(ft, "MAX_FIT_BYTES", 1000)
    with pytest.raises(ft.FitError, match="too large"):
        ft.extract_fit(as_zip({"big.fit": b"\0" * 5000}))  # compresses tiny, inflates past the cap


def _with_declared_size(zip_bytes: bytes, size: int) -> bytes:
    """Rewrite the zip's declared uncompressed size (local header and central directory)."""
    import struct
    b = bytearray(zip_bytes)
    struct.pack_into("<I", b, 22, size)
    struct.pack_into("<I", b, b.find(b"PK\x01\x02") + 24, size)
    return bytes(b)


def test_understated_size_header_is_rejected_not_inflated():
    tampered = _with_declared_size(as_zip({"x.fit": b"\0" * 5000}), 100)
    with pytest.raises(ft.FitError, match="corrupt"):
        ft.extract_fit(tampered)


def test_overstated_size_header_over_cap_is_rejected(monkeypatch):
    monkeypatch.setattr(ft, "MAX_FIT_BYTES", 1000)
    tampered = _with_declared_size(as_zip({"x.fit": b"\0" * 10}), 5000)
    with pytest.raises(ft.FitError, match="too large"):
        ft.extract_fit(tampered)


def test_rejects_corrupt_fit():
    with pytest.raises(ft.FitError, match="decode"):
        ft.summarize(as_zip({"x.fit": b"\x0e\x10garbage-not-a-fit-file"}), 15, None, None, 720)


def test_tool_caches_download_and_validates(fake, run_zip, monkeypatch):
    monkeypatch.setattr(app, "_fit_cache", app.OrderedDict())
    fake.payloads["activity_fit"] = run_zip
    first = app.get_activity_timeseries(42, resolution_seconds=60)
    second = app.get_activity_timeseries(42, resolution_seconds=1, from_second=0, to_second=5)
    assert first["activityId"] == 42 and len(first["series"]) == 2
    assert second["window"] == {"from_second": 0, "to_second": 5}
    assert [c[0] for c in fake.calls].count("activity_fit") == 1  # second call served from cache
    with pytest.raises(ToolError, match="between 1 and 600"):
        app.get_activity_timeseries(42, resolution_seconds=0)
    one = app.get_activity_timeseries(42, resolution_seconds=1, from_second=10, to_second=10)
    assert [r.split(",")[0] for r in one["series"]] == ["10"]  # inclusive window: exactly one second
    with pytest.raises(ToolError, match="not be after"):
        app.get_activity_timeseries(42, from_second=11, to_second=10)


def test_tool_reports_bad_download_and_drops_it_from_cache(fake, monkeypatch):
    monkeypatch.setattr(app, "_fit_cache", app.OrderedDict())
    fake.payloads["activity_fit"] = b"not a zip"
    with pytest.raises(ToolError, match="not a zip"):
        app.get_activity_timeseries(7)
    assert 7 not in app._fit_cache


def test_cycling_cadence_is_rpm_not_doubled():
    out = ft.summarize(as_zip({"ride.fit": build_fit(sport="cycling")}), 30, None, None, 720)
    assert out["cadence_unit"] == "rpm"
    assert rows_of(out)[0]["cadence"] == 80.5  # recorded 80 + 0.5, unchanged
    assert out["segments"][0]["cadence"] == 80.0


def test_row_cap_holds_with_inclusive_window():
    out = ft.summarize(as_zip({"x.fit": build_fit(seconds=721)}), 1, 0, 720, 720)  # records at 0..720
    assert len(out["series"]) <= 720


@pytest.mark.parametrize("res,lo,hi,cap", [(1, 0, 720, 720), (10, 7, 26, 2), (1, 0, 0, 1), (15, 0, 4181, 720)])
def test_coarsen_never_exceeds_cap(res, lo, hi, cap):
    eff = ft.coarsen(res, lo, hi, cap)
    assert eff >= res and hi // eff - lo // eff + 1 <= cap


def test_exact_transition_window_returns_only_the_new_segment(run_zip):
    out = ft.summarize(run_zip, 1, 60, 60, 720)  # run covers [0, 60), walk starts at 60
    assert [s["type"] for s in out["segments"]] == ["walk"]
    assert rows_of(out)[0]["segment"] == "walk"


def test_encrypted_entry_is_a_fit_error():
    import struct
    b = bytearray(as_zip({"x.fit": b"data"}))
    # Set the "encrypted" general-purpose flag bit in the local and central headers.
    struct.pack_into("<H", b, 6, struct.unpack_from("<H", b, 6)[0] | 1)
    cd = b.find(b"PK\x01\x02")
    struct.pack_into("<H", b, cd + 8, struct.unpack_from("<H", b, cd + 8)[0] | 1)
    with pytest.raises(ft.FitError, match="encrypted"):
        ft.extract_fit(bytes(b))
