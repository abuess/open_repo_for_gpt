"""Шаблоны занятий. Ограничения профиля фильтруют упражнения; рабочий вес автоматически не растёт."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Exercise:
    key: str
    name: str
    equipment: str
    knee_load: bool = False  # заметная нагрузка на колено
    swaps: tuple[str, ...] = ()


CATALOG: dict[str, Exercise] = {
    e.key: e
    for e in (
        Exercise("chest_press", "жим в тренажёре", "тренажёр", swaps=("db_press", "pushup")),
        Exercise("db_press", "жим гантелей лёжа", "гантели", swaps=("chest_press", "pushup")),
        Exercise("pushup", "отжимания от скамьи", "свой вес", swaps=("chest_press",)),
        Exercise("row", "горизонтальная тяга", "блок", swaps=("db_row", "machine_row")),
        Exercise("db_row", "тяга гантели в наклоне с опорой", "гантели", swaps=("row",)),
        Exercise("machine_row", "тяга в рычажном тренажёре", "тренажёр", swaps=("row",)),
        Exercise("leg_curl", "сгибание ног сидя", "тренажёр", swaps=("lying_curl", "glute_bridge")),
        Exercise("lying_curl", "сгибание ног лёжа", "тренажёр", swaps=("leg_curl",)),
        Exercise("glute_bridge", "ягодичный мост", "свой вес", swaps=("leg_curl",)),
        Exercise("lat_pulldown", "тяга верхнего блока", "блок", swaps=("assisted_pullup",)),
        Exercise("assisted_pullup", "подтягивания в гравитроне", "тренажёр", swaps=("lat_pulldown",)),
        Exercise("shoulder_press", "жим вверх в тренажёре", "тренажёр", swaps=("db_shoulder",)),
        Exercise("db_shoulder", "жим гантелей сидя", "гантели", swaps=("shoulder_press",)),
        Exercise("leg_press_short", "жим ногами в неполной амплитуде", "тренажёр", knee_load=True,
                 swaps=("glute_bridge",)),
        Exercise("squat", "приседания", "штанга", knee_load=True, swaps=("glute_bridge",)),
        Exercise("lunge", "выпады", "гантели", knee_load=True, swaps=("glute_bridge",)),
        Exercise("plank", "планка", "свой вес", swaps=("dead_bug",)),
        Exercise("dead_bug", "«мёртвый жук»", "свой вес", swaps=("plank",)),
    )
}

TEMPLATES: dict[str, tuple[str, ...]] = {
    "full_body": ("chest_press", "row", "leg_curl", "lat_pulldown", "shoulder_press", "plank"),
}


@dataclass(frozen=True)
class Prescription:
    sets: int
    reps: str
    rest_s: int
    rir: int


@dataclass
class SessionPlan:
    minutes: int
    warmup: str
    exercises: list[Exercise]
    rx: Prescription
    stop_rule: str
    notes: list[str] = field(default_factory=list)

    def as_payload(self) -> dict:
        return {
            "minutes": self.minutes,
            "warmup": self.warmup,
            "exercises": [e.key for e in self.exercises],
            "sets": self.rx.sets,
            "reps": self.rx.reps,
            "rest_s": self.rx.rest_s,
            "rir": self.rx.rir,
            "stop_rule": self.stop_rule,
            "notes": self.notes,
        }


def knee_limited(restrictions: list[str]) -> bool:
    return any("колен" in r.lower() for r in restrictions or [])


# Синонимы ключей из стартового файла (excluded_exercises) для упражнений каталога.
ALIASES: dict[str, tuple[str, ...]] = {
    "pull_up": ("assisted_pullup",),
    "push_up": ("pushup",),
}


def excluded_keys(excluded: list[str] | None) -> set[str]:
    out: set[str] = set()
    for k in excluded or []:
        k = str(k).strip()
        out.add(k)
        out.update(ALIASES.get(k, ()))
    return out


def allowed(ex: Exercise, restrictions: list[str], excluded: set[str] | None = None) -> bool:
    if excluded and ex.key in excluded:
        return False
    return not (ex.knee_load and knee_limited(restrictions))


def build_session(template: str, minutes: int, intensity: str, restrictions: list[str],
                  excluded: list[str] | None = None) -> SessionPlan:
    """intensity: normal | light | short. Число упражнений зависит от времени.
    Исключённое упражнение заменяется первой допустимой заменой, иначе выпадает."""
    keys = TEMPLATES.get(template) or TEMPLATES["full_body"]
    banned = excluded_keys(excluded)
    pool: list[Exercise] = []
    for k in keys:
        ex = CATALOG[k]
        if not allowed(ex, restrictions, banned):
            ex = next((CATALOG[s] for s in ex.swaps
                       if allowed(CATALOG[s], restrictions, banned) and CATALOG[s] not in pool
                       and s not in keys), None)
        if ex is not None and ex not in pool:
            pool.append(ex)
    if minutes <= 30:
        count = 3
    elif minutes <= 45:
        count = 4
    else:
        count = len(pool)
    if intensity == "light":
        count = min(count, 4)
        rx = Prescription(sets=2, reps="10–12", rest_s=90, rir=4)
    elif intensity == "short":
        rx = Prescription(sets=2, reps="8–10", rest_s=90, rir=3)
    else:
        rx = Prescription(sets=3, reps="8–10", rest_s=90, rir=2)
    plan = SessionPlan(
        minutes=minutes,
        warmup="5 минут лёгкого велосипеда",
        exercises=pool[:count],
        rx=rx,
        stop_rule="Если разминка утомляет, на сегодня хватит.",
    )
    if knee_limited(restrictions):
        plan.notes.append("Колено: только движения без дискомфорта.")
    return plan


def swap_for(key: str, restrictions: list[str], exclude: set[str],
             excluded: list[str] | None = None) -> Exercise | None:
    ex = CATALOG.get(key)
    if ex is None:
        return None
    banned = excluded_keys(excluded)
    for k in ex.swaps:
        alt = CATALOG[k]
        if k not in exclude and allowed(alt, restrictions, banned):
            return alt
    return None


def render_session(plan: SessionPlan) -> str:
    names = [e.name for e in plan.exercises]
    if len(names) > 1:
        listing = ", ".join(names[:-1]) + " и " + names[-1]
    else:
        listing = names[0] if names else "по самочувствию"
    rx = plan.rx
    lines = [
        f"Есть {plan.minutes} минут. Начни с {plan.warmup}.",
        f"Затем {listing}.",
        f"По {rx.sets} подхода на {rx.reps} повторов, отдых {rx.rest_s} секунд, "
        f"оставь {rx.rir} повтора в запасе.",
    ]
    lines += plan.notes
    lines.append(plan.stop_rule)
    return " ".join(lines)
