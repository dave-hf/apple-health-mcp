"""Apple Health workout sessions exported by Health Auto Export (JSON).

The ingest service stores each Workouts export as ``DATA_DIR/workouts_*.json``
holding ``{"data": {"workouts": [...]}}`` exactly as Health Auto Export sent
it (minus GPS routes). Overlapping exports are deduplicated by workout id,
with the most recently written file winning.

Both HAE export versions are accepted:

- v2 (recommended): ``heartRateData`` entries carry per-minute ``Min`` /
  ``Avg`` / ``Max``; summary ``heartRate.{min,avg,max}``; ``duration`` in
  seconds; ``activeEnergyBurned`` in kcal.
- v1 (legacy): ``heartRateData`` entries carry a single ``qty``; no
  ``duration``; ``activeEnergy`` instead of ``activeEnergyBurned``.

Heart-rate zones are percentages of ``MAX_HR`` (env, default 186):
Z1 50-60 %, Z2 60-70 %, Z3 70-80 %, Z4 80-90 %, Z5 >= 90 %; lower bound
inclusive. Each HR sample is weighted by the time until the next sample
(capped at 5 min so a gap in the data does not count as zone time); the last
sample runs to the workout end, capped at the typical sample spacing. Sample
intervals are clipped to the workout's start and end, because per-minute
buckets begin on the minute while workouts rarely do.

Session times keep the UTC offset the phone recorded them with, so dates and
clock times are the user's local time wherever the workout happened; only
the ``days`` window uses ``LOCAL_TZ``.
"""
from __future__ import annotations

import json
import math
import os
import pathlib
from datetime import UTC, datetime, tzinfo
from statistics import median

DEFAULT_MAX_HR = 186
MAX_SAMPLE_GAP_S = 300
ZONES = (
    ("z1", 0.50, 0.60),
    ("z2", 0.60, 0.70),
    ("z3", 0.70, 0.80),
    ("z4", 0.80, 0.90),
    ("z5", 0.90, None),
)
ZONE_KEYS = ("below_z1",) + tuple(z[0] for z in ZONES)


def max_hr() -> int:
    raw = os.getenv("MAX_HR")
    try:
        value = int(float(raw)) if raw else DEFAULT_MAX_HR
    except ValueError:
        value = DEFAULT_MAX_HR
    return value if 100 <= value <= 250 else DEFAULT_MAX_HR


def zone_bpm_ranges(hr_max: int) -> dict[str, str]:
    """Human-readable integer bpm range per zone, e.g. ``"112-130 bpm (60-70%)"``."""
    out = {}
    for key, lo, hi in ZONES:
        lo_bpm = math.ceil(hr_max * lo)
        if hi is None:
            out[key] = f">= {lo_bpm} bpm (>= {lo * 100:.0f}%)"
        else:
            out[key] = f"{lo_bpm}-{math.ceil(hr_max * hi) - 1} bpm ({lo * 100:.0f}-{hi * 100:.0f}%)"
    return out


def parse_time(value, tz: tzinfo) -> datetime | None:
    """Parse HAE's ``yyyy-MM-dd HH:mm:ss Z`` (or ISO 8601) to an aware datetime."""
    if not value or not isinstance(value, str):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(value.strip(), fmt)
            break
        except ValueError:
            continue
    else:
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)


# --- Loading -----------------------------------------------------------------


def _dir_signature(data_dir: pathlib.Path) -> tuple:
    return (str(data_dir),) + tuple(
        (f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in sorted(data_dir.glob("workouts_*.json"))
    )


_cache: tuple[tuple, list[dict]] | None = None


def load_raw(data_dir: pathlib.Path) -> list[dict]:
    """All stored workouts, deduplicated by id (later files win)."""
    global _cache
    sig = _dir_signature(data_dir)
    if _cache is not None and _cache[0] == sig:
        return _cache[1]
    by_key: dict[str, dict] = {}
    for name, _mtime, _size in sig[1:]:
        try:
            doc = json.loads((data_dir / name).read_text(encoding="utf-8"))
            items = (doc.get("data") or doc).get("workouts") or []
        except (ValueError, AttributeError) as exc:
            print(f"[hae_workouts] skipping {name}: {exc}", flush=True)
            continue
        for w in items:
            if not isinstance(w, dict):
                continue
            key = w.get("id") or f"{w.get('name')}|{w.get('start')}"
            by_key[key] = w
    workouts = list(by_key.values())
    _cache = (sig, workouts)
    return workouts


def latest_offset(data_dir: pathlib.Path) -> tzinfo | None:
    """UTC offset the phone used for its most recent workout, or None.

    Health Auto Export writes every workout time with the phone's current
    offset (e.g. ``-0500``), so the newest session tells us the timezone the
    user is in now — it follows them when they travel.
    """
    latest = None
    for w in load_raw(data_dir):
        start = parse_time(w.get("start"), UTC)
        if start is not None and (latest is None or start > latest):
            latest = start
    return latest.tzinfo if latest is not None else None


# --- Per-session math --------------------------------------------------------


def _qty(value):
    if isinstance(value, dict):
        value = value.get("qty")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _units(value) -> str:
    return (value.get("units") or "").lower() if isinstance(value, dict) else ""


def energy_kcal(value) -> float | None:
    q = _qty(value)
    if q is None:
        return None
    return q / 4.184 if _units(value) == "kj" else q


_KM_PER = {"km": 1.0, "m": 0.001, "mi": 1.609344, "yd": 0.0009144, "ft": 0.0003048}


def distance_km(value) -> float | None:
    q = _qty(value)
    if q is None:
        return None
    factor = _KM_PER.get(_units(value) or "km")
    return q * factor if factor else None


def hr_samples(w: dict, tz: tzinfo) -> list[tuple[datetime, float, float]]:
    """``(time, avg_bpm, max_bpm)`` per heart-rate sample, time-ordered."""
    out = []
    for e in w.get("heartRateData") or []:
        if not isinstance(e, dict):
            continue
        t = parse_time(e.get("date"), tz)
        avg = e.get("Avg", e.get("qty"))
        if t is None or avg is None:
            continue
        avg = float(avg)
        out.append((t, avg, float(e.get("Max", avg))))
    out.sort(key=lambda s: s[0])
    return out


def sample_seconds(times: list[datetime], start: datetime | None, end: datetime | None) -> list[float]:
    """Seconds each sample represents within the workout (see module docstring)."""
    if not times:
        return []
    gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:], strict=False)]
    typical = median(gaps) if gaps else 60.0
    typical = min(max(typical, 1.0), MAX_SAMPLE_GAP_S)
    out = [min(max(g, 0.0), MAX_SAMPLE_GAP_S) for g in gaps]
    last = typical
    if end is not None:
        last = min(max((end - times[-1]).total_seconds(), 0.0), typical)
    out.append(last)
    if start is not None:
        # Trim the part of each sample's interval that lies before the start
        # (the first per-minute bucket usually opens before the workout does).
        out = [max(0.0, d - max(0.0, (start - t).total_seconds())) for t, d in zip(times, out, strict=True)]
    return out


def zone_of(bpm: float, hr_max: int) -> str:
    pct = bpm / hr_max
    key = "below_z1"
    for name, lo, _hi in ZONES:
        if pct >= lo:
            key = name
    return key


def zone_minutes(samples, seconds: list[float], hr_max: int) -> dict[str, float]:
    totals = dict.fromkeys(ZONE_KEYS, 0.0)
    for (_t, avg, _mx), s in zip(samples, seconds, strict=True):
        totals[zone_of(avg, hr_max)] += s
    return {k: round(v / 60, 1) for k, v in totals.items()}


def _r(value, nd=1):
    return None if value is None else round(value, nd)


def summarize(w: dict, hr_max: int, tz: tzinfo) -> dict:
    start = parse_time(w.get("start"), tz)
    end = parse_time(w.get("end"), tz)
    duration_s = _qty(w.get("duration"))
    if duration_s is None and start and end:
        duration_s = (end - start).total_seconds()

    samples = hr_samples(w, tz)
    seconds = sample_seconds([s[0] for s in samples], start, end)

    hr = w.get("heartRate") if isinstance(w.get("heartRate"), dict) else {}
    avg_hr = _qty(hr.get("avg")) or _qty(w.get("avgHeartRate"))
    max_hr_val = _qty(hr.get("max")) or _qty(w.get("maxHeartRate"))
    if avg_hr is None and samples and sum(seconds) > 0:
        avg_hr = sum(s[1] * d for s, d in zip(samples, seconds, strict=True)) / sum(seconds)
    if max_hr_val is None and samples:
        max_hr_val = max(s[2] for s in samples)

    rec = {
        "date": start.date().isoformat() if start else None,
        "type": w.get("name"),
        "location": w.get("location"),
        "start": start.isoformat(timespec="minutes") if start else None,
        "end": end.isoformat(timespec="minutes") if end else None,
        "duration_min": _r(duration_s / 60 if duration_s is not None else None),
        "active_kcal": _r(energy_kcal(w.get("activeEnergyBurned") or w.get("activeEnergy")), 0),
        "distance_km": _r(distance_km(w.get("distance")), 2),
        "avg_hr": _r(avg_hr, 0),
        "max_hr": _r(max_hr_val, 0),
        "hr_samples": len(samples),
    }
    if samples:
        zones = zone_minutes(samples, seconds, hr_max)
        covered = round(sum(seconds) / 60, 1)
        rec["hr_minutes"] = covered
        rec["zone2_min"] = zones["z2"]
        rec["zones_min"] = zones
        rec["zones_pct"] = {k: (round(v / covered * 100) if covered else 0) for k, v in zones.items()}
    else:
        rec["hr_minutes"] = 0
        rec["zone2_min"] = None
        rec["zones_min"] = None
        rec["zones_pct"] = None
        rec["note"] = "No per-minute heart-rate samples in this export; zones unavailable."
    source = w.get("source")
    if isinstance(source, dict) and source.get("name"):
        rec["source"] = " ".join(source["name"].split())  # normalises non-breaking spaces
    return {k: v for k, v in rec.items() if v is not None or k in ("zone2_min", "zones_min", "zones_pct")}
