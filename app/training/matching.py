"""Поиск активностей Garmin для ручного отчёта."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo


@dataclass(frozen=True)
class ActivityIn:
    """Активность с признаком существующей связи."""

    garmin_id: str
    activity_type: str
    start_at: datetime
    duration_s: int | None
    linked: bool


@dataclass(frozen=True)
class ReportIn:
    """Сообщение о тренировке или прогулке."""

    kind: str
    reported_at: datetime
    local_date: date
    duration_min: int | None


_TYPES = {
    "gym": ("strength", "training", "fitness_equipment", "indoor_cardio", "cardio"),
    "walk": ("walking", "hiking"),
}


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def candidate_activities(report: ReportIn, activities: list[ActivityIn], tz: tzinfo) -> list[ActivityIn]:
    """Отбирает активности по дате и типу, ближайший конец идёт первым."""
    types = _TYPES.get(report.kind)
    if not types:
        return []
    reported = _utc(report.reported_at)
    matches = []
    for activity in activities:
        if activity.linked or not activity.activity_type:
            continue
        name = activity.activity_type.lower()
        if not any(t in name for t in types):
            continue
        start = _utc(activity.start_at)
        if start.astimezone(tz).date() != report.local_date:
            continue
        # Если длительность неизвестна, ориентируемся на время старта.
        duration = activity.duration_s or 0
        if duration < 0:
            continue
        start_diff = start - reported
        try:
            end_diff = start_diff + timedelta(seconds=duration)
        except OverflowError:
            continue
        if report.kind == "gym" and (
            start_diff < -timedelta(hours=4) or end_diff > timedelta(minutes=30)
        ):
            continue
        matches.append((abs(end_diff), activity))
    return [activity for _, activity in sorted(matches, key=lambda match: match[0])]
