"""Шаблоны занятий. Ограничения профиля фильтруют упражнения; рабочий вес автоматически не растёт."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Exercise:
    key: str
    name: str
    equipment: str
    groups: tuple[str, ...]  # мышцы; первая — основная
    knee_load: bool = False  # заметная нагрузка на колено
    swaps: tuple[str, ...] = ()


CATALOG: dict[str, Exercise] = {
    e.key: e
    for e in (
        Exercise("chest_press", "жим в тренажёре", "тренажёр", ("chest",), swaps=("db_press", "pushup")),
        Exercise("db_press", "жим гантелей лёжа", "гантели", ("chest",), swaps=("chest_press", "pushup")),
        Exercise("pushup", "отжимания от скамьи", "свой вес", ("chest",), swaps=("chest_press",)),
        Exercise("row", "горизонтальная тяга", "блок", ("back",), swaps=("db_row", "machine_row")),
        Exercise("db_row", "тяга гантели в наклоне с опорой", "гантели", ("back",), swaps=("row",)),
        Exercise("machine_row", "тяга в рычажном тренажёре", "тренажёр", ("back",), swaps=("row",)),
        Exercise("leg_curl", "сгибание ног сидя", "тренажёр", ("legs",), swaps=("lying_curl", "glute_bridge")),
        Exercise("lying_curl", "сгибание ног лёжа", "тренажёр", ("legs",), swaps=("leg_curl",)),
        Exercise("glute_bridge", "ягодичный мост", "свой вес", ("legs",), swaps=("leg_curl",)),
        Exercise("lat_pulldown", "тяга верхнего блока", "блок", ("back",), swaps=("assisted_pullup",)),
        Exercise("assisted_pullup", "подтягивания в гравитроне", "тренажёр", ("back",), swaps=("lat_pulldown",)),
        Exercise("shoulder_press", "жим вверх в тренажёре", "тренажёр", ("shoulders",), swaps=("db_shoulder",)),
        Exercise("db_shoulder", "жим гантелей сидя", "гантели", ("shoulders",), swaps=("shoulder_press",)),
        Exercise("leg_press_short", "жим ногами в неполной амплитуде", "тренажёр", ("legs",), knee_load=True,
                 swaps=("glute_bridge",)),
        Exercise("squat", "приседания", "штанга", ("legs",), knee_load=True, swaps=("glute_bridge",)),
        Exercise("lunge", "выпады", "гантели", ("legs",), knee_load=True, swaps=("glute_bridge",)),
        Exercise("plank", "планка", "свой вес", ("core",), swaps=("dead_bug",)),
        Exercise("dead_bug", "«мёртвый жук»", "свой вес", ("core",), swaps=("plank",)),
        Exercise("bench_press", "жим штанги лёжа", "штанга", ("chest",), swaps=("db_press", "chest_press")),
        Exercise("incline_db_press", "жим гантелей на наклонной скамье", "гантели", ("chest",),
                 swaps=("db_press", "chest_press")),
        Exercise("butterfly", "сведение рук в тренажёре", "тренажёр", ("chest",), swaps=("db_press",)),
        Exercise("face_pull", "тяга к лицу", "блок", ("shoulders",), swaps=("lateral_raise",)),
        Exercise("lateral_raise", "махи гантелей в стороны", "гантели", ("shoulders",), swaps=("face_pull",)),
        Exercise("barbell_curl", "сгибание рук со штангой", "штанга", ("biceps",), swaps=("db_curl", "hammer_curl")),
        Exercise("db_curl", "сгибание рук с гантелями", "гантели", ("biceps",), swaps=("barbell_curl", "hammer_curl")),
        Exercise("hammer_curl", "сгибание рук «молоток»", "гантели", ("biceps",), swaps=("db_curl",)),
        Exercise("triceps_pressdown", "разгибание рук на блоке", "блок", ("triceps",), swaps=("french_press",)),
        Exercise("french_press", "французский жим", "штанга", ("triceps",), swaps=("triceps_pressdown",)),
        Exercise("hyperextension", "гиперэкстензия", "свой вес", ("legs",), swaps=("glute_bridge",)),
        Exercise("calf_raise", "подъём на носки", "тренажёр", ("legs",)),
        Exercise("leg_extension", "разгибание ног", "тренажёр", ("legs",), knee_load=True, swaps=("leg_curl",)),
        Exercise("romanian_deadlift", "румынская тяга", "штанга", ("legs",), swaps=("hyperextension",)),
        Exercise("hip_thrust", "ягодичный мост со штангой", "штанга", ("legs",), swaps=("glute_bridge",)),
        Exercise("barbell_row", "тяга штанги в наклоне", "штанга", ("back",), swaps=("db_row", "row")),
        Exercise("deadlift", "становая тяга", "штанга", ("back", "legs"), swaps=("hyperextension", "barbell_row")),
        Exercise("cable_crunch", "скручивания на блоке", "блок", ("core",), swaps=("dead_bug",)),
    )
}

TEMPLATES: dict[str, tuple[str, ...]] = {
    "full_body": ("chest_press", "row", "leg_curl", "lat_pulldown", "shoulder_press", "plank"),
}

# Из чего выбирать, когда просят мышцу, а не упражнение. Порядок — предпочтение.
POOL: dict[str, tuple[str, ...]] = {
    "chest": ("chest_press", "butterfly", "bench_press", "incline_db_press", "db_press", "pushup"),
    "back": ("row", "lat_pulldown", "barbell_row", "db_row", "deadlift", "machine_row", "assisted_pullup"),
    "legs": ("leg_curl", "leg_press_short", "glute_bridge", "leg_extension", "calf_raise", "hyperextension", "hip_thrust",
             "romanian_deadlift", "squat", "lunge", "lying_curl"),
    "shoulders": ("shoulder_press", "lateral_raise", "face_pull", "db_shoulder"),
    "core": ("plank", "dead_bug", "cable_crunch"),
    "biceps": ("barbell_curl", "hammer_curl", "db_curl"),
    "triceps": ("triceps_pressdown", "french_press"),
}
# Вспомогательные мышцы устают вместе с основными.
HELPERS = {"chest": "triceps", "shoulders": "triceps", "back": "biceps"}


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
    return out - {k[1:] for k in out if k.startswith("+")}


def with_allowed(excluded: list[str] | None, allowed_keys: list[str] | None) -> list[str]:
    """Личные разрешения профиля (allowed_exercises) в одном списке с исключениями: «+ключ».
    Разрешённое упражнение доступно, даже если его закрывает исключение или осторожность с коленом."""
    return [*(excluded or []), *(f"+{str(k).strip()}" for k in allowed_keys or [])]


def allowed(ex: Exercise, restrictions: list[str], excluded: set[str] | None = None) -> bool:
    if excluded and f"+{ex.key}" in excluded:
        return True
    if excluded and ex.key in excluded:
        return False
    return not (ex.knee_load and knee_limited(restrictions))


def tired_groups(recent: set[str] | None) -> set[str]:
    return set(recent or ()) | {HELPERS[g] for g in recent or () if g in HELPERS}


def pick_more(current: list[str], n: int, restrictions: list[str], excluded: list[str] | None = None,
              recent: set[str] | None = None, only_fresh: bool = False) -> list[str]:
    """Ещё n упражнений: на мышцы, которых в занятии меньше и которые не работали вчера."""
    banned, tired = excluded_keys(excluded), tired_groups(recent)
    out: list[str] = []
    order = list(POOL)
    for _ in range(max(n, 0)):
        have = [CATALOG[k].groups[0] for k in [*current, *out] if k in CATALOG]
        for g in sorted(order, key=lambda g: (g in tired, have.count(g), order.index(g))):
            if only_fresh and g in tired:
                continue
            key = next((k for k in POOL[g] if k not in current and k not in out
                        and not tired.intersection(CATALOG[k].groups[1:])
                        and allowed(CATALOG[k], restrictions, banned)), None)
            if key:
                out.append(key)
                break
    return out


def build_session(template: str, minutes: int, intensity: str, restrictions: list[str],
                  excluded: list[str] | None = None, recent: set[str] | None = None) -> SessionPlan:
    """intensity: normal | light | short. Число упражнений зависит от времени.
    Исключённое упражнение заменяется первой допустимой заменой, иначе выпадает.
    recent — мышцы, работавшие вчера: их упражнения уступают место остальным."""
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
    tired = tired_groups(recent)
    if tired:
        fresh = [e.key for e in pool if not tired.intersection(e.groups)]
        fresh += pick_more(fresh, len(pool) - len(fresh), restrictions, excluded, recent, only_fresh=True)
        # Вчера было всё тело — выбирать не из чего, оставляем шаблон
        tired = tired if len(fresh) >= 3 else set()
        if tired:
            pool = [CATALOG[k] for k in fresh]
    extra = 0 if minutes < 75 else 1 if minutes < 100 else 2  # больше времени — больше работы
    if minutes <= 30:
        count = 3
    elif minutes <= 45:
        count = 4
    else:
        if intensity == "normal":
            keys = [e.key for e in pool]
            pool += [CATALOG[k] for k in pick_more(keys, extra, restrictions, excluded, recent if tired else None)]
        count = len(pool)
    if intensity == "light":
        count = min(count, 4 + min(extra, 1))
        rx = Prescription(sets=2, reps="10–12", rest_s=90, rir=4)
    elif intensity == "short":
        rx = Prescription(sets=2, reps="8–10", rest_s=90, rir=3)
    else:
        rx = Prescription(sets=3, reps="8–10", rest_s=120 if extra == 2 else 90, rir=2)
    plan = SessionPlan(
        minutes=minutes,
        warmup="5 минут лёгкого велосипеда",
        exercises=sorted(pool[:count], key=lambda e: e.groups[0] == "core") if tired or extra else pool[:count],
        rx=rx,
        stop_rule="Если разминка утомляет, на сегодня хватит." if intensity == "light" else "",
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


_TITLES = {"chest": "грудь", "back": "спина", "shoulders": "плечи", "biceps": "бицепс", "triceps": "трицепс",
           "arms": "руки", "legs": "ноги"}


def session_title(exercises: list[str]) -> str:
    """Название занятия по основным мышцам: «Ноги», «Грудь и трицепс», «Верх тела», «Full Body».
    Корпус — довесок к любой тренировке, поэтому называем его, только если больше ничего нет."""
    main = [CATALOG[k].groups[0] for k in exercises if k in CATALOG]
    groups = [g for g in main if g != "core"]
    if not groups:
        return "Корпус" if main else "Силовая"
    if {"biceps", "triceps"} <= set(groups):
        groups = ["arms" if g in ("biceps", "triceps") else g for g in groups]
    order = sorted(dict.fromkeys(groups), key=lambda g: -groups.count(g))  # чего больше, то и первым
    if len(order) > 2:
        return "Full Body" if "legs" in order else "Верх тела"
    text = " и ".join(_TITLES[g] for g in order)
    return text[:1].upper() + text[1:]


def render_session(plan: SessionPlan, per: dict | None = None) -> str:
    """per — свои подходы и повторы у отдельных упражнений (правки владельца)."""
    def title(e: Exercise) -> str:
        own = (per or {}).get(e.key) or {}
        extra = [f"подходов {own['sets']}"] if own.get("sets") else []
        extra += [f"повторов {own['reps']}"] if own.get("reps") else []
        name = e.name[:1].upper() + e.name[1:]
        return f"• {name} ({', '.join(extra)})" if extra else f"• {name}"

    rx = plan.rx
    word = "подходу" if rx.sets == 1 else "подхода" if rx.sets < 5 else "подходов"
    left = "повтор" if rx.rir == 1 else "повтора" if rx.rir < 5 else "повторов"
    lines = [
        f"Тренировка на {plan.minutes} минут. Начни с {plan.warmup}.\n",
        *([title(e) for e in plan.exercises] or ["• Упражнения по самочувствию"]),
        f"\nПо {rx.sets} {word} на {rx.reps} повторов, отдых {rx.rest_s} секунд, "
        + ("до отказа." if rx.rir == 0 else f"оставь {rx.rir} {left} в запасе."),
    ]
    lines.append(" ".join(x for x in [*plan.notes, plan.stop_rule] if x))
    return "\n".join(lines).rstrip()
