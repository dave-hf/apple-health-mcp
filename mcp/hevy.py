"""Read-only Hevy (strength-training log) integration.

Only ``GET`` requests are ever issued: the client exposes no method that
creates, updates or deletes anything in the user's Hevy account. The API key
is read from ``HEVY_API_KEY`` and is sent solely in the ``api-key`` request
header; it is never logged, echoed in errors, or returned by a tool.

The module is split into a thin HTTP client (``HevyClient``) and pure
functions (``summarize_workout``, ``weekly_volume``, ``estimate_prs``) that
take already-fetched JSON, so the math is testable with fixture files.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

import httpx

BASE_URL = "https://api.hevyapp.com"

# httpx logs every request URL at INFO. URLs never carry the key (it is a
# header), but there is no reason to fill the service log with them either.
logging.getLogger("httpx").setLevel(logging.WARNING)
_WORKOUTS_PAGE_SIZE = 10  # API maximum
_TEMPLATES_PAGE_SIZE = 100  # API maximum
_MAX_WORKOUT_PAGES = 60  # 600 workouts; a hard stop against runaway paging
_TEMPLATE_TTL_S = 24 * 3600
_WORKOUT_TTL_S = 120

# Epley is reasonable up to roughly 10-12 reps; higher-rep sets wildly
# overestimate a 1RM, so they are left out of the PR estimate.
E1RM_MAX_REPS = 12

WARMUP = "warmup"
# Hevy tags treadmill, bike, rowing etc. with the "cardio" muscle group. They
# are not strength sets, so they are left out of working-set counts and
# reported as minutes instead.
CARDIO = "cardio"


class HevyError(Exception):
    """A failed Hevy call. The message never contains the API key."""


def local_tz() -> tzinfo:
    """Timezone used to bucket workouts into calendar days and ISO weeks.

    ``LOCAL_TZ`` (an IANA name such as ``Europe/Berlin``) wins; otherwise the
    server's own local zone is used. ``server.local_tz`` puts the phone's
    current offset in between.
    """
    name = os.getenv("LOCAL_TZ")
    if name:
        return ZoneInfo(name)
    return datetime.now().astimezone().tzinfo


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# --- HTTP client -------------------------------------------------------------


class HevyClient:
    def __init__(self, api_key: str, transport: httpx.BaseTransport | None = None, timeout: float = 20.0):
        self._http = httpx.Client(
            base_url=BASE_URL,
            headers={"api-key": api_key, "accept": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    def _get(self, path: str, params: dict | None = None) -> dict | None:
        try:
            resp = self._http.get(path, params=params)
        except httpx.HTTPError as exc:
            raise HevyError(f"Hevy API request to {path} failed: {type(exc).__name__}") from None
        if resp.status_code == 404:
            return None
        if resp.status_code in (401, 403):
            raise HevyError("Hevy API rejected the API key (check HEVY_API_KEY and Hevy Pro status)")
        if resp.status_code == 429:
            raise HevyError("Hevy API rate limit hit; try again in a minute")
        if resp.status_code >= 400:
            raise HevyError(f"Hevy API returned HTTP {resp.status_code} for {path}")
        return resp.json()

    def workouts_since(self, cutoff: datetime) -> list[dict]:
        """All workouts that started at or after ``cutoff`` (aware datetime).

        Hevy lists workouts newest first, so paging stops at the first page
        whose every workout is older than the cutoff.
        """
        out: list[dict] = []
        page = 1
        while page <= _MAX_WORKOUT_PAGES:
            body = self._get("/v1/workouts", {"page": page, "pageSize": _WORKOUTS_PAGE_SIZE})
            batch = (body or {}).get("workouts") or []
            if not batch:
                break
            fresh = [w for w in batch if (parse_ts(w.get("start_time")) or cutoff) >= cutoff]
            out.extend(fresh)
            if not fresh or page >= int((body or {}).get("page_count") or page):
                break
            page += 1
        return out

    def exercise_templates(self) -> dict[str, dict]:
        """Every exercise template (built-in and custom), keyed by id."""
        templates: dict[str, dict] = {}
        page = 1
        while True:
            body = self._get("/v1/exercise_templates", {"page": page, "pageSize": _TEMPLATES_PAGE_SIZE})
            batch = (body or {}).get("exercise_templates") or []
            for t in batch:
                templates[t["id"]] = t
            if not batch or page >= int((body or {}).get("page_count") or page):
                break
            page += 1
        return templates

    def exercise_template(self, template_id: str) -> dict | None:
        return self._get(f"/v1/exercise_templates/{template_id}")

    def weight_unit(self) -> str:
        """The user's preferred weight unit in Hevy: ``"kg"`` or ``"lbs"``."""
        body = self._get("/v1/user/info") or {}
        return (body.get("data") or {}).get("weight_unit") or "kg"


# --- Caches ------------------------------------------------------------------
#
# Templates change rarely (only when the user creates a custom exercise), so
# they are cached for a day and topped up one-by-one for unknown ids. Workout
# lists are cached for two minutes so a coach asking three questions in a row
# does not page through the API three times.

_lock = threading.Lock()
_templates: tuple[float, dict[str, dict]] | None = None
_workouts: tuple[float, datetime, list[dict]] | None = None
_unit: tuple[float, str] | None = None


def reset_caches() -> None:
    global _templates, _workouts, _unit
    with _lock:
        _templates = None
        _workouts = None
        _unit = None


def uses_lbs(client: HevyClient) -> bool:
    """Whether the user logs in pounds (cached for a day; kg on any failure)."""
    global _unit
    with _lock:
        now = time.monotonic()
        if _unit is None or now - _unit[0] > _TEMPLATE_TTL_S:
            try:
                unit = client.weight_unit()
            except HevyError:
                unit = "kg"
            _unit = (now, unit)
        return _unit[1] == "lbs"


def get_templates(client: HevyClient, needed_ids: set[str]) -> dict[str, dict]:
    global _templates
    with _lock:
        now = time.monotonic()
        if _templates is None or now - _templates[0] > _TEMPLATE_TTL_S:
            _templates = (now, client.exercise_templates())
        cache = _templates[1]
        for tid in needed_ids - cache.keys():
            t = client.exercise_template(tid)
            if t:
                cache[tid] = t
        return cache


def get_workouts(client: HevyClient, cutoff: datetime) -> list[dict]:
    global _workouts
    with _lock:
        now = time.monotonic()
        if _workouts is not None and now - _workouts[0] <= _WORKOUT_TTL_S and _workouts[1] <= cutoff:
            return [w for w in _workouts[2] if (parse_ts(w.get("start_time")) or cutoff) >= cutoff]
        fetched = client.workouts_since(cutoff)
        _workouts = (now, cutoff, fetched)
        return fetched


# --- Pure transforms ---------------------------------------------------------


def _num(value):
    if value is None:
        return None
    f = float(value)
    return int(f) if f.is_integer() else round(f, 2)


LB_PER_KG = 2.20462


def to_lb(kg) -> float | int | None:
    """kg -> lb rounded to the nearest 0.5 lb (Hevy stores kg converted from lb)."""
    if kg is None:
        return None
    return _num(round(float(kg) * LB_PER_KG * 2) / 2)


def _is_working(s: dict) -> bool:
    return (s.get("type") or "normal") != WARMUP


def _set_record(s: dict, lbs: bool = False) -> dict:
    rec = {"set_type": s.get("type") or "normal"}
    if lbs and s.get("weight_kg") is not None:
        rec["weight_lb"] = to_lb(s["weight_kg"])
    for out_key, in_key in (
        ("weight_kg", "weight_kg"),
        ("reps", "reps"),
        ("rpe", "rpe"),
        ("duration_s", "duration_seconds"),
        ("distance_m", "distance_meters"),
    ):
        value = _num(s.get(in_key))
        if value is not None:
            rec[out_key] = value
    return rec


def _muscle(templates: dict[str, dict], exercise: dict) -> str:
    t = templates.get(exercise.get("exercise_template_id") or "")
    return (t or {}).get("primary_muscle_group") or "unknown"


def _tonnage(sets) -> float:
    return sum(float(s.get("weight_kg") or 0) * float(s.get("reps") or 0) for s in sets)


def _cardio_seconds(sets) -> float:
    return sum(float(s.get("duration_seconds") or 0) for s in sets)


def summarize_workout(w: dict, templates: dict[str, dict], tz: tzinfo, lbs: bool = False) -> dict:
    start = parse_ts(w.get("start_time"))
    end = parse_ts(w.get("end_time"))
    exercises = []
    working_sets = 0
    tonnage = 0.0
    cardio_s = 0.0
    for ex in sorted(w.get("exercises") or [], key=lambda e: e.get("index", 0)):
        sets = sorted(ex.get("sets") or [], key=lambda s: s.get("index", 0))
        muscle = _muscle(templates, ex)
        if muscle == CARDIO:
            cardio_s += _cardio_seconds(sets)
        else:
            working = [s for s in sets if _is_working(s)]
            working_sets += len(working)
            tonnage += _tonnage(working)
        rec = {
            "name": ex.get("title"),
            "primary_muscle_group": muscle,
            "equipment": (templates.get(ex.get("exercise_template_id") or "") or {}).get("equipment"),
            "sets": [_set_record(s, lbs) for s in sets],
        }
        if rec["equipment"] is None:
            del rec["equipment"]
        if ex.get("superset_id") is not None:
            rec["superset_id"] = ex["superset_id"]
        if ex.get("notes"):
            rec["notes"] = ex["notes"]
        exercises.append(rec)
    out = {
        "date": start.astimezone(tz).date().isoformat() if start else None,
        "title": w.get("title"),
        "start": start.astimezone(tz).isoformat(timespec="minutes") if start else None,
        "end": end.astimezone(tz).isoformat(timespec="minutes") if end else None,
        "duration_min": round((end - start).total_seconds() / 60, 1) if start and end else None,
        "working_sets": working_sets,
        "tonnage_kg": round(tonnage, 1),
        "cardio_min": round(cardio_s / 60, 1),
        "exercises": exercises,
    }
    if lbs:
        out["tonnage_lb"] = round(tonnage * LB_PER_KG)
    if w.get("description"):
        out["description"] = w["description"]
    return out


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def iso_week_label(d: date) -> str:
    year, week, _ = d.isocalendar()
    return f"{year}-W{week:02d}"


def weekly_volume(
    workouts: list[dict], templates: dict[str, dict], tz: tzinfo, weeks: int, today: date, lbs: bool = False
) -> list[dict]:
    """Working sets per primary muscle group and tonnage per ISO week.

    Returns one record per week (oldest first) for the ``weeks`` most recent
    ISO weeks including the current, possibly partial, one. Warm-up sets and
    cardio exercises are excluded from set counts and tonnage; cardio is
    reported as ``cardio_min``. Each week after the first
    carries ``change_vs_prev_week``: the difference in working sets per
    muscle group against the week before.
    """
    current = week_start(today)
    starts = [current - timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
    buckets = {s: {"sets": defaultdict(int), "tonnage": 0.0, "workouts": 0, "cardio_s": 0.0} for s in starts}
    for w in workouts:
        start = parse_ts(w.get("start_time"))
        if start is None:
            continue
        b = buckets.get(week_start(start.astimezone(tz).date()))
        if b is None:
            continue
        b["workouts"] += 1
        for ex in w.get("exercises") or []:
            muscle = _muscle(templates, ex)
            if muscle == CARDIO:
                b["cardio_s"] += _cardio_seconds(ex.get("sets") or [])
                continue
            working = [s for s in ex.get("sets") or [] if _is_working(s)]
            if working:
                b["sets"][muscle] += len(working)
            b["tonnage"] += _tonnage(working)

    records = []
    prev = None
    for s in starts:
        b = buckets[s]
        sets = dict(sorted(b["sets"].items(), key=lambda kv: (-kv[1], kv[0])))
        rec = {
            "week": iso_week_label(s),
            "week_start": s.isoformat(),
            "partial": s == current,
            "workouts": b["workouts"],
            "working_sets_total": sum(sets.values()),
            "working_sets_by_muscle": sets,
            "tonnage_kg": round(b["tonnage"], 1),
            "cardio_min": round(b["cardio_s"] / 60, 1),
        }
        if lbs:
            rec["tonnage_lb"] = round(b["tonnage"] * LB_PER_KG)
        if prev is not None:
            muscles = sorted(set(sets) | set(prev))
            rec["change_vs_prev_week"] = {
                m: sets.get(m, 0) - prev.get(m, 0) for m in muscles if sets.get(m, 0) != prev.get(m, 0)
            }
        records.append(rec)
        prev = sets
    return records


def epley(weight_kg: float, reps: float) -> float:
    """Estimated one-rep max. A single is taken at face value."""
    if reps <= 1:
        return weight_kg
    return weight_kg * (1 + reps / 30)


def _best_by_exercise(workouts: list[dict], tz: tzinfo, lbs: bool = False) -> dict[str, dict]:
    best: dict[str, dict] = {}
    for w in workouts:
        start = parse_ts(w.get("start_time"))
        for ex in w.get("exercises") or []:
            key = ex.get("exercise_template_id") or ex.get("title")
            for s in ex.get("sets") or []:
                weight, reps = s.get("weight_kg"), s.get("reps")
                if not _is_working(s) or not weight or not reps or weight <= 0:
                    continue
                if reps < 1 or reps > E1RM_MAX_REPS:
                    continue
                e1rm = epley(float(weight), float(reps))
                if key not in best or e1rm > best[key]["e1rm"]:
                    best[key] = {
                        "e1rm": e1rm,
                        "title": ex.get("title"),
                        "date": start.astimezone(tz).date().isoformat() if start else None,
                        "set": {
                            k: v for k, v in _set_record(s, lbs).items() if k in ("weight_kg", "weight_lb", "reps", "rpe")
                        },
                    }
    return best


def estimate_prs(
    workouts: list[dict], templates: dict[str, dict], tz: tzinfo, weeks: int, now: datetime, lbs: bool = False
) -> list[dict]:
    """Best Epley e1RM per exercise in the last ``weeks`` weeks vs the period before.

    ``workouts`` must cover both periods (2 x ``weeks``). Only working sets
    with a positive weight and 1-12 reps count. Exercises not trained in the
    current period are omitted. Sorted by ``best_e1rm_kg``, heaviest first.
    """
    split = now - timedelta(weeks=weeks)
    current, previous = [], []
    for w in workouts:
        start = parse_ts(w.get("start_time"))
        if start is None:
            continue
        (current if start >= split else previous).append(w)
    cur_best = _best_by_exercise(current, tz, lbs)
    prev_best = _best_by_exercise(previous, tz)

    records = []
    for key, b in cur_best.items():
        t = templates.get(key) or {}
        rec = {
            "exercise": t.get("title") or b["title"],
            "primary_muscle_group": t.get("primary_muscle_group") or "unknown",
            "best_e1rm_kg": round(b["e1rm"], 1),
            **({"best_e1rm_lb": to_lb(b["e1rm"])} if lbs else {}),
            "date": b["date"],
            "set": b["set"],
            "prev_best_e1rm_kg": None,
            "change_kg": None,
            "change_pct": None,
        }
        p = prev_best.get(key)
        if p:
            rec["prev_best_e1rm_kg"] = round(p["e1rm"], 1)
            rec["change_kg"] = round(b["e1rm"] - p["e1rm"], 1)
            rec["change_pct"] = round((b["e1rm"] - p["e1rm"]) / p["e1rm"] * 100, 1)
        records.append(rec)
    records.sort(key=lambda r: (-r["best_e1rm_kg"], r["exercise"] or ""))
    return records
