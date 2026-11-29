"""Turn a Garmin activity download (a zip holding one .FIT file) into compact,
GPS-free laps, run/walk segments and a downsampled time series.

Why a separate module: FIT decoding has nothing to do with MCP or HTTP, so it
can be unit-tested on its own with synthetic messages.

Privacy: only the fields named below are ever read. FIT files also carry GPS
positions (position_lat/long, nec/swc bounding boxes) and device serials;
nothing here touches them, so they can't leak into tool output.

Units in the output:
  t_s / start_s     seconds since the activity started
  series            one comma-separated string per bucket, in series_columns
                    order (empty = no reading). Strings, not nested arrays,
                    because the JSON is pretty-printed and arrays would put
                    every number on its own line.
  speed_mps         meters per second; pace_s_per_km is 1000 / speed
  cadence           in cadence_unit: steps/min for foot sports (FIT stores strides
                    per minute per leg, so x2), rpm for cycling, strokes/min for
                    swimming and rowing
"""

from __future__ import annotations

import io
import zipfile
import zlib
from typing import Any

from garmin_fit_sdk import Decoder, Stream

# Zip-bomb guard: a 70-minute run is ~0.3 MB uncompressed; even a 24 h
# ultra is a few MB. Anything far larger is refused rather than inflated.
MAX_FIT_BYTES = 32 * 1024 * 1024
MAX_ZIP_ENTRIES = 5

# Below this speed, pace is meaningless (standing still) and would be huge.
MIN_SPEED_FOR_PACE = 0.3

SEGMENT_TYPES = {"rwd_run": "run", "rwd_walk": "walk", "rwd_stand": "stand"}

SERIES_COLUMNS = ["t_s", "hr", "hr_max", "cadence", "speed_mps", "pace_s_per_km",
                  "power_w", "distance_m", "altitude_m", "segment"]


class FitError(ValueError):
    """The download wasn't a readable FIT activity."""


def extract_fit(zip_bytes: bytes) -> bytes:
    """Return the .fit file inside Garmin's download zip, refusing oversized content."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile:
        raise FitError("Garmin's download was not a zip file.") from None
    entries = zf.infolist()
    if not entries or len(entries) > MAX_ZIP_ENTRIES:
        raise FitError(f"Unexpected download: {len(entries)} files in the zip.")
    fits = [e for e in entries if e.filename.lower().endswith(".fit")]
    if not fits:
        raise FitError("The download contained no .fit file.")
    entry = fits[0]
    if entry.flag_bits & 0x1:
        # Encrypted entry: zipfile would raise RuntimeError asking for a password.
        raise FitError("Garmin's download zip is encrypted and can't be read.")
    # Two independent limits on how much we inflate:
    # 1. The declared size, checked before reading. Python's zipfile never returns
    #    more than this, so a header that understates the size gets truncated data
    #    and a "Bad CRC-32" error (caught below), never a bigger allocation.
    # 2. The bounded read. It caps memory even if zipfile's behaviour changed.
    if entry.file_size > MAX_FIT_BYTES:
        raise FitError("The FIT file is too large to process.")
    try:
        with zf.open(entry) as fh:
            data = fh.read(MAX_FIT_BYTES + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError):
        # Corrupt or tampered archive (bad CRC, truncated or invalid deflate stream).
        raise FitError("Garmin's download zip is corrupt.") from None
    if len(data) > MAX_FIT_BYTES:
        raise FitError("The FIT file is too large to process.")
    return data


def decode(fit_bytes: bytes) -> dict[str, list[dict]]:
    """Decode FIT bytes into message lists (timestamps left as FIT epoch seconds)."""
    messages, errors = Decoder(Stream.from_byte_array(bytearray(fit_bytes))).read(convert_datetimes_to_dates=False)
    if errors:
        raise FitError(f"Couldn't decode the FIT file: {errors[0]}")
    return messages


def _r(value: Any, digits: int = 1) -> Any:
    return round(value, digits) if isinstance(value, float) else value


# FIT cadence means different things per sport. Only foot sports store strides
# per minute per leg, which must be doubled to get steps per minute.
FOOT_SPORTS = {"running", "walking", "hiking"}
CADENCE_UNITS = {"cycling": "rpm", "swimming": "strokes/min", "rowing": "strokes/min"}


def cadence_rule(sport: Any) -> tuple[int, str]:
    """(multiplier, unit) for this FIT session sport."""
    key = str(sport or "").lower()
    if key in FOOT_SPORTS:
        return 2, "steps/min"
    return 1, CADENCE_UNITS.get(key, "per min (as recorded)")


def _cadence(value: Any, fractional: Any = 0, factor: int = 2) -> float | None:
    if not isinstance(value, (int, float)):
        return None
    return round(factor * (value + (fractional if isinstance(fractional, (int, float)) else 0)), 1)


def _pace(speed: Any) -> int | None:
    return round(1000 / speed) if isinstance(speed, (int, float)) and speed >= MIN_SPEED_FOR_PACE else None


def _offset(ts: Any, t0: int) -> int | None:
    return int(ts - t0) if isinstance(ts, (int, float)) else None


def _start_time(messages: dict[str, list[dict]]) -> int:
    """Activity start in FIT seconds: the session's start_time, else the first record."""
    for name in ("session_mesgs", "record_mesgs"):
        for m in messages.get(name) or []:
            ts = m.get("start_time", m.get("timestamp"))
            if isinstance(ts, (int, float)):
                return int(ts)
    raise FitError("The FIT file has no session or records.")


def segments(messages: dict[str, list[dict]], t0: int, factor: int = 2) -> list[dict]:
    """Each run/walk/stand segment of a run/walk workout, in order (Garmin 'split' messages)."""
    out = []
    for sp in messages.get("split_mesgs") or []:
        kind = SEGMENT_TYPES.get(str(sp.get("split_type")))
        if not kind:
            continue  # skips the whole-activity 'interval_active' split
        speed = sp.get("avg_speed")
        out.append({
            "type": kind,
            "start_s": _offset(sp.get("start_time"), t0),
            "duration_s": _r(sp.get("total_timer_time", sp.get("total_elapsed_time"))),
            "distance_m": _r(sp.get("total_distance")),
            "avg_hr": sp.get("avg_heart_rate"),
            "max_hr": sp.get("max_heart_rate"),
            "speed_mps": _r(speed, 2),
            "pace_s_per_km": _pace(speed),
            "cadence": _cadence(sp.get("avg_running_cadence", sp.get("avg_cadence")), factor=factor),
            "avg_power_w": sp.get("avg_power"),
        })
    out.sort(key=lambda s: (s["start_s"] is None, s["start_s"]))
    for i, s in enumerate(out, 1):
        s["index"] = i
    return [{k: v for k, v in s.items() if v is not None} for s in out]


def laps(messages: dict[str, list[dict]], t0: int, factor: int = 2) -> list[dict]:
    """Laps as recorded (auto-lap per km, or manual), without their GPS bounds."""
    out = []
    for i, lp in enumerate(messages.get("lap_mesgs") or [], 1):
        speed = lp.get("enhanced_avg_speed", lp.get("avg_speed"))
        row = {
            "index": i,
            "start_s": _offset(lp.get("start_time"), t0),
            "duration_s": _r(lp.get("total_timer_time", lp.get("total_elapsed_time"))),
            "distance_m": _r(lp.get("total_distance")),
            "avg_hr": lp.get("avg_heart_rate"),
            "max_hr": lp.get("max_heart_rate"),
            "speed_mps": _r(speed, 2),
            "pace_s_per_km": _pace(speed),
            "cadence": _cadence(lp.get("avg_running_cadence", lp.get("avg_cadence")),
                                lp.get("avg_fractional_cadence"), factor),
            "avg_power_w": lp.get("avg_power"),
            "ascent_m": lp.get("total_ascent"),
            "descent_m": lp.get("total_descent"),
            "trigger": lp.get("lap_trigger"),
        }
        out.append({k: v for k, v in row.items() if v is not None})
    return out


def _avg(values: list) -> float | None:
    nums = [v for v in values if isinstance(v, (int, float))]
    return sum(nums) / len(nums) if nums else None


def _segment_at(t: int, segs: list[dict]) -> str | None:
    """run / walk / stand at second t, from the segment timeline.

    Records can't tell us this: their activity_type stays "running" for the
    whole workout, walk breaks included (seen in real data).
    """
    for sg in segs:
        start, dur = sg.get("start_s"), sg.get("duration_s")
        if start is not None and dur is not None and start <= t < start + dur:
            return sg["type"]
    return None


def _csv(row: list) -> str:
    return ",".join("" if v is None else str(v) for v in row)


def series(messages: dict[str, list[dict]], t0: int, resolution_s: int,
           from_s: int | None = None, to_s: int | None = None, segs: list[dict] | None = None,
           factor: int = 2) -> list[str]:
    """Per-second records averaged into resolution_s buckets, as CSV strings (see SERIES_COLUMNS).

    from_s and to_s are inclusive: [from_s, to_s].
    """
    buckets: dict[int, list[dict]] = {}
    for rec in messages.get("record_mesgs") or []:
        t = _offset(rec.get("timestamp"), t0)
        if t is None or (from_s is not None and t < from_s) or (to_s is not None and t > to_s):
            continue
        buckets.setdefault(t // resolution_s * resolution_s, []).append(rec)

    rows = []
    for t, recs in sorted(buckets.items()):
        hrs = [r.get("heart_rate") for r in recs if isinstance(r.get("heart_rate"), (int, float))]
        speed = _avg([r.get("enhanced_speed", r.get("speed")) for r in recs])
        cadence = _avg([_cadence(r.get("cadence"), r.get("fractional_cadence"), factor) for r in recs])
        dist = next((r["distance"] for r in reversed(recs) if isinstance(r.get("distance"), (int, float))), None)
        rows.append(_csv([
            t,
            round(_avg(hrs)) if hrs else None,
            max(hrs) if hrs else None,
            _r(cadence),
            _r(speed, 2),
            _pace(speed),
            _r(_avg([r.get("power") for r in recs]), 0),
            _r(dist, 0),
            _r(_avg([r.get("enhanced_altitude", r.get("altitude")) for r in recs])),
            _segment_at(t, segs or []),
        ]))
    return rows


def _overlaps(item: dict, from_s: int | None, to_s: int | None) -> bool:
    start, dur = item.get("start_s"), item.get("duration_s")
    if start is None or dur is None:
        return True
    # Segments and laps cover [start, start + dur), matching _segment_at; the window is inclusive.
    return (to_s is None or start <= to_s) and (from_s is None or start + dur > from_s)


def coarsen(resolution_s: int, lo: int, hi: int, max_points: int) -> int:
    """Smallest resolution >= resolution_s whose buckets over [lo, hi] number at most max_points.

    Buckets are aligned to the activity start (t // res), and the window is
    inclusive, so the count is hi // res - lo // res + 1, not (hi - lo) / res.
    """
    res = max(resolution_s, -(-(max(hi - lo, 0) + 1) // max_points))
    while hi >= lo and hi // res - lo // res + 1 > max_points:
        res += 1
    return res


def summarize(zip_bytes: bytes, resolution_s: int, from_s: int | None, to_s: int | None,
              max_points: int) -> dict:
    """Full pipeline: zip -> FIT -> segments, laps and a series of at most max_points rows."""
    messages = decode(extract_fit(zip_bytes))
    t0 = _start_time(messages)
    records = messages.get("record_mesgs") or []
    span = max((_offset(r.get("timestamp"), t0) or 0 for r in records), default=0)
    effective = coarsen(resolution_s, from_s or 0, span if to_s is None else min(to_s, span), max_points)
    sport = next((m.get("sport") for m in messages.get("session_mesgs") or [] if m.get("sport")), None)
    factor, cadence_unit = cadence_rule(sport)
    segs = segments(messages, t0, factor)
    lap_rows = laps(messages, t0, factor)
    return {
        "sport": str(sport) if sport is not None else None,
        "cadence_unit": cadence_unit,
        "record_count": len(records),
        "duration_s": span,
        "resolution_s": effective,
        "resolution_note": None if effective == resolution_s else
        f"Raised from {resolution_s}s to stay under {max_points} points; narrow from_s/to_s for finer detail.",
        # With a window, only the segments and laps it touches (saves resending all of them).
        "segments": [sg for sg in segs if _overlaps(sg, from_s, to_s)],
        "laps": [lp for lp in lap_rows if _overlaps(lp, from_s, to_s)],
        "series_columns": SERIES_COLUMNS,
        "series": series(messages, t0, effective, from_s, to_s, segs, factor),
    }
