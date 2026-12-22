"""Проверки учёта блюд и дневных итогов."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.nutrition.calc import (
    DayTotal, EntryIn, Macros, SnapshotIn, day_total, describe_remaining, latest_snapshot, remaining,
)


AT = datetime(2026, 12, 12, 15, tzinfo=UTC)
BEFORE = AT - timedelta(minutes=1)
AFTER = AT + timedelta(minutes=1)
SNAP = SnapshotIn(1, AT, Macros(D(1450), D(95)))
TARGET = Macros(D(2600), D(170), D(80), D(280))
DISH = Macros(D(200), D("12.5"), D(0))


def test_empty():
    assert latest_snapshot([]) is None
    assert day_total(None, []) == DayTotal(Macros(), "none", (), False, None)
    assert remaining(TARGET, Macros()) == Macros()
    assert describe_remaining(TARGET, Macros()) == ""


def test_replacement_snapshot():
    final = SnapshotIn(2, AFTER, Macros(D(1900), D(130)))
    latest = latest_snapshot([final, SNAP, SnapshotIn(3, BEFORE, DISH)])
    assert latest == final
    total = day_total(latest, [])
    assert total == DayTotal(final.macros, "snapshot", (), False, None)
    assert remaining(TARGET, total.eaten) == Macros(D(700), D(40))


def test_snapshot_tie():
    later_id = SnapshotIn(5, AT, DISH)
    assert latest_snapshot([later_id, SNAP]) == later_id


@pytest.mark.parametrize("included", [True, False, None])
def test_entries_without_snapshot(included):
    entries = [
        EntryIn(1, AT, DISH, included),
        EntryIn(2, AFTER, Macros(D("50.2"), None, None, D("8.5")), None),
    ]
    assert day_total(None, entries) == DayTotal(
        Macros(D("250.2"), D("12.5"), D(0), D("8.5")), "entries", (), False, None,
    )


@pytest.mark.parametrize("when,flag,added,questions", [
    (BEFORE, None, False, ()), (AT, None, False, ()), (AFTER, None, True, (11,)),
    (BEFORE, False, True, ()), (AT, False, True, ()), (AFTER, False, True, ()),
    (BEFORE, True, False, ()), (AFTER, True, False, ()),
])
def test_snapshot_inclusion(when, flag, added, questions):
    expected = Macros(D(1650), D("107.5"), D(0)) if added else SNAP.macros
    assert day_total(SNAP, [EntryIn(11, when, DISH, flag)]) == DayTotal(
        expected, "mixed" if added else "snapshot", questions, False, None,
    )


def test_estimated_range_and_unresolved():
    entries = [
        EntryIn(2, AT, DISH, True, "estimate", D(10), D(900)),
        EntryIn(4, AFTER, DISH, None, "estimate", D(120), D(240)),
        EntryIn(5, BEFORE, Macros(D(50)), False),
        EntryIn(7, AFTER, Macros(D(10)), None, "estimate", D(0)),
    ]
    assert day_total(SNAP, entries) == DayTotal(
        Macros(D(1710), D("107.5"), D(0)), "mixed", (4, 7), True, (D(1620), D(1750)),
    )
    assert day_total(SNAP, entries[:1]) == DayTotal(SNAP.macros, "snapshot", (), False, None)


def test_estimate_without_limits():
    assert day_total(None, [EntryIn(1, AT, DISH, None, "estimate")]).kcal_range == (D(200), D(200))
    result = day_total(None, [EntryIn(1, AT, Macros(protein_g=D(10)), None, "estimate")])
    assert result.estimated and result.kcal_range is None


def test_missing_fields_and_negative():
    total = day_total(SNAP, [EntryIn(7, AFTER, Macros(fat_g=D(90)), False)])
    assert total.eaten == Macros(D(1450), D(95), D(90))
    assert remaining(TARGET, total.eaten) == Macros(D(1150), D(75), D(-10))
    assert remaining(Macros(), DISH) == Macros()
    assert remaining(TARGET, Macros(D(2720), D(170), D(80), D(200))) == Macros(
        D(-120), D(0), D(0), D(80),
    )


@pytest.mark.parametrize("eaten,description", [
    (SNAP.macros, "Осталось 1150 ккал и 75 г белка."),
    (Macros(D("2300.0"), D(170)), "Белок добран, ккал осталось 300."),
    (Macros(D(2720)), "Перебор по ккал на 120."),
    (Macros(protein_g=D("160.50")), "Осталось 9,5 г белка."),
    (Macros(fat_g=D(90), carbs_g=D("278.5")), "Перебор по жирам на 10 г. Осталось 1,5 г углеводов."),
])
def test_description(eaten, description):
    assert describe_remaining(TARGET, eaten) == description
