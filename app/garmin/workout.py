"""План силовой тренировки → спецификация `garmin_preview_workout` (Geekist).

Формат сверен со схемой сервиса (tests/fixtures/garmin/write_tools.json), названия — с каталогом
`garmin_search_exercises`. Если точного упражнения в каталоге нет (например, жим в тренажёре),
передаём только категорию: Garmin покажет её, а русское название и диапазон повторов — в заметке шага.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from app.training import templates as TR

# ключ каталога бота → (категория Garmin, упражнение Garmin или None)
GARMIN_EXERCISES: dict[str, tuple[str, str | None]] = {
    "chest_press": ("BENCH_PRESS", None),
    "db_press": ("BENCH_PRESS", "DUMBBELL_BENCH_PRESS"),
    "pushup": ("PUSH_UP", "INCLINE_PUSH_UP"),
    "row": ("ROW", "SEATED_CABLE_ROW"),
    "db_row": ("ROW", "DUMBBELL_ROW"),
    "machine_row": ("ROW", None),
    "leg_curl": ("LEG_CURL", "WEIGHTED_LEG_CURL"),
    "lying_curl": ("LEG_CURL", "WEIGHTED_LEG_CURL"),
    "glute_bridge": ("HIP_RAISE", "HIP_RAISE"),
    "lat_pulldown": ("PULL_UP", "LAT_PULLDOWN"),
    "assisted_pullup": ("PULL_UP", None),
    "shoulder_press": ("SHOULDER_PRESS", None),
    "db_shoulder": ("SHOULDER_PRESS", "SEATED_DUMBBELL_SHOULDER_PRESS"),
    "leg_press_short": ("SQUAT", "LEG_PRESS"),
    "squat": ("SQUAT", "BARBELL_BACK_SQUAT"),
    "lunge": ("LUNGE", "DUMBBELL_LUNGE"),
    "plank": ("PLANK", "PLANK"),
    "dead_bug": ("HIP_STABILITY", "DEAD_BUG"),
    "bench_press": ("BENCH_PRESS", "BARBELL_BENCH_PRESS"),
    "incline_db_press": ("BENCH_PRESS", "INCLINE_DUMBBELL_BENCH_PRESS"),
    "butterfly": ("FLYE", None),
    "face_pull": ("ROW", "FACE_PULL"),
    "lateral_raise": ("LATERAL_RAISE", None),
    "barbell_curl": ("CURL", "BARBELL_BICEPS_CURL"),
    "db_curl": ("CURL", "DUMBBELL_BICEPS_CURL"),
    "hammer_curl": ("CURL", "DUMBBELL_HAMMER_CURL"),
    "triceps_pressdown": ("TRICEPS_EXTENSION", "TRICEPS_PRESSDOWN"),
    "french_press": ("TRICEPS_EXTENSION", None),
    "hyperextension": ("HYPEREXTENSION", None),
    "calf_raise": ("CALF_RAISE", "STANDING_CALF_RAISE"),
    "leg_extension": ("CRUNCH", "WEIGHTED_LEG_EXTENSIONS"),
    "romanian_deadlift": ("DEADLIFT", "ROMANIAN_DEADLIFT"),
    "hip_thrust": ("HIP_RAISE", "BARBELL_HIP_THRUST_WITH_BENCH"),
    "barbell_row": ("ROW", "BENT_OVER_ROW_WITH_BARBELL"),
    "deadlift": ("DEADLIFT", "BARBELL_DEADLIFT"),
    "cable_crunch": ("CRUNCH", "CABLE_CRUNCH"),
}
TIMED = {"plank": 30}  # держим по времени, а не на повторы
NO_WEIGHT = {"assisted_pullup"}  # вес в гравитроне — это помощь, а не нагрузка
WARMUP_S = 300


def takes_weight(key: str) -> bool:
    ex = TR.CATALOG.get(key)
    return ex is not None and ex.equipment != "свой вес" and key not in NO_WEIGHT


def workout_spec(planned: dict[str, Any], day: date, weights: dict[str, Any] | None = None) -> dict[str, Any]:
    """Спецификация тренировки. `weights` — последний подтверждённый рабочий вес по ключу упражнения."""
    weights = weights or {}
    warm: dict[str, Any] = {"type": "warmup", "time": WARMUP_S}
    if planned.get("warmup"):
        warm["notes"] = str(planned["warmup"])[:500]
    steps: list[dict[str, Any]] = [warm]
    rest = {"type": "rest", "restSeconds": int(planned.get("rest_s", 90))}
    for key in planned.get("exercises", []):
        ex = TR.CATALOG.get(key)
        if ex is None or key not in GARMIN_EXERCISES:
            continue
        own = (planned.get("per") or {}).get(key) or {}  # свои подходы и повторы этого упражнения
        reps_text = str(own.get("reps") or planned.get("reps", "8–10"))
        reps = int(reps_text.replace("–", "-").split("-")[-1])
        sets = int(own.get("sets") or planned.get("sets", 2))
        category, name = GARMIN_EXERCISES[key]
        step: dict[str, Any] = {"type": "interval", "exercise": {"category": category, **({"name": name} if name else {})}}
        if key in TIMED:
            step["time"] = TIMED[key]
            step["notes"] = f"{ex.name}: {TIMED[key]} секунд"
        else:
            step["reps"] = reps
            step["notes"] = f"{ex.name}: {reps_text} повторов, запас {int(planned.get('rir', 3))}"
        if takes_weight(key) and weights.get(key) is not None:
            step["weightKg"] = float(Decimal(str(weights[key])))
        # repeat у сервиса — минимум 2 раза
        steps += [{"type": "repeat", "times": sets, "steps": [step, dict(rest)]}] if sets >= 2 else [step, dict(rest)]
    title = TR.session_title(planned.get("exercises", []))
    return {"name": f"Тренер: {title} {day:%d.%m}", "sport": "strength_training", "steps": steps}


def _num(v: Any) -> str:
    return f"{float(v):g}".replace(".", ",")


def _describe_step(st: dict[str, Any], times: int, rest: Any) -> str:
    ex = st.get("exercise") or {}
    title = str(st.get("notes") or "").split(":")[0] or str(ex.get("name") or ex.get("category") or st.get("type"))
    amount = f"{st['reps']} повторов" if st.get("reps") else f"{_num(st['time'])} с" if st.get("time") else "до кнопки Lap"
    parts = [f"{times} × {amount}"]
    if st.get("weightKg"):
        parts.append(f"{_num(st['weightKg'])} кг")
    if rest:
        parts.append(f"отдых {_num(rest)} с")
    return f"• {title} — " + ", ".join(parts)


def describe_spec(spec: dict[str, Any]) -> str:
    """Предпросмотр по-русски: все подходы, повторы, веса и отдых из того, что вернул сервис."""
    lines = [f"«{spec.get('name', '')}»"]
    for st in spec.get("steps") or []:
        if st.get("type") == "warmup":
            lines.append(f"• разминка — {_num(st.get('time', 0) / 60)} мин")
        elif st.get("type") == "repeat":
            inner = st.get("steps") or []
            rest = next((x.get("restSeconds") or x.get("time") for x in inner if x.get("type") == "rest"), None)
            lines += [_describe_step(x, int(st.get("times", 1)), rest) for x in inner if x.get("type") != "rest"]
        elif st.get("type") != "rest":
            lines.append(_describe_step(st, 1, None))
    return "\n".join(lines)
