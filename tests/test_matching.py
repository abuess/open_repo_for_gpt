"""Проверки сопоставления ручных отчётов с активностями."""

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from app.training.matching import ActivityIn, ReportIn, candidate_activities


TZ = timezone(timedelta(hours=3))
DAY = date(2026, 12, 15)
AT = datetime(2026, 12, 15, 16, tzinfo=UTC)
GYM = ReportIn("gym", AT.astimezone(TZ), DAY, None)
WALK = ReportIn("walk", AT + timedelta(days=1), DAY, 25)


def activity(name, start=AT, seconds=0, linked=False):
    return ActivityIn(name, name, start, seconds, linked)


@pytest.mark.parametrize("name", [
    "strength", "STRENGTH_TRAINING", "cross_training", "fitness_equipment", "indoor_cardio", "cardio",
])
def test_gym_types(name):
    item = activity(name)
    assert candidate_activities(GYM, [item], TZ) == [item]
    assert candidate_activities(WALK, [item], TZ) == []


@pytest.mark.parametrize("name", ["walking", "trail_walking", "HIKING"])
def test_walk_types(name):
    item = activity(name)
    assert candidate_activities(WALK, [item], TZ) == [item]
    assert candidate_activities(GYM, [item], TZ) == []


def test_local_day_and_walk_without_time_limit():
    midnight = datetime(2026, 12, 14, 21, tzinfo=UTC)
    first = activity("walking", midnight, 60)
    last = activity("hiking", midnight + timedelta(days=1, seconds=-1), 90)
    others = [
        activity("walking", midnight - timedelta(seconds=1)),
        activity("walking", midnight + timedelta(days=1)),
        activity("walking", AT, linked=True), activity("running"),
    ]
    assert candidate_activities(WALK, [first, last, *others], TZ) == [last, first]


def test_gym_inclusive_limits_and_end_sort():
    early = activity("strength", AT - timedelta(hours=4), 3600)
    late = activity("training", AT - timedelta(minutes=30), 3600)
    close = activity("cardio", AT - timedelta(hours=2), 7190)
    excluded = [
        activity("strength", AT - timedelta(hours=4, seconds=1), 14401),
        activity("cardio", AT, 1801), activity("cardio", AT, linked=True),
        activity("training", AT + timedelta(minutes=31), None),
        activity("training", AT, -1), activity("running"),
    ]
    assert candidate_activities(GYM, [early, late, close, *excluded], TZ) == [close, late, early]


def test_gym_must_start_on_local_date():
    report = ReportIn("gym", datetime(2026, 12, 15, 0, 15, tzinfo=TZ), DAY, 30)
    before_midnight = activity("strength", report.reported_at - timedelta(minutes=30), 1800)
    assert candidate_activities(report, [before_midnight], TZ) == []


def test_missing_duration_and_stable_ties():
    first = activity("cardio", AT.replace(tzinfo=None), None)
    second = activity("strength", AT - timedelta(hours=1), 3600)
    assert candidate_activities(GYM, [first, second], TZ) == [first, second]


def test_empty_or_unknown():
    assert candidate_activities(WALK, [], TZ) == []
    assert candidate_activities(ReportIn("other", AT, DAY, None), [activity("walking")], TZ) == []
