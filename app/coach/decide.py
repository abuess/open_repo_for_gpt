"""Выбор нагрузки по правилам. Модель здесь не участвует: она только формулирует ответ.

Никакого «балла готовности» не выводим — только режим и причины, понятные человеку.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

MODES = ("stop", "rest", "walk", "gym_light", "gym_short", "gym")


@dataclass(frozen=True)
class DayInputs:
    training_day: bool
    physical: int | None = None
    mental: int | None = None
    mood: int | None = None
    motivation: int | None = None
    work_stress: int | None = None
    sleep_hours: Decimal | None = None
    minutes_available: int | None = None
    pain: bool = False
    severe_symptom: bool = False
    skip_requested: bool = False
    gym_done: bool = False
    # Garmin как дополнительный сигнал, только если данные свежие
    body_battery_morning: Decimal | None = None
    hrv_status: str | None = None
    trained_yesterday: bool | None = None


@dataclass
class Decision:
    mode: str
    reasons: list[str] = field(default_factory=list)
    tentative: bool = False  # ждём уточнения (например, вечернего самочувствия)
    minutes: int | None = None
    intensity: str = "normal"  # для зала: normal | light | short


def fatigue_level(d: DayInputs) -> str:
    """high | moderate | normal | unknown. Высокий стресс сам по себе тренировку не отменяет:
    решает физическое состояние, а стресс только упоминается в причинах."""
    p, sleep, bb = d.physical, d.sleep_hours, d.body_battery_morning
    if p is None and sleep is None:
        return "unknown"
    if (p is not None and p <= 2) or (sleep is not None and sleep < 4):
        return "high"
    if p is not None and p >= 6:
        return "normal"  # человек говорит, что силы есть, — верим ему, а не часам
    if (p is not None and p <= 4) or (sleep is not None and sleep < 5) or (bb is not None and bb < 15):
        return "moderate"
    return "normal"


OFF_DAY = "день без зала"
BONUS = "сил много, вчерашней тренировки не видно"


def decide(d: DayInputs) -> Decision:
    if d.severe_symptom:
        return Decision("stop", ["сообщение о резком ухудшении самочувствия"])
    if d.gym_done:
        return Decision("rest", ["тренировка уже сделана"])
    if d.skip_requested:
        return Decision("walk", ["зал отменён"], minutes=15)

    level = fatigue_level(d)
    reasons: list[str] = []
    if d.physical is not None:
        reasons.append(f"физическая энергия {d.physical}/10")
    if d.work_stress is not None and d.work_stress >= 7:
        reasons.append(f"рабочий стресс {d.work_stress}/10")
    if d.sleep_hours is not None and d.sleep_hours < 6:
        reasons.append(f"сон {fmt_hours(d.sleep_hours)}")
    if d.body_battery_morning is not None and d.body_battery_morning < 15:
        reasons.append(f"Body Battery утром {int(d.body_battery_morning)}")

    if not d.training_day:
        fit = level == "normal" and d.physical is not None and d.physical >= 7
        if d.physical is not None and d.physical <= 2:
            return Decision("rest", reasons + [OFF_DAY])
        if not (fit and d.trained_yesterday is False and not d.pain):
            return Decision("walk", reasons + [OFF_DAY], minutes=20)
        reasons.append(BONUS)

    minutes = d.minutes_available or 60
    if level == "unknown":
        reasons = ["нет сегодняшней оценки"]
    if level == "high":
        if d.physical is not None and d.physical <= 2:
            return Decision("rest", reasons, tentative=True)
        return Decision("walk", reasons, tentative=True, minutes=15)
    if level == "moderate" or d.pain:
        if d.pain:
            reasons.append("есть дискомфорт — только движения без боли")
        return Decision("gym_light", reasons, minutes=min(minutes, 45), intensity="light")
    if minutes < 45:
        return Decision("gym_short", reasons + [f"есть {minutes} минут"], minutes=minutes, intensity="short")
    return Decision("gym", reasons, minutes=minutes, intensity="normal")


def fmt_hours(h: Decimal) -> str:
    whole = int(h)
    minutes = int(round((h - whole) * 60))
    if minutes == 0:
        return f"{whole} ч"
    return f"{whole} ч {minutes} мин"
