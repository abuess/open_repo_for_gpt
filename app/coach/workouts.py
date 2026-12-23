"""Прошлые тренировки словами: из Garmin и из дневника бота.

Все числа, включая «сколько дней назад», считает код: модель только обсуждает готовые строки.
Названия активностей не берём — Garmin подставляет в них место.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.coach import texts as T
from app.domain import clock
from app.storage.models import ExerciseSet, GarminActivity, TrainingSession

TYPES = {
    "strength_training": "силовая", "cycling": "велосипед", "road_biking": "шоссейный велосипед",
    "gravel_cycling": "гравийный велосипед", "mountain_biking": "горный велосипед", "indoor_cycling": "велотренажёр",
    "running": "бег", "treadmill_running": "бег на дорожке", "trail_running": "трейл", "walking": "прогулка",
    "hiking": "поход", "lap_swimming": "плавание", "open_water_swimming": "плавание", "yoga": "йога",
    "indoor_cardio": "кардио", "elliptical": "эллипс", "indoor_rowing": "гребля",
}
CATEGORIES = {
    "BENCH_PRESS": "жим от груди", "FLYE": "сведение рук", "PUSH_UP": "отжимания", "ROW": "тяга к поясу",
    "PULL_UP": "подтягивания и тяга сверху", "DEADLIFT": "становая тяга", "SHOULDER_PRESS": "жим вверх",
    "LATERAL_RAISE": "махи в стороны", "SHRUG": "шраги", "CURL": "сгибание рук", "TRICEPS_EXTENSION": "трицепс",
    "SQUAT": "приседания и жим ногами", "LUNGE": "выпады", "LEG_CURL": "сгибание ног", "HIP_RAISE": "ягодичный мост",
    "CALF_RAISE": "подъём на носки", "HYPEREXTENSION": "гиперэкстензия", "CRUNCH": "скручивания", "SIT_UP": "подъём корпуса",
    "PLANK": "планка", "CORE": "корпус", "HIP_STABILITY": "корпус", "LEG_RAISE": "подъём ног",
}
LAST = 10


def _sets(n: int) -> str:
    return f"{n} {T.plural(n, 'подход', 'подхода', 'подходов')}"


def when(d: date, today: date) -> str:
    n = (today - d).days
    text = clock.human_date(d, today) + (f" {d.year}" if d.year != today.year else "")
    return text if n <= 1 else f"{text} ({n} {T.plural(n, 'день', 'дня', 'дней')} назад)"


def describe_activity(a: Any, today: date) -> str:
    """Одна активность Garmin одной строкой."""
    det = a.details or {}
    kind = TYPES.get(a.activity_type, "другая активность")
    head = [f"{when(a.local_date, today)}, {kind}" if a.local_date else kind]
    if a.duration_s:
        m = round(a.duration_s / 60)
        head.append(f"{m} {T.plural(m, 'минута', 'минуты', 'минут')}")
    if det.get("distance_m"):
        head.append(f"{T.num((Decimal(str(det['distance_m'])) / 1000).quantize(Decimal('0.1')))} км")
    if det.get("avg_hr"):
        head.append(f"средний пульс {det['avg_hr']}" + (f", максимальный {det['max_hr']}" if det.get("max_hr") else ""))
    if a.calories:
        head.append(f"{a.calories} ккал")
    text = ", ".join(head) + "."
    if exs := det.get("exercises") or []:
        parts, unknown = [], 0
        for e in exs:
            name = CATEGORIES.get(e.get("category") or "")
            if name is None:
                unknown += int(e.get("sets") or 0)
                continue
            part = f"{name} — {_sets(int(e.get('sets') or 0))}"
            if e.get("reps"):
                part += f", {e['reps']} {T.plural(e['reps'], 'повтор', 'повтора', 'повторов')}"
            if e.get("max_kg"):
                part += f", до {T.num(e['max_kg'])} кг"
            parts.append(part)
        if parts:
            text += " " + "; ".join(parts)[:1].upper() + "; ".join(parts)[1:] + "."
        if unknown:
            text += f" Ещё {_sets(unknown)} часы не распознали."
        text += f" Всего {_sets(sum(int(e.get('sets') or 0) for e in exs))}."
        if not any(e.get("max_kg") for e in exs):
            text += " Веса в Garmin не записаны."
    return text


async def _own(s: AsyncSession, today: date) -> list[str]:
    """Занятия из дневника бота, где записаны подходы."""
    out = []
    rows = (await s.execute(
        select(TrainingSession).where(TrainingSession.status == "done", TrainingSession.local_date <= today)
        .order_by(desc(TrainingSession.local_date), desc(TrainingSession.id)).limit(3))).scalars().all()
    for sess in rows:
        sets = (await s.execute(select(ExerciseSet).where(
            ExerciseSet.session_id == sess.id, ExerciseSet.deleted.is_(False)).order_by(ExerciseSet.position))).scalars().all()
        done: dict[str, list[str]] = {}
        for x in sets:
            done.setdefault(x.exercise, []).append(
                (f"{T.num(x.weight_kg)}×" if x.weight_kg is not None else "") + str(x.reps or "?"))
        text = "; ".join(f"{name} {', '.join(v)}" for name, v in done.items()) or "подходы не записаны"
        out.append(f"{when(sess.local_date, today)}: {text}.")
    return out


async def history(s: AsyncSession, today: date) -> dict[str, Any]:
    """Последние тренировки для ответа и для модели. Самая свежая силовая попадает в список всегда."""
    base = select(GarminActivity).where(GarminActivity.local_date.is_not(None), GarminActivity.local_date <= today).order_by(
        desc(GarminActivity.local_date), desc(GarminActivity.start_at))
    rows = list((await s.execute(base.limit(LAST))).scalars())
    gym = (await s.execute(base.where(GarminActivity.activity_type == "strength_training").limit(1))).scalars().first()
    if gym is not None and all(r.garmin_id != gym.garmin_id for r in rows):
        rows.append(gym)
    out: dict[str, Any] = {}
    if rows:
        out["garmin_от_новых_к_старым"] = [describe_activity(a, today) for a in rows]
        month = (await s.execute(select(func.count()).select_from(GarminActivity).where(
            GarminActivity.local_date > today - timedelta(days=28), GarminActivity.local_date <= today))).scalar_one()
        out["тренировок_в_garmin_за_28_дней"] = month
        total, first = (await s.execute(select(func.count(), func.min(GarminActivity.local_date)).where(
            GarminActivity.local_date <= today))).one()
        if total > len(rows):
            out["это_не_вся_история"] = (f"Показаны последние {len(rows)} из загруженных {total}, самая ранняя — "
                                         f"{when(first, today)}. В Garmin могут быть и более старые.")
    if own := await _own(s, today):
        out["дневник_бота"] = own
    return out


def answer(h: dict[str, Any]) -> str:
    """Ответ без модели."""
    parts = []
    if own := h.get("дневник_бота"):
        parts.append("По дневнику: " + own[0])
    if acts := h.get("garmin_от_новых_к_старым"):
        parts.append("Последняя запись в Garmin: " + acts[0])
        if not h.get("тренировок_в_garmin_за_28_дней"):
            parts.append("За последние 28 дней новых тренировок в Garmin нет.")
    return "\n\n".join(parts) or "Прошлых тренировок пока не вижу: ни в Garmin, ни в дневнике."
