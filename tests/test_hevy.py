"""Tests for the read-only Hevy tools.

The Hevy API is replaced by an ``httpx.MockTransport`` serving fixture JSON,
so these tests exercise pagination, template lookup and the volume / e1RM
math without network access. ``now`` is pinned to Friday 2026-11-27 20:00
Europe/Berlin (ISO week 2026-W48).
"""
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from .conftest import FIXTURES, _import_server

TZ = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 11, 27, 20, 0, tzinfo=TZ)
API_KEY = "test-hevy-key-do-not-leak"

WORKOUT_PAGES = json.loads((FIXTURES / "hevy_workouts.json").read_text())
TEMPLATES = json.loads((FIXTURES / "hevy_templates.json").read_text())


class FakeHevy:
    """Serves fixture pages and records every request made."""

    def __init__(self, unit: str = "kg"):
        self.requests: list[httpx.Request] = []
        self.unit = unit

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("api-key") != API_KEY:
            return httpx.Response(401)
        path = request.url.path
        if path == "/v1/workouts":
            assert int(request.url.params["pageSize"]) <= 10
            page = WORKOUT_PAGES.get(request.url.params["page"])
            return httpx.Response(200, json=page or {"page": 99, "page_count": 3, "workouts": []})
        if path == "/v1/user/info":
            return httpx.Response(200, json={"data": {"id": "u1", "weight_unit": self.unit}})
        if path == "/v1/exercise_templates":
            return httpx.Response(200, json=TEMPLATES["list"])
        if path.startswith("/v1/exercise_templates/"):
            tpl = TEMPLATES["single"].get(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=tpl) if tpl else httpx.Response(404)
        return httpx.Response(404)

    def workout_pages(self) -> list[int]:
        return [int(r.url.params["page"]) for r in self.requests if r.url.path == "/v1/workouts"]


@pytest.fixture
def hevy_server(tmp_data_dir: Path, monkeypatch):
    monkeypatch.setenv("HEVY_API_KEY", API_KEY)
    monkeypatch.setenv("LOCAL_TZ", "Europe/Berlin")
    server = _import_server(tmp_data_dir)
    server.hevy.reset_caches()
    fake = FakeHevy()
    server._hevy_client = server.hevy.HevyClient(API_KEY, transport=httpx.MockTransport(fake))
    yield server, fake
    server.hevy.reset_caches()


def test_workouts_today_and_week_with_full_set_detail(hevy_server):
    server, fake = hevy_server
    result = json.loads(server.hevy_workouts_json(days=7, now=NOW))

    # Cutoff is local midnight 2026-11-21: w1 and w2 qualify, w3 (11-20) does not.
    assert [w["title"] for w in result["workouts"]] == ["Legs", "Push A"]
    assert result["workouts_returned"] == 2
    assert result["timezone"] == "Europe/Berlin"
    # Page 2 holds only older workouts, so paging stops there (page 3 never fetched).
    assert fake.workout_pages() == [1, 2]
    assert all(r.method == "GET" for r in fake.requests)

    push = result["workouts"][1]
    assert push["date"] == "2026-11-27"
    assert push["start"] == "2026-11-27T18:00+01:00"
    assert push["end"] == "2026-11-27T19:05+01:00"
    assert push["duration_min"] == 65.0
    assert push["description"] == "Felt strong"
    # Working sets: bench 3 + OHP 2 + pushdown 3 + plank 1; warm-up and treadmill excluded.
    assert push["working_sets"] == 9
    assert push["cardio_min"] == 10.0
    assert push["exercises"][4]["primary_muscle_group"] == "cardio"
    assert push["exercises"][4]["sets"] == [{"set_type": "normal", "duration_s": 600, "distance_m": 1500}]
    # 80x8 + 80x8 + 80x6 + 50x5x2 + 30x12 + 20x10 + 35x15
    assert push["tonnage_kg"] == 3345.0

    bench = push["exercises"][0]
    assert bench["name"] == "Bench Press (Barbell)"
    assert bench["primary_muscle_group"] == "chest"
    assert bench["notes"] == "Paused reps"
    assert bench["sets"][0] == {"set_type": "warmup", "weight_kg": 40, "reps": 10}
    assert bench["sets"][2] == {"set_type": "normal", "weight_kg": 80, "reps": 8, "rpe": 8.5}
    assert bench["sets"][3]["set_type"] == "failure"
    assert push["exercises"][2]["sets"][1]["set_type"] == "dropset"
    assert push["exercises"][2]["superset_id"] == 0
    # Duration-only set keeps just what was logged.
    assert push["exercises"][3]["sets"] == [{"set_type": "normal", "duration_s": 60}]

    # A custom exercise missing from the template list is looked up individually.
    legs = result["workouts"][0]
    assert legs["exercises"][1]["primary_muscle_group"] == "hamstrings"
    assert legs["exercises"][1]["sets"] == [{"set_type": "normal", "weight_kg": 0, "reps": 6}]


def test_days_1_means_today_only(hevy_server):
    server, _ = hevy_server
    result = json.loads(server.hevy_workouts_json(days=1, now=NOW))
    assert [w["date"] for w in result["workouts"]] == ["2026-11-27"]


def test_weekly_volume_per_muscle_and_week_over_week(hevy_server):
    server, fake = hevy_server
    result = json.loads(server.hevy_volume_json(weeks=4, now=NOW))
    weeks = result["weeks"]

    assert [w["week"] for w in weeks] == ["2026-W45", "2026-W46", "2026-W47", "2026-W48"]
    assert [w["partial"] for w in weeks] == [False, False, False, True]

    w45, w46, w47, w48 = weeks
    assert w45["working_sets_total"] == 0 and w45["workouts"] == 0

    assert w48["working_sets_by_muscle"] == {
        "quadriceps": 3, "chest": 3, "triceps": 3, "shoulders": 2, "abdominals": 1, "hamstrings": 1,
    }
    assert w48["working_sets_total"] == 13  # the 10-min treadmill is not a working set
    assert w48["cardio_min"] == 10.0
    assert w47["cardio_min"] == 0.0
    assert w48["tonnage_kg"] == 4845.0
    assert w48["workouts"] == 2
    assert w48["change_vs_prev_week"] == {"abdominals": 1, "hamstrings": 1, "quadriceps": 3, "triceps": 3}

    assert w47["working_sets_by_muscle"] == {"chest": 3, "shoulders": 2}
    assert w47["tonnage_kg"] == 2257.5
    assert w47["change_vs_prev_week"] == {"chest": 2, "quadriceps": -1, "shoulders": 2}

    assert w46["working_sets_by_muscle"] == {"chest": 1, "quadriceps": 1}
    assert w46["tonnage_kg"] == 1075.0

    # The template list is fetched once and reused from cache on the next call.
    server.hevy_volume_json(weeks=4, now=NOW)
    list_calls = [r for r in fake.requests if r.url.path == "/v1/exercise_templates"]
    assert len(list_calls) == 1


def test_prs_epley_with_previous_period(hevy_server):
    server, _ = hevy_server
    result = json.loads(server.hevy_prs_json(weeks=2, now=NOW))
    prs = {p["exercise"]: p for p in result["prs"]}

    # Heaviest e1RM first; plank (no load) and nordic (0 kg) are skipped.
    assert list(prs) == [
        "Squat (Barbell)", "Bench Press (Barbell)", "Overhead Press (Barbell)", "Triceps Pushdown",
    ]
    assert "best_e1rm_lb" not in prs["Squat (Barbell)"]

    bench = prs["Bench Press (Barbell)"]
    # 80 x (1 + 8/30) = 101.33 beats 77.5x8 (98.2) and the 80x6 failure set (96.0).
    assert bench["best_e1rm_kg"] == 101.3
    assert bench["date"] == "2026-11-27"
    assert bench["set"] == {"weight_kg": 80, "reps": 8, "rpe": 8}
    # Previous 2 weeks: 75x8 = 95.0.
    assert bench["prev_best_e1rm_kg"] == 95.0
    assert bench["change_kg"] == 6.3
    assert bench["change_pct"] == 6.7

    squat = prs["Squat (Barbell)"]
    assert squat["best_e1rm_kg"] == 116.7
    assert squat["prev_best_e1rm_kg"] == 110.8
    assert squat["change_pct"] == 5.3

    assert prs["Overhead Press (Barbell)"]["prev_best_e1rm_kg"] is None
    assert prs["Overhead Press (Barbell)"]["change_kg"] is None
    # The 35x15 set is beyond the 12-rep Epley cap; 30x12 = 42.0 wins.
    assert prs["Triceps Pushdown"]["best_e1rm_kg"] == 42.0


def test_epley_single_is_face_value(hevy_server):
    server, _ = hevy_server
    assert server.hevy.epley(100, 1) == 100
    assert round(server.hevy.epley(100, 10), 2) == 133.33


def test_not_configured_returns_error(tmp_data_dir: Path, monkeypatch):
    monkeypatch.delenv("HEVY_API_KEY", raising=False)
    server = _import_server(tmp_data_dir)
    for fn in (server.hevy_workouts_json, server.hevy_volume_json, server.hevy_prs_json):
        assert "HEVY_API_KEY unset" in json.loads(fn())["error"]
    assert "Hevy" not in server.list_metrics()


def test_bad_key_error_never_contains_key(hevy_server):
    server, _ = hevy_server
    fake = FakeHevy()
    server._hevy_client = server.hevy.HevyClient("wrong-key", transport=httpx.MockTransport(fake))
    out = server.hevy_workouts_json(days=7, now=NOW)
    assert "rejected the API key" in json.loads(out)["error"]
    assert "wrong-key" not in out and API_KEY not in out


def test_client_has_no_write_methods(hevy_server):
    server, _ = hevy_server
    public = {n for n in dir(server.hevy.HevyClient) if not n.startswith("_")}
    assert public == {"workouts_since", "exercise_templates", "exercise_template", "weight_unit"}


def test_list_metrics_mentions_hevy_when_configured(hevy_server):
    server, _ = hevy_server
    out = server.list_metrics()
    assert out.startswith("No health data available yet.")
    assert "get_hevy_workouts" in out


def _auto_tz_server(tmp_data_dir: Path, monkeypatch, workouts: list[dict]):
    monkeypatch.setenv("HEVY_API_KEY", API_KEY)
    monkeypatch.delenv("LOCAL_TZ", raising=False)
    (tmp_data_dir / "workouts_20261201_000000_000000.json").write_text(json.dumps({"data": {"workouts": workouts}}))
    server = _import_server(tmp_data_dir)
    server.hevy.reset_caches()
    server._hevy_client = server.hevy.HevyClient(API_KEY, transport=httpx.MockTransport(FakeHevy()))
    return server


def test_timezone_follows_latest_phone_workout(tmp_data_dir: Path, monkeypatch):
    # Older session recorded at home (+01:00), newest while travelling (-05:00).
    server = _auto_tz_server(tmp_data_dir, monkeypatch, [
        {"id": "a", "name": "Walk", "start": "2026-11-20 09:00:00 +0100", "end": "2026-11-20 09:30:00 +0100"},
        {"id": "b", "name": "Run", "start": "2026-11-26 07:00:00 -0500", "end": "2026-11-26 07:30:00 -0500"},
    ])
    result = json.loads(server.hevy_workouts_json(days=7, now=NOW))
    assert result["timezone"] == "UTC-05:00"
    push = result["workouts"][1]
    # 17:00Z shown as 12:00 local, still on the 27th.
    assert push["start"] == "2026-11-27T12:00-05:00"
    assert push["date"] == "2026-11-27"


def test_explicit_local_tz_beats_phone_offset(tmp_data_dir: Path, monkeypatch):
    server = _auto_tz_server(tmp_data_dir, monkeypatch, [
        {"id": "b", "name": "Run", "start": "2026-11-26 07:00:00 -0500", "end": "2026-11-26 07:30:00 -0500"},
    ])
    monkeypatch.setenv("LOCAL_TZ", "Europe/Berlin")
    assert json.loads(server.hevy_workouts_json(days=7, now=NOW))["timezone"] == "Europe/Berlin"


def test_kg_user_gets_no_lb_fields_but_gets_equipment(hevy_server):
    server, _ = hevy_server
    result = json.loads(server.hevy_workouts_json(days=7, now=NOW))
    assert result["weight_unit"] == "kg"
    push = result["workouts"][1]
    assert "tonnage_lb" not in push
    assert all("weight_lb" not in s for e in push["exercises"] for s in e["sets"])
    assert push["exercises"][0]["equipment"] == "barbell"
    assert push["exercises"][4]["equipment"] == "machine"


def test_lbs_user_gets_pounds_alongside_kg(hevy_server):
    server, _ = hevy_server
    fake = FakeHevy(unit="lbs")
    server._hevy_client = server.hevy.HevyClient(API_KEY, transport=httpx.MockTransport(fake))
    result = json.loads(server.hevy_workouts_json(days=7, now=NOW))
    assert result["weight_unit"] == "lbs"
    push = result["workouts"][1]
    # 80 kg = 176.37 lb -> nearest 0.5 lb; kg stays exactly as Hevy stored it.
    assert push["exercises"][0]["sets"][1] == {"set_type": "normal", "weight_lb": 176.5, "weight_kg": 80, "reps": 8, "rpe": 8}
    assert push["tonnage_lb"] == 7374  # 3345 kg
    vol = json.loads(server.hevy_volume_json(weeks=1, now=NOW))["weeks"][0]
    assert vol["tonnage_lb"] == round(4845 * 2.20462)
    prs = {p["exercise"]: p for p in json.loads(server.hevy_prs_json(weeks=2, now=NOW))["prs"]}
    assert prs["Bench Press (Barbell)"]["best_e1rm_lb"] == 223.5
    assert prs["Bench Press (Barbell)"]["set"]["weight_lb"] == 176.5
    # The unit is looked up once and cached.
    assert sum(r.url.path == "/v1/user/info" for r in fake.requests) == 1
