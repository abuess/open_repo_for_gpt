"""Нормализация ответов Garmin на придуманных образцах (tests/fixtures/garmin)."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from app.garmin.normalize import normalize_activities, normalize_daily

FIX = Path(__file__).parent / "fixtures" / "garmin"
TODAY = date(2026, 12, 22)


def load(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def by_key(records):
    return {(r.metric, r.metric_date.isoformat()): r for r in records}


def test_daily_summaries_zero_is_not_missing():
    recs = by_key(normalize_daily(load("daily_summaries.json"), today=TODAY))
    steps0 = recs[("steps", "2026-12-20")]
    assert steps0.value == Decimal(0) and steps0.completeness == "complete" and steps0.unit == "steps"
    assert recs[("resting_hr", "2026-12-20")].value == 52
    assert recs[("stress_avg", "2026-12-20")].value == 31
    assert recs[("body_battery_max", "2026-12-20")].extra == {"most_recent": "20"}
    assert recs[("body_battery_morning", "2026-12-20")].value == 74
    assert recs[("steps", "2026-12-20")].observed_at == datetime(2026, 12, 20, 21, 10, tzinfo=timezone.utc)
    # явный null — пропуск, а не ноль
    stress_null = recs[("stress_avg", "2026-12-21")]
    assert stress_null.value is None and stress_null.completeness == "missing"
    # ключа нет — записи нет
    assert ("sleep_seconds", "2026-12-20") not in recs


def test_today_is_partial_for_day_metrics():
    recs = by_key(normalize_daily(load("daily_summaries.json"), today=TODAY))
    assert recs[("steps", "2026-12-22")].completeness == "partial"
    assert recs[("stress_avg", "2026-12-22")].completeness == "partial"
    assert recs[("resting_hr", "2026-12-22")].completeness == "partial"
    assert recs[("body_battery_max", "2026-12-22")].completeness == "partial"
    # утро сегодня уже прошло
    assert recs[("body_battery_morning", "2026-12-22")].completeness == "complete"
    assert recs[("steps", "2026-12-21")].completeness == "complete"
    # вчерашние данные, пока «сегодня» было 21-е, были бы неполными
    earlier = by_key(normalize_daily(load("daily_summaries.json"), today=date(2026, 12, 21)))
    assert earlier[("steps", "2026-12-21")].completeness == "partial"


def test_sleep_garmin_shape():
    recs = by_key(normalize_daily(load("sleep.json"), today=TODAY))
    d = "2026-12-22"
    assert recs[("sleep_seconds", d)].value == 25200 and recs[("sleep_seconds", d)].unit == "s"
    assert recs[("sleep_seconds", d)].completeness == "complete"  # ночь закончилась
    assert recs[("sleep_score", d)].value == 81  # overall, а не remPercentage
    start = recs[("sleep_start", d)]
    assert start.value is None
    assert start.extra["start_gmt"] == "2026-12-21T20:10:00+00:00"
    assert start.extra["start_local"] == "2026-12-21T23:10:00"
    assert recs[("hrv_last_night", d)].value == Decimal("48.0") and recs[("hrv_last_night", d)].unit == "ms"
    assert recs[("hrv_status", d)].extra == {"status": "BALANCED"} and recs[("hrv_status", d)].value is None
    assert recs[("resting_hr", d)].value == 53
    # интервалы фаз сна не превращаются в метрики
    assert all(r.metric_date.isoformat() == d for r in recs.values())


def test_hrv_history():
    recs = by_key(normalize_daily(load("hrv.json"), today=TODAY))
    assert recs[("hrv_last_night", "2026-12-20")].value == 45
    assert recs[("hrv_last_night", "2026-12-21")].completeness == "missing"
    assert recs[("hrv_status", "2026-12-21")].extra == {"status": "NONE"}
    assert recs[("hrv_last_night", "2026-12-22")].completeness == "complete"


def test_flat_snake_case_and_explicit_partial():
    recs = by_key(normalize_daily(load("flat_snake.json"), today=TODAY))
    for m in ("sleep_seconds", "steps", "stress_avg"):
        r = recs[(m, "2026-12-21")]
        assert r.value == 0 and r.completeness == "complete"
    assert recs[("resting_hr", "2026-12-21")].value == 50
    assert recs[("steps", "2026-12-20")].completeness == "partial"  # status: partial


def test_metric_series_form():
    recs = by_key(normalize_daily(load("metric_series.json"), today=TODAY))
    assert recs[("steps", "2026-12-21")].value == 9000
    assert recs[("steps", "2026-12-22")].completeness == "partial"


@pytest.mark.parametrize("flag", [{"isPartial": True}, {"incomplete": True}, {"status": "partial"}, {"complete": False}])
def test_partial_flags(flag):
    payload = {"calendarDate": "2026-12-10", "totalSteps": 5000, **flag}
    (rec,) = normalize_daily(payload, today=TODAY)
    assert rec.completeness == "partial"


def test_partial_flag_inherited_from_parent():
    payload = {"isPartial": True, "days": [{"calendarDate": "2026-12-10", "totalSteps": 1}]}
    (rec,) = normalize_daily(payload, today=TODAY)
    assert rec.completeness == "partial"


def test_garbage_is_tolerated():
    assert normalize_daily(None, today=TODAY) == []
    assert normalize_daily("text", today=TODAY) == []
    assert normalize_daily({"totalSteps": 100}, today=TODAY) == []  # без даты не угадываем
    assert normalize_daily({"date": "2026-12-01", "steps": "много"}, today=TODAY) == []


def test_activities_without_gps_and_device():
    acts = {a.garmin_id: a for a in normalize_activities(load("activities.json"))}
    a = acts["1234567890"]
    assert a.activity_type == "strength_training" and a.name == "Силовая"
    assert a.start_at == datetime(2026, 12, 21, 16, 5, tzinfo=timezone.utc)
    assert a.local_date == date(2026, 12, 21)
    assert a.duration_s == 3540 and a.calories == 310 and a.steps == 1200
    fields = set(asdict(a))
    assert fields == {"garmin_id", "activity_type", "name", "start_at", "local_date", "duration_s", "calories", "steps", "details"}
    assert "55.7" not in repr(a) and "3333333333" not in repr(a)
    # локальная дата по startTimeLocal, а не по UTC
    assert acts["1234567891"].local_date == date(2026, 12, 22)


def test_activities_not_counted_as_daily_steps():
    payload = {"calendarDate": "2026-12-21", "activities": load("activities.json")["activities"]}
    assert normalize_daily(payload, today=TODAY) == []


def test_activity_detail_shape():
    detail = {
        "activityId": 42,
        "activityName": "Бег",
        "activityTypeDTO": {"typeKey": "running"},
        "summaryDTO": {"startTimeGMT": "2026-12-20T05:00:00.0", "duration": 1200.0, "calories": 200.0},
    }
    (a,) = normalize_activities({"activity": detail})
    assert a.activity_type == "running" and a.duration_s == 1200 and a.calories == 200
    assert a.local_date == date(2026, 12, 20)


def _real_shape(name):
    import json
    from pathlib import Path
    return json.loads((Path(__file__).parent / "fixtures" / "garmin" / "geekist_real_shape.json").read_text(encoding="utf-8"))[name]


def test_geekist_daily_summary_nested_values():
    from datetime import date
    from decimal import Decimal
    from app.garmin.normalize import normalize_daily
    recs = {r.metric: r for r in normalize_daily(_real_shape("daily_summaries"), today=date(2026, 12, 23))}
    assert recs["steps"].value == Decimal(6543)
    assert recs["resting_hr"].value == Decimal(55)
    assert recs["stress_avg"].value == Decimal(31)
    assert recs["body_battery_max"].value == Decimal(72)
    assert all(r.metric_date == date(2026, 12, 22) for r in recs.values())


def test_geekist_stress_and_steps_history():
    from datetime import date
    from decimal import Decimal
    from app.garmin.normalize import normalize_daily
    stress = {r.metric: r for r in normalize_daily(_real_shape("stress_history"), today=date(2026, 12, 23))}
    assert stress["stress_avg"].value == Decimal(28)
    steps = {r.metric: r for r in normalize_daily(_real_shape("steps_history"), today=date(2026, 12, 23))}
    assert steps["steps"].value == Decimal(9100)


def test_geekist_empty_sleep_does_not_invent_values():
    from datetime import date
    from app.garmin.normalize import normalize_daily
    recs = normalize_daily(_real_shape("sleep_history_empty"), today=date(2026, 12, 23))
    assert all(r.value is None for r in recs if r.metric.startswith("sleep"))


def test_activity_details_keep_sets_but_not_place():
    (a,) = normalize_activities({"data": [{
        "activityId": 7, "activityName": "Город Силовая", "activityType": {"typeKey": "strength_training"},
        "startTimeLocal": "2026-09-15 20:21:55", "startTimeGMT": "2026-09-15 17:21:55", "duration": 3537.4,
        "distance": 0, "averageHR": 114, "maxHR": 146, "startLatitude": 55.7, "deviceId": 3333333333,
        "summarizedExerciseSets": [
            {"category": "BENCH_PRESS", "reps": 56, "sets": 7, "maxWeight": 60000},
            {"category": "UNKNOWN", "reps": 97, "sets": 11, "maxWeight": 0}, "мусор"],
    }]})
    assert a.details == {"avg_hr": 114, "max_hr": 146, "exercises": [
        {"category": "BENCH_PRESS", "sets": 7, "reps": 56, "max_kg": 60.0},
        {"category": "UNKNOWN", "sets": 11, "reps": 97, "max_kg": None}]}
