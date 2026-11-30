"""Tests for Apple Health workout sessions (Health Auto Export JSON) and HR zones.

``now`` is pinned to 2026-11-30 12:00 Europe/Berlin. MAX_HR defaults to 186,
so the zone floors are Z1 93, Z2 111.6, Z3 130.2, Z4 148.8, Z5 167.4 bpm.
"""
import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from .conftest import FIXTURES, _import_server

TZ = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=TZ)


@pytest.fixture
def wk_server(tmp_data_dir: Path, monkeypatch):
    monkeypatch.setenv("LOCAL_TZ", "Europe/Berlin")
    monkeypatch.delenv("MAX_HR", raising=False)
    # The older export (fewer HR samples for the same run) is written first;
    # the newer file must win the dedupe.
    shutil.copy(FIXTURES / "hae_workouts_older.json", tmp_data_dir / "workouts_20261129_090000_000000.json")
    shutil.copy(FIXTURES / "hae_workouts.json", tmp_data_dir / "workouts_20261130_090000_000000.json")
    return _import_server(tmp_data_dir)


def _by_type(result):
    return {w["type"]: w for w in result["workouts"]}


def test_sessions_listed_oldest_first_and_deduplicated(wk_server):
    result = json.loads(wk_server.workouts_json(days=14, now=NOW))
    assert [w["type"] for w in result["workouts"]] == ["Walking", "Traditional Strength Training", "Outdoor Run"]
    assert result["sessions_returned"] == 3
    assert result["max_hr"] == 186
    assert result["zones"]["z2"] == "112-130 bpm (60-70%)"


def test_days_window_is_calendar_days(wk_server):
    assert [w["type"] for w in json.loads(wk_server.workouts_json(days=7, now=NOW))["workouts"]] == [
        "Traditional Strength Training", "Outdoor Run",
    ]
    assert json.loads(wk_server.workouts_json(days=1, now=NOW))["workouts"] == []


def test_run_zone_minutes_v2(wk_server):
    run = _by_type(json.loads(wk_server.workouts_json(days=14, now=NOW)))["Outdoor Run"]
    assert run["date"] == "2026-11-29"
    assert run["start"] == "2026-11-29T08:00+01:00"
    assert run["end"] == "2026-11-29T08:30+01:00"
    assert run["duration_min"] == 30.0
    assert run["active_kcal"] == 350
    assert run["distance_km"] == 5.2
    assert run["avg_hr"] == 128
    assert run["max_hr"] == 160
    assert run["location"] == "Outdoor"
    assert run["source"] == "Apple Watch"
    # The newer file's 30 per-minute samples, not the older file's 5.
    assert run["hr_samples"] == 30
    assert run["hr_minutes"] == 30.0
    # 111 bpm (59.7%) is Z1; 112 (60.2%) and 130 (69.9%) are Z2; 131 (70.4%) is Z3.
    assert run["zones_min"] == {"below_z1": 0.0, "z1": 2.0, "z2": 21.0, "z3": 5.0, "z4": 2.0, "z5": 0.0}
    assert run["zone2_min"] == 21.0
    assert run["zones_pct"]["z2"] == 70


def test_max_hr_env_shifts_zones(wk_server, monkeypatch):
    monkeypatch.setenv("MAX_HR", "200")
    result = json.loads(wk_server.workouts_json(days=14, now=NOW))
    run = _by_type(result)["Outdoor Run"]
    assert result["max_hr"] == 200
    assert result["zones"]["z2"] == "120-139 bpm (60-70%)"
    assert run["zones_min"] == {"below_z1": 0.0, "z1": 3.0, "z2": 21.0, "z3": 6.0, "z4": 0.0, "z5": 0.0}


def test_session_without_hr_samples_uses_summary_and_kj(wk_server):
    s = _by_type(json.loads(wk_server.workouts_json(days=14, now=NOW)))["Traditional Strength Training"]
    assert s["duration_min"] == 65.0
    assert s["active_kcal"] == 250  # 1046 kJ / 4.184
    assert s["avg_hr"] == 110
    assert s["max_hr"] == 150
    assert s["hr_samples"] == 0
    assert s["zone2_min"] is None and s["zones_min"] is None
    assert "zones unavailable" in s["note"]


def test_v1_walk_qty_samples_and_miles(wk_server):
    walk = _by_type(json.loads(wk_server.workouts_json(days=14, now=NOW)))["Walking"]
    assert walk["duration_min"] == 10.0  # derived from start/end (v1 has no duration)
    assert walk["active_kcal"] == 40
    assert walk["distance_km"] == 1.61
    assert walk["avg_hr"] == 100 and walk["max_hr"] == 100
    # Two samples 5 min apart; the last one runs to the workout end.
    assert walk["zones_min"]["z1"] == 10.0


def test_sample_seconds_caps_gaps(wk_server):
    hw = wk_server.hae_workouts
    t0 = datetime(2026, 1, 1, 8, 0, tzinfo=TZ)
    times = [t0, t0 + timedelta(seconds=60), t0 + timedelta(seconds=1000)]
    # 940 s gap capped at 300; last sample runs 30 s to the end.
    assert hw.sample_seconds(times, None, t0 + timedelta(seconds=1030)) == [60, 300, 30]
    assert hw.sample_seconds([t0], None, None) == [60.0]


def test_sample_seconds_clipped_to_workout_start(wk_server):
    hw = wk_server.hae_workouts
    t0 = datetime(2026, 1, 1, 8, 0, tzinfo=TZ)
    # Workout starts at 08:00:51; the 08:00 bucket only counts its last 9 s.
    times = [t0, t0 + timedelta(seconds=60), t0 + timedelta(seconds=120)]
    start, end = t0 + timedelta(seconds=51), t0 + timedelta(seconds=150)
    assert hw.sample_seconds(times, start, end) == [9.0, 60.0, 30.0]


def test_times_keep_the_phone_offset(wk_server, monkeypatch):
    # Server zone differs from the phone's: the session still reads in the
    # offset it was recorded with, and lands on the same calendar date.
    monkeypatch.setenv("LOCAL_TZ", "Pacific/Auckland")
    run = _by_type(json.loads(wk_server.workouts_json(days=3650)))["Outdoor Run"]
    assert run["start"] == "2026-11-29T08:00+01:00"
    assert run["date"] == "2026-11-29"


def test_zone_boundaries(wk_server):
    hw = wk_server.hae_workouts
    assert hw.zone_of(92, 186) == "below_z1"
    assert hw.zone_of(93, 186) == "z1"
    assert hw.zone_of(111.6, 186) == "z2"
    assert hw.zone_of(130.2, 186) == "z3"
    assert hw.zone_of(167.4, 186) == "z5"


def test_list_metrics_mentions_workouts(wk_server):
    out = wk_server.list_metrics()
    assert "Apple Health workout sessions (3 stored" in out
    assert "get_workouts" in out


def test_no_workout_files_returns_empty(tmp_data_dir: Path):
    server = _import_server(tmp_data_dir)
    result = json.loads(server.workouts_json(days=14, now=NOW))
    assert result["workouts"] == [] and result["sessions_returned"] == 0
    assert "workout sessions" not in server.list_metrics()


def test_history_start_and_note_when_window_reaches_past_it(wk_server):
    result = json.loads(wk_server.workouts_json(days=60, now=NOW))
    assert result["history_start"] == "2026-11-20"
    assert "only go back to 2026-11-20" in result["note"]
    assert "note" not in json.loads(wk_server.workouts_json(days=7, now=NOW))


def test_source_name_whitespace_normalised(wk_server):
    hw = wk_server.hae_workouts
    w = {"name": "Run", "start": "2026-11-29 08:00:00 +0100", "end": "2026-11-29 08:10:00 +0100",
         "source": {"name": "Apple\u00a0Watch de X"}}
    assert hw.summarize(w, 186, TZ)["source"] == "Apple Watch de X"
