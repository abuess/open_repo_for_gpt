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


@dataclass
class Decision:
    mode: str
    reasons: list[str] = field(default_factory=list)
    tentative: bool = False  # ждём уточнения (например, вечернего самочувствия)
    minutes: int | None = None
    intensity: str = "normal"  # для зала: normal | light | short


def fatigue_level(d: DayInputs) -> str:
    """high | moderate | normal | unknown. Выраженная усталость важнее хорошей мотивации."""
    p = d.physical
    if p is None and d.sleep_hours is None:
        return "unknown"
    if p is not None and p <= 3:
        return "high"
    if d.sleep_hours is not None and d.sleep_hours < Decimal("5"):
        return "high"
    if p is not None and p <= 4 and (d.work_stress or 0) >= 8:
        return "high"
    if p is not None and p <= 5:
        return "moderate"
    if d.sleep_hours is not None and d.sleep_hours < Decimal("6"):
        return "moderate"
    if d.body_battery_morning is not None and d.body_battery_morning < 25:
        return "moderate"
    if (d.work_stress or 0) >= 9 or (d.mental is not None and d.mental <= 3):
        return "moderate"
    return "normal"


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
    if d.body_battery_morning is not None and d.body_battery_morning < 25:
        reasons.append(f"Body Battery утром {int(d.body_battery_morning)}")

    if not d.training_day:
        if level == "high" and d.physical is not None and d.physical <= 2:
            return Decision("rest", reasons + ["день без зала"])
        return Decision("walk", reasons + ["день без зала"], minutes=20 if level == "normal" else 15)

    if level == "unknown":
        return Decision("gym_light", ["нет сегодняшней оценки"], tentative=True,
                        minutes=d.minutes_available, intensity="light")
    if level == "high":
        if d.physical is not None and d.physical <= 2:
            return Decision("rest", reasons, tentative=True)
        return Decision("walk", reasons, tentative=True, minutes=15)

    minutes = d.minutes_available or 60
    if level == "moderate" and not d.pain and d.physical is not None and d.physical >= 6:
        # Тело готово, но давит стресс или сон: короткая сессия с запасом повторов.
        return Decision("gym_short", reasons, minutes=min(minutes, 45), intensity="short")
    if level == "moderate" or d.pain:
        if d.pain:
            reasons.append("есть дискомфорт — только движения без боли")
        # Сил 4/10 и меньше: лёгкий зал только предварительно — решаем ближе к вечеру
        low = d.physical is not None and d.physical <= 4
        return Decision("gym_light", reasons, minutes=min(minutes, 45), intensity="light", tentative=low)
    if minutes < 45:
        return Decision("gym_short", reasons + [f"есть {minutes} минут"], minutes=minutes, intensity="short")
    return Decision("gym", reasons, minutes=minutes, intensity="normal")


def fmt_hours(h: Decimal) -> str:
    whole = int(h)
    minutes = int(round((h - whole) * 60))
    if minutes == 0:
        return f"{whole} ч"
    return f"{whole} ч {minutes} мин"
