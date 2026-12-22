"""Время и календарь бота. Все «сегодня/вчера» считаются по поясу владельца."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Moscow")

QUIET_START = time(23, 30)
QUIET_END = time(9, 0)


def set_timezone(name: str) -> None:
    global TZ
    TZ = ZoneInfo(name)


def now() -> datetime:
    return datetime.now(timezone.utc).astimezone(TZ)


def to_local(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ)


def local_date(dt: datetime | None = None) -> date:
    return to_local(dt or now()).date()


def yesterday(dt: datetime | None = None) -> date:
    return local_date(dt) - timedelta(days=1)


def is_quiet(dt: datetime | None = None, start: time = QUIET_START, end: time = QUIET_END) -> bool:
    """Тихие часы касаются только исходящих инициатив бота."""
    t = to_local(dt or now()).time()
    if start <= end:
        return start <= t < end
    return t >= start or t < end


def at(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=TZ)


def parse_hhmm(s: str) -> time:
    h, m = s.strip().split(":")
    return time(int(h), int(m))


WEEKDAYS_RU = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
MONTHS_GEN = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]


def human_date(d: date, today: date | None = None) -> str:
    today = today or local_date()
    delta = (today - d).days
    if delta == 0:
        return "сегодня"
    if delta == 1:
        return "вчера"
    return f"{d.day} {MONTHS_GEN[d.month - 1]}"
