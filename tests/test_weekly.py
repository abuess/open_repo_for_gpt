"""Проверки недельной сводки и её текста."""

from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.reports.weekly import (
    MIN_COMPARABLE, BodySummary, MetricSummary, TrainingSummary, build_weekly, render_weekly, week_bounds,
)


TODAY = date(2026, 12, 20)


def ago(n):
    return TODAY - timedelta(days=n)


def test_bounds():
    assert TODAY.weekday() == 6
    assert week_bounds(TODAY) == ((ago(7), ago(1)), (ago(14), ago(8)))
    assert week_bounds(date(2027, 1, 4)) == (
        (date(2026, 12, 28), date(2027, 1, 3)),
        (date(2026, 12, 21), date(2026, 12, 27)),
    )


def test_three_nights():
    sleep = {ago(n): D(8) for n in range(8, 15)}
    sleep.update({ago(7): D("6.4"), ago(6): D(7), ago(4): D(7), ago(3): None, TODAY: D(12)})
    report = build_weekly(TODAY, {"sleep_hours": sleep}, [], [], [])
    assert (report.period, report.prev_period) == week_bounds(TODAY)
    assert report.metrics == (
        MetricSummary("sleep_hours", 3, D("6.8"), 7, D("8.0"), None,
                      (ago(5), ago(3), ago(2), ago(1))),
    )
    text = render_weekly(report, {"sleep_hours": "Сон"})
    assert "Сон: 6,8 ч в среднем, покрытие 3/7 (нет данных: 15, 17, 18, 19 дек)" in text
    assert "сравнения нет: мало данных" in text
    assert "Изменение на неделю" not in text


@pytest.mark.parametrize("current,prev,delta", [
    (3, 4, None), (4, 3, None), (4, 4, D("-1.5")), (7, 7, D("-1.5")),
])
def test_comparison_threshold_and_zero(current, prev, delta):
    assert MIN_COMPARABLE == 4
    daily = {ago(i): D(0) for i in range(1, current + 1)}
    daily.update({ago(i): D("1.45") for i in range(8, 8 + prev)})
    daily[ago(15)] = D(100)
    report = build_weekly(TODAY, {"stress": daily}, [], [], [])
    metric, = report.metrics
    assert (metric.coverage, metric.prev_coverage) == (current, prev)
    assert metric.mean == 0 and metric.prev_mean == D("1.5")
    assert metric.mean.as_tuple().exponent == -1
    assert metric.delta == delta
    text = render_weekly(report, {"stress": "Стресс"})
    assert ("мало данных" in text) == (delta is None)
    if delta is not None:
        assert "-1,5" in text
    if current == 7:
        assert "нет данных" not in text


def test_equal_means():
    daily = {ago(n): D("2.7") for n in range(1, 15)}
    report = build_weekly(TODAY, {"mood": daily}, [], [], [])
    assert report.metrics[0].delta == 0
    assert "мало данных" not in render_weekly(report, {})


def test_empty_and_month_boundary():
    report = build_weekly(date(2027, 1, 4), {"steps": {}}, [], [], [])
    metric, = report.metrics
    assert metric.mean is metric.prev_mean is metric.delta is None
    assert metric.coverage == metric.prev_coverage == 0
    assert len(metric.missing_days) == 7
    assert report.body == BodySummary(None, 0, None, 0, None, None, None)
    assert report.training == TrainingSummary(0, 0, 0, 0, 0, 0)
    text = render_weekly(report, {"steps": "Шаги"})
    assert "Нет данных за неделю: Шаги." in text
    assert "не было запланированных" in text
    one = build_weekly(date(2027, 1, 4), {"steps": {date(2027, 1, 2): D(5000)}}, [], [], [])
    assert "Шаги: только 2 янв — 5000. Других данных за неделю нет." in render_weekly(one, {"steps": "Шаги"})
    three = build_weekly(date(2027, 1, 4), {"steps": {date(2027, 1, d): D(5000) for d in (1, 2, 3)}}, [], [], [])
    assert "28, 29, 30, 31 дек" in render_weekly(three, {"steps": "Шаги"})


def test_body_by_day_and_older_waist():
    weights = [
        (ago(7), D(80)), (ago(7), D(84)), (ago(1), D(88)),
        (ago(8), D(89)), (ago(14), D(90)), (ago(15), D(100)), (TODAY, D(100)),
    ]
    waists = [(ago(1), D("92.1")), (TODAY, D(90)), (ago(50), D(94)), (ago(20), D("93.5"))]
    report = build_weekly(TODAY, {}, weights, waists, [])
    assert report.body == BodySummary(D(85), 2, D("89.5"), 2, D("92.1"), ago(1), D("-1.4"))
    text = render_weekly(report, {})
    assert "85,0 кг" in text and "92,1 см" in text and "-1,4 см" in text


def test_single_waist_and_unrounded_daily_weight():
    weights = [(ago(2), D("80.1")), (ago(2), D(80)), (ago(1), D(80))]
    report = build_weekly(TODAY, {}, weights, [(ago(20), D(92))], [])
    assert report.body == BodySummary(D("80.0"), 2, None, 0, D(92), ago(20), None)


def test_only_gym_in_period():
    commitments = [
        (ago(i), "gym", status) for i, status in enumerate(
            ("agreed", "proposed", "done", "partial", "moved", "cancelled", "no_report"), 1
        )
    ]
    commitments.extend([
        (ago(7), "gym", "done"), (TODAY, "gym", "done"),
        (ago(8), "gym", "partial"), (ago(1), "walk", "done"),
    ])
    report = build_weekly(TODAY, {}, [], [], commitments)
    assert report.training == TrainingSummary(8, 2, 1, 1, 1, 1)
    assert "из 8 запланированных выполнено 2, частично 1" in render_weekly(report, {})
