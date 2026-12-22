"""Сбор фактов из БД. Здесь же правила свежести: вчерашняя оценка не подставляется в сегодня,
устаревшая метрика Garmin не называется текущей."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.storage.models import (
    Checkin,
    Commitment,
    DailyPlan,
    FoodEntry,
    FoodSnapshot,
    GarminSync,
    Measurement,
    MetricSample,
    TrainingSession,
)

SCORE_FIELDS = ("physical", "mental", "mood", "motivation", "work_stress")


@dataclass
class CurrentCheckin:
    """Действующие значения на дату: утренние оценки + поздние уточнения поверх."""

    scores: dict[str, int] = field(default_factory=dict)
    sleep_hours: Decimal | None = None
    morning_id: int | None = None
    has_update: bool = False

    @property
    def complete(self) -> bool:
        return all(k in self.scores for k in SCORE_FIELDS)

    def missing(self) -> list[str]:
        return [k for k in SCORE_FIELDS if k not in self.scores]


async def current_checkin(s: AsyncSession, d: date) -> CurrentCheckin:
    rows = (
        await s.execute(
            select(Checkin)
            .where(Checkin.local_date == d, Checkin.superseded.is_(False))
            .order_by(Checkin.created_at, Checkin.id)
        )
    ).scalars().all()
    cur = CurrentCheckin()
    for r in rows:
        if r.kind == "morning" and cur.morning_id is None:
            cur.morning_id = r.id
        if r.kind == "update":
            cur.has_update = True
        for k in SCORE_FIELDS:
            v = getattr(r, k)
            if v is not None:
                cur.scores[k] = v
        if r.sleep_hours is not None:
            cur.sleep_hours = r.sleep_hours
    return cur


async def morning_checkin_row(s: AsyncSession, d: date) -> Checkin | None:
    return (
        await s.execute(
            select(Checkin)
            .where(Checkin.local_date == d, Checkin.kind == "morning", Checkin.superseded.is_(False))
            .order_by(desc(Checkin.id))
            .limit(1)
        )
    ).scalar_one_or_none()


@dataclass
class MetricFact:
    metric: str
    value: Decimal | None
    metric_date: date
    completeness: str
    extra: dict[str, Any]


async def latest_metric(s: AsyncSession, metric: str, on_or_before: date) -> MetricFact | None:
    row = (
        await s.execute(
            select(MetricSample)
            .where(MetricSample.metric == metric, MetricSample.metric_date <= on_or_before)
            .order_by(desc(MetricSample.metric_date), desc(MetricSample.received_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    return MetricFact(row.metric, row.value, row.metric_date, row.completeness, dict(row.extra or {}))


async def metric_on(s: AsyncSession, metric: str, d: date) -> MetricFact | None:
    row = (
        await s.execute(
            select(MetricSample)
            .where(MetricSample.metric == metric, MetricSample.metric_date == d)
            .order_by(desc(MetricSample.received_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    return MetricFact(row.metric, row.value, row.metric_date, row.completeness, dict(row.extra or {}))


async def daily_series(s: AsyncSession, metric: str, start: date, end: date) -> dict[date, Decimal | None]:
    rows = (
        await s.execute(
            select(MetricSample).where(
                MetricSample.metric == metric,
                MetricSample.metric_date >= start,
                MetricSample.metric_date <= end,
            )
        )
    ).scalars().all()
    out: dict[date, Decimal | None] = {}
    for r in rows:
        if r.completeness in ("complete", "partial") and r.value is not None:
            out[r.metric_date] = r.value
    return out


@dataclass
class GarminFreshness:
    connected: bool
    last_complete_date: date | None
    last_success_at: datetime | None
    sleep_today: MetricFact | None
    has_today_sleep: bool


async def garmin_freshness(s: AsyncSession, today: date, enabled: bool) -> GarminFreshness:
    rows = (await s.execute(select(GarminSync))).scalars().all()
    last_complete = max((r.last_complete_date for r in rows if r.last_complete_date), default=None)
    last_success = max((r.last_success_at for r in rows if r.last_success_at), default=None)
    sleep = await metric_on(s, "sleep_seconds", today)
    has_sleep = bool(sleep and sleep.value is not None and sleep.completeness in ("complete", "partial"))
    return GarminFreshness(enabled, last_complete, last_success, sleep, has_sleep)


async def current_plan(s: AsyncSession, d: date) -> DailyPlan | None:
    return (
        await s.execute(
            select(DailyPlan)
            .where(DailyPlan.local_date == d, DailyPlan.is_current.is_(True))
            .order_by(desc(DailyPlan.version))
            .limit(1)
        )
    ).scalar_one_or_none()


async def open_commitments(s: AsyncSession, d: date) -> list[Commitment]:
    return list(
        (
            await s.execute(
                select(Commitment)
                .where(Commitment.due_date == d, Commitment.status.in_(("proposed", "agreed")))
                .order_by(Commitment.id)
            )
        ).scalars()
    )


async def last_agreed_commitment(s: AsyncSession, d: date) -> Commitment | None:
    """Последняя принятая версия договорённости на дату (её и сверяем на следующий день)."""
    rows = (
        await s.execute(
            select(Commitment)
            .where(Commitment.due_date == d, Commitment.moved_to_id.is_(None))
            .order_by(desc(Commitment.updated_at), desc(Commitment.id))
        )
    ).scalars().all()
    for status in ("agreed", "proposed", "no_report"):
        for c in rows:
            if c.status == status:
                return c
    return None


async def active_session(s: AsyncSession, d: date) -> TrainingSession | None:
    return (
        await s.execute(
            select(TrainingSession)
            .where(TrainingSession.local_date == d, TrainingSession.status.in_(("planned", "active")))
            .order_by(desc(TrainingSession.id))
            .limit(1)
        )
    ).scalar_one_or_none()


async def last_working_weight(s: AsyncSession, exercise: str) -> Decimal | None:
    from app.storage.models import ExerciseSet

    row = (
        await s.execute(
            select(ExerciseSet)
            .join(TrainingSession, TrainingSession.id == ExerciseSet.session_id)
            .where(
                ExerciseSet.exercise == exercise,
                ExerciseSet.deleted.is_(False),
                ExerciseSet.weight_kg.is_not(None),
                TrainingSession.status == "done",
            )
            .order_by(desc(ExerciseSet.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    return row.weight_kg if row else None


async def food_today(s: AsyncSession, d: date) -> tuple[list[FoodSnapshot], list[FoodEntry]]:
    snaps = list(
        (
            await s.execute(
                select(FoodSnapshot).where(FoodSnapshot.local_date == d, FoodSnapshot.superseded.is_(False))
            )
        ).scalars()
    )
    entries = list(
        (
            await s.execute(
                select(FoodEntry).where(FoodEntry.local_date == d, FoodEntry.deleted.is_(False))
            )
        ).scalars()
    )
    return snaps, entries


async def measurements(s: AsyncSession, kind: str, start: date, end: date) -> list[Measurement]:
    return list(
        (
            await s.execute(
                select(Measurement)
                .where(
                    and_(
                        Measurement.kind == kind,
                        Measurement.deleted.is_(False),
                        Measurement.local_date >= start,
                        Measurement.local_date <= end,
                    )
                )
                .order_by(Measurement.local_date, Measurement.id)
            )
        ).scalars()
    )


async def recent_sleep_hours(s: AsyncSession, today: date, nights: int = 3) -> list[tuple[date, Decimal]]:
    """Сон последних ночей: Garmin, иначе ручной ввод из опроса."""
    start = today - timedelta(days=nights - 1)
    garmin = await daily_series(s, "sleep_seconds", start, today)
    out: dict[date, Decimal] = {d: (v / 3600).quantize(Decimal("0.1")) for d, v in garmin.items() if v}
    rows = (
        await s.execute(
            select(Checkin).where(
                Checkin.local_date >= start,
                Checkin.local_date <= today,
                Checkin.sleep_hours.is_not(None),
                Checkin.superseded.is_(False),
            )
        )
    ).scalars().all()
    for r in rows:
        out.setdefault(r.local_date, r.sleep_hours)
    return sorted(out.items())
