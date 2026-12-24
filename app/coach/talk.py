"""Разговор: отвечает модель, а записывает и меняет план только код.

Модель видит переписку и всё, что бот знает о дне, и вместе с ответом присылает действия
(записать еду, собрать тренировку, отметить прогулку). Каждое действие код проверяет, выполняет
и дописывает под ответом строкой «✓ …», поэтому всегда видно, что именно записано.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import desc, select

from app.coach import facts as F
from app.coach import texts as T
from app.coach import workouts as W
from app.coach.base import Ctx, Reply, btn, glue
from app.dialog import parse as P
from app.domain import clock
from app.nutrition import calc as N
from app.storage import repo
from app.storage.models import Commitment, ExerciseSet, Measurement
from app.training import edit as E
from app.training import templates as TR

log = logging.getLogger(__name__)

HISTORY = 30  # сколько последних реплик видит модель
MAX_ACTIONS = 12
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
SHORT_DAYS = {"mon": "пн", "tue": "вт", "wed": "ср", "thu": "чт", "fri": "пт", "sat": "сб", "sun": "вс"}

# Чего нет среди действий: модель подсказывает готовую фразу, а выполняет её код.
CAPABILITIES = [
    "«отчёт за неделю» — недельный разбор",
    "«исправь последнее» — показать последнюю запись и удалить её",
    "«пауза до понедельника», «снять паузу» — не писать первым",
    "«экспорт», «удали мои данные»",
    "фото еды или экрана с итогом — опишу и оценю, после «запиши» внесу",
    "данные Garmin (сон, шаги, HRV, пульс покоя, прошлые тренировки) приходят сами, команда /sync обновляет их сразу",
]
GARMIN_WRITE_CAPABILITY = ["«занеси тренировку в гармин» — сегодняшняя тренировка, с предпросмотром и подтверждением"]

PAST_WORKOUT_RE = re.compile(r"трениров|активност|заезд|пробежк|силов|garmin|гармин|интеграц", re.IGNORECASE)
EXERCISE_WORDS = re.compile(r"жим|тяг[аиу]|присед|выпад|планк|сгибани|отжимани|подтягивани|разведени|ягодичн", re.IGNORECASE)
# «Записал» от самой модели, когда записывать было нечего
CLAIM_RE = re.compile(r"(?:^|[.!?\n]\s*)(?:записал|отметил|добавил|прибавил|сохранил|уч[её]л|вн[её]с)\b", re.IGNORECASE)
GO_RE = re.compile(r"^(?:(?:все|ладно|ну|так|я|сегодня|ок|окей|тогда) )*(?:иду|еду|пошел|пошла|пойду|поехали|погнали|хочу|давай)"
                   r"(?: сегодня)? (?:в зал|на тренировку)\b")
MINUTES_RE = re.compile(r"^(?:(?:у меня|сегодня|на зал|на тренировку) )*есть ")
TOTAL_RE = re.compile(r"\b(?:пока|итог|итого|всего|за день|за сегодня)\b")

_SCORE = {"type": "integer", "minimum": 0, "maximum": 10}
_KEYS = {"type": "array", "items": {"type": "string", "enum": sorted(TR.CATALOG)}}

ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": [
            "food_add", "food_total", "food_delete", "scores", "sleep", "walk", "weight", "waist", "sets",
            "workout", "workout_done", "skip_workout", "pain", "commitment", "wake"],
            "description": (
                "food_add — съел что-то (name, kcal, protein_g, approx, day). "
                "food_total — итог еды за весь день (kcal, protein_g, day). "
                "food_delete — убрать запись о еде (id). "
                "scores — самочувствие по шкале 0–10, только названные поля (physical, mental, mood, motivation, work_stress, day). "
                "sleep — сколько спал (hours, day: ночь на этот день). "
                "walk — уже состоявшаяся прогулка (minutes, day). "
                "weight, waist — замер тела (value, day). "
                "sets — сделанные подходы (done_sets). "
                "workout — собрать, показать или изменить тренировку на сегодня; без полей — просто показать "
                "(minutes, level, new, focus, add, remove, sets, reps, rest_s, exercises_count). "
                "workout_done — сегодняшняя тренировка закончена. skip_workout — сегодня точно не идёт в зал. "
                "pain — боль или дискомфорт появились (active=true) или прошли (active=false). "
                "commitment — сделано ли запланированное (kind, verdict, day). "
                "wake — разово сменить подъём (time, day: today или tomorrow).")},
        "day": {"type": "string", "enum": ["today", "yesterday", "tomorrow"],
                "description": "К какому дню относится; по умолчанию сегодня, для wake — завтра."},
        "name": {"type": "string", "description": "Что съел, коротко: «сушки 50 г»."},
        "kcal": {"type": "number"},
        "protein_g": {"type": "number"},
        "approx": {"type": "boolean", "description": "true, если калории или белок — твоя оценка, а не слова человека."},
        "id": {"type": "string", "description": "id записи из facts, например e3 или s2."},
        "physical": _SCORE, "mental": _SCORE, "mood": _SCORE, "motivation": _SCORE, "work_stress": _SCORE,
        "hours": {"type": "number"},
        "minutes": {"type": "integer", "description": "Минуты, которые назвал сам человек. Для workout не придумывай."},
        "value": {"type": "number"},
        "done_sets": {"type": "array", "items": {"type": "object", "properties": {
            "exercise": {"type": "string"}, "weight_kg": {"type": "number"}, "reps": {"type": "integer"},
            "count": {"type": "integer", "description": "Сколько таких подходов подряд."}}, "required": ["reps"]}},
        "level": {"type": "string", "enum": ["normal", "light", "short"],
                  "description": "Только если человек сам попросил обычную, лёгкую или короткую."},
        "new": {"type": "boolean", "description": "true — составить заново, забыв прежние правки."},
        "focus": {"type": "array", "items": {"type": "string", "enum": sorted(TR.POOL)},
                  "description": "Тренировка только на эти мышцы."},
        "add": {**_KEYS, "description": "Какие упражнения добавить: ключи из facts.каталог_упражнений."},
        "remove": {**_KEYS, "description": "Какие упражнения убрать."},
        "sets": {"type": "integer", "description": "Подходов на каждое упражнение."},
        "reps": {"type": "string", "description": "Повторы: «8» или «8-10»."},
        "rest_s": {"type": "integer"},
        "exercises_count": {"type": "integer"},
        "active": {"type": "boolean"},
        "kind": {"type": "string", "enum": ["walk", "gym"]},
        "verdict": {"type": "string", "enum": ["done", "partial", "no"]},
        "time": {"type": "string", "description": "ЧЧ:ММ"},
    },
    "required": ["type"],
}
NAMES = {"food_add": "еду", "food_total": "итог по еде", "food_delete": "удаление записи о еде", "scores": "оценки",
         "sleep": "сон", "walk": "прогулку", "weight": "вес", "waist": "талию", "sets": "подходы",
         "workout": "правку тренировки", "workout_done": "тренировку", "skip_workout": "отмену зала",
         "pain": "самочувствие", "commitment": "отметку о плане", "wake": "подъём"}


class BadAction(ValueError):
    """Модель прислала действие с непонятными данными."""


@dataclass
class Applied:
    receipts: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    food_days: set[date] = field(default_factory=set)
    workout: dict[str, Any] | None = None
    reason: str = ""  # почему пересчитать план дня
    finished: Reply | None = None


def number(a: dict[str, Any], key: str, low: int, high: int) -> Decimal | None:
    """Число в разумных пределах. Нет поля — None, а нелепое значение отменяет действие целиком."""
    v = a.get(key)
    if v is None:
        return None
    if isinstance(v, bool):
        raise BadAction(key)
    try:
        d = Decimal(str(v).replace(",", "."))
    except InvalidOperation:
        raise BadAction(key) from None
    if not d.is_finite() or not low <= d <= high:
        raise BadAction(key)
    return d.quantize(Decimal("0.1"))


def food_words(kcal: Decimal | None, protein: Decimal | None, approx: bool = False) -> str:
    parts = [f"{T.num(kcal)} ккал"] if kcal is not None else []
    parts += [f"{T.num(protein)} г белка"] if protein is not None else []
    return ("примерно " if approx else "") + " и ".join(parts)


class Talk:
    """Часть тренера, которая ведёт свободный разговор. Данные и план меняют методы Coach."""

    # ------------------------------------------------------------------ когда хватит правил

    async def _plain_command(self, c: Ctx, text: str, intents: list[str], survey: bool) -> bool:
        """Короткая однозначная команда: ответ мгновенный, лимит модели не тратится. Всё остальное — разговор."""
        low = re.sub(r"[.,;!]+(?=\s|$)", "", E.clean(text))
        n = len(low.split())
        if "?" in text or n > 12 or re.search(r"\b(?:нет|почему|зачем|вчера|позавчера)\b|\bне\b(?! пиши до)", low):
            return False
        kinds = set(intents)
        if kinds == {"wake_change"}:
            return n <= 6 and P.parse_clock_time(text) is not None
        if kinds == {"pause"}:
            return n <= 6 and re.match(r"пауза|не пиши до|помолчи", low) is not None
        if P.parse_relative_day(text) != 0:
            return False
        limits = {"delete_data": 6, "export": 6, "garmin_save": 8, "resume": 4, "week_report": 4, "help": 4,
                  "show_plan": 5, "charged": 3}
        if len(kinds) == 1 and (k := next(iter(kinds))) in limits:
            return n <= limits[k]
        if low in ("исправь", "исправь последнее", "замени упражнение", "заменить упражнение", "закончил", "закончила"):
            return True
        if kinds - {"gym_go", "workout_make", "gym_swap"}:
            return False
        minutes = P.parse_available_minutes(text)
        if "gym_go" in kinds:
            return GO_RE.match(low) is not None and n <= (8 if minutes else 4)
        edit = E.parse_edit(text, making="workout_make" in kinds)
        if "workout_make" in kinds:
            return n <= 4 and not edit.unclear
        if edit.ops and not edit.unclear and n <= 5:
            return await F.active_session(c.s, c.today) is not None
        if kinds:
            return False
        if minutes is not None:
            return n <= 6 and MINUTES_RE.match(low) is not None
        sc = P.parse_scores(text, expecting=survey)
        if sc is not None and sc.filled():
            return n <= (10 if len(sc.filled()) == 5 else 3)
        if P.parse_energy_update(text) is not None:
            return n <= 3
        if P.parse_sleep_hours(text) is not None:
            return n <= 4
        if P.parse_sets(text):
            return n <= 10 and re.search(r"\d\s*[xх×*]\s*\d", low) is not None
        food = P.parse_food_total(text)
        if food is not None:
            return n <= 8 and None not in (food.kcal, food.protein_g) and TOTAL_RE.search(low) is not None
        return n <= 4 and re.match(r"(?:вес|талия)\b", low) is not None and bool(P.parse_measurements(text))

    # ------------------------------------------------------------------ что видит модель

    async def _history(self, c: Ctx, limit: int = HISTORY) -> list[tuple[str, str]]:
        """Последние реплики с пометками дня: без них вчерашний разговор сливается с сегодняшним."""
        out: list[tuple[str, str]] = []
        day = None
        for t in await repo.recent_turns(c.s, limit):
            if t.local_date != day:
                day = t.local_date
                out.append(("note", f"Переписка за {clock.human_date(day, c.today)}:"))
            out.append((t.role, t.text))
        return out

    async def _food_facts(self, c: Ctx, d: date) -> dict[str, Any]:
        snaps, entries = await F.food_today(c.s, d)
        rows = [{"id": f"s{x.id}", "что": "итог дня", "время": T.hhmm(clock.to_local(x.as_of).time()),
                 "сколько": food_words(x.kcal, x.protein_g)} for x in snaps]
        rows += [{"id": f"e{x.id}", "что": x.name or "еда", "сколько": food_words(x.kcal, x.protein_g, x.accuracy != "exact"),
                  **({"уже_в_итоге": True} if x.included_in_snapshot else {})} for x in entries]
        if not rows:
            return {"записи": "ничего не записано"}
        eaten = (await self._day_total(c, d)).eaten
        return {"всего": food_words(eaten.kcal, eaten.protein_g), "записи": rows}

    async def _talk_facts(self, c: Ctx, replied: str = "") -> dict[str, Any]:
        p = c.profile
        target, eaten = self.target_macros(c), (await self._day_total(c, c.today)).eaten
        food = await self._food_facts(c, c.today)
        food["цель"] = food_words(target.kcal, target.protein_g)
        if eaten.kcal is not None or eaten.protein_g is not None:
            food["остаток"] = N.describe_remaining(target, eaten)
        excluded = TR.excluded_keys(self._excluded(c, False))
        out: dict[str, Any] = {
            "сейчас": f"{WEEKDAYS[c.today.weekday()]}, {c.today:%d.%m.%Y}, {T.hhmm(c.now.time())}",
            "профиль": {k: p[k] for k in ("goal", "goals_in_order", "height_cm", "weight_goal_kg", "restrictions", "cardio",
                                          "training_note", "meal_ideas", "available_minutes") if p.get(k)},
            "зал_по_графику": ", ".join(SHORT_DAYS.get(x, x) for x in p.get("training_days") or [])
                              + f" в {self.training_time(c)}",
            "сегодня": await self.day_facts(c),
            "еда_сегодня": food,
            "еда_вчера": await self._food_facts(c, c.today - timedelta(days=1)),
            "отбой": self.sleep_line(c),
            "past_workouts": await W.history(c.s, c.today),
            "каталог_упражнений": {k: e.name for k, e in TR.CATALOG.items() if k not in excluded},
            "исключены_самим_человеком": [TR.CATALOG[k].name for k in sorted(excluded) if k in TR.CATALOG],
            "capabilities": CAPABILITIES + (GARMIN_WRITE_CAPABILITY if self.garmin_can_write(c) else []),
        }
        if plan := await F.current_plan(c.s, c.today):
            out["план_дня"] = self.plan_text(c, plan)
        if (await self.day_flags(c)).get("pain"):
            out["дискомфорт_сегодня"] = "да, нагрузку не увеличиваем"
        out["тренировка_сегодня"] = await self._session_facts(c)
        words = {"proposed": "предложено", "agreed": "договорились", "done": "сделано", "partial": "частично",
                 "cancelled": "отменено", "no_report": "нет ответа", "moved": "перенесено"}
        rows = (await c.s.execute(select(Commitment).where(
            Commitment.due_date >= c.today - timedelta(days=1), Commitment.due_date <= c.today)
            .order_by(Commitment.id))).scalars()
        if deals := [f"{clock.human_date(x.due_date, c.today)}: {x.text} — {words.get(x.status, x.status)}" for x in rows]:
            out["договорённости"] = deals[-6:]
        for kind, label in (("weight", "вес_кг"), ("waist", "талия_см")):
            if ms := await F.measurements(c.s, kind, c.today - timedelta(days=60), c.today):
                out[label] = [f"{clock.human_date(m.local_date, c.today)}: {T.num(m.value)}" for m in ms[-3:]]
        if replied:
            out["человек_отвечает_на_сообщение"] = replied[:800]
        return out

    async def _session_facts(self, c: Ctx) -> Any:
        if await self._gym_done_today(c):
            return "уже сделана"
        sess = await F.active_session(c.s, c.today)
        if sess is None or not (sess.planned or {}).get("exercises"):
            return "ещё не составлена"
        sets = (await c.s.execute(select(ExerciseSet).where(
            ExerciseSet.session_id == sess.id, ExerciseSet.deleted.is_(False)).order_by(ExerciseSet.position))).scalars().all()
        return {"статус": "идёт" if sess.status == "active" else "составлена, ещё не начата",
                "состав": self._render_planned(sess.planned),
                "сделанные_подходы": [f"{x.exercise} {T.num(x.weight_kg)}×{x.reps}" for x in sets] or "пока нет"}

    # ------------------------------------------------------------------ сам разговор

    def _can_talk(self, c: Ctx) -> bool:
        return bool(c.prefs.get("model_enabled") and self.provider_factory is not None)

    async def _talk(self, c: Ctx, text: str, replied: str = "") -> tuple[Reply | None, bool]:
        """Ответ модели с выполненными действиями. Второе значение — исчерпан ли дневной лимит."""
        if PAST_WORKOUT_RE.search(text) and self.garmin_ready(c.prefs):
            await self._garmin_refresh(force=False)  # тренировка могла закончиться только что
        answer = provider = None
        try:
            provider = self.provider_factory(c.prefs)
            answer = await provider.chat(
                instructions=str(c.profile.get("coach_instructions") or ""),
                facts=await self._talk_facts(c, replied),
                history=await self._history(c),
                action_schema=ACTION_SCHEMA,
            )
        except Exception:  # модель никогда не ломает ответ
            log.exception("model chat failed")
        if answer is None:
            return None, getattr(provider, "exhausted", False) is True

        # Строки «✓ …» ставит только код: если модель переписала их из истории, это не запись
        said = "\n".join(ln for ln in answer.text.splitlines() if not ln.lstrip().startswith("✓")).strip()
        done = Applied()
        for a in answer.actions[:MAX_ACTIONS]:
            await self._apply(c, a, text, done)
        for d in sorted(done.food_days):
            done.receipts.append(await self._day_line(c, d))
        if done.failed:
            log.info("chat actions rejected: %s", ", ".join(done.failed))
            names = ", ".join(dict.fromkeys(NAMES.get(k, "часть сообщения") for k in done.failed))
            done.receipts.append(f"Не получилось записать: {names}. Напиши иначе или с числами.")

        plan_text, buttons = await self._talk_plan(c, done)
        if done.finished is not None:
            plan_text = glue([plan_text, done.finished.text])
            buttons = done.finished.buttons + buttons
        if not done.receipts and not plan_text and CLAIM_RE.search(said):
            said += "\n\nВ дневник по этому сообщению ничего не записано. Если нужно — напиши, что внести."
        if done.workout is None and len({w.lower() for w in EXERCISE_WORDS.findall(said)}) >= 3:
            # модель всё-таки расписала упражнения: честно говорим, что плана за этим нет
            said += "\n\nЭто совет текстом, в план он не записан. Настоящую тренировку составлю по кнопке."
            buttons = [[btn("Составить тренировку", "gym:go")]] + buttons
        body = "\n\n".join(x for x in (said, "\n".join(done.receipts), plan_text) if x)
        return (Reply(body, buttons, link=("day", None, c.today)) if body else None), False

    async def _talk_plan(self, c: Ctx, done: Applied) -> tuple[str, list[list[tuple[str, str]]]]:
        """Пересчитать день после записей. Молчим, если для человека ничего не поменялось."""
        w = done.workout
        if w is None and not done.reason:
            return "", []
        if w is None:
            r = await self._replan(c, reason=done.reason)
            if (r.prev is not None and r.prev.mode == r.plan.mode) or (await self.day_flags(c)).get("skip"):
                return "", []  # зал снят — это уже сказано, уговаривать на прогулку не нужно
            return self.plan_text(c, r.plan), self.plan_buttons(c, r.plan)
        minutes = int(w["minutes"]) if w.get("minutes") else None
        level = w.get("level") if w.get("level") in ("normal", "light", "short") else None
        if (await self.day_flags(c)).get("skip"):
            await self.set_day_flags(c, skip=False)
        r = await self._replan(c, reason=done.reason or (f"есть {minutes} минут" if minutes else ""), go=True,
                               edit=E.Parsed(ops=E.ops_from_action(w), level=level), making=w.get("new") is True,
                               minutes=minutes)
        return r.text, r.buttons

    # ------------------------------------------------------------------ действия

    async def _apply(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        kind = str(a.get("type") or "")
        if kind not in NAMES:
            done.failed.append(kind)
            return
        kept = list(done.receipts)
        try:
            async with c.s.begin_nested():  # неудачное действие не портит остальные
                await getattr(self, f"_do_{kind}")(c, a, text, done)
        except BadAction:
            done.failed.append(kind)
            done.receipts = kept
        except Exception:
            log.exception("chat action %s failed", kind)
            done.failed.append(kind)
            done.receipts = kept

    @staticmethod
    def _action_day(c: Ctx, a: dict[str, Any]) -> date:
        return c.today - timedelta(days=1) if a.get("day") == "yesterday" else c.today

    async def _do_food_add(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        kcal, protein = number(a, "kcal", 0, 5000), number(a, "protein_g", 0, 400)
        if kcal is None and protein is None:
            raise BadAction("kcal")
        d = self._action_day(c, a)
        done.receipts.append("✓ " + await self._add_food(c, d, str(a.get("name") or ""), kcal, protein,
                                                         approx=a.get("approx") is not False))
        done.food_days.add(d)

    async def _do_food_total(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        kcal, protein = number(a, "kcal", 0, 12000), number(a, "protein_g", 0, 600)
        if kcal is None and protein is None:
            raise BadAction("kcal")
        d = self._action_day(c, a)
        await self._replace_food_total(c, d, P.FoodTotal(kcal, protein))
        done.receipts.append(f"✓ Записал итог по еде{'' if d == c.today else ' за вчера'}: {food_words(kcal, protein)}.")
        done.food_days.add(d)

    async def _do_food_delete(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        m = re.fullmatch(r"([es])(\d{1,9})", str(a.get("id") or ""))
        if not m:
            raise BadAction("id")
        entity, eid = ("eat" if m[1] == "e" else "food"), int(m[2])
        row = await self._live_row(c, entity, eid)
        if row is None or row.local_date < c.today - timedelta(days=1):
            raise BadAction("id")
        name = await self._describe_entity(c, entity, eid)
        await self.remove_entity(c, entity, eid)
        done.receipts.append(f"✓ Убрал: {name}.")
        done.food_days.add(row.local_date)

    async def _do_scores(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        got = {k: int(v) for k in F.SCORE_FIELDS if (v := number(a, k, 0, 10)) is not None}
        if not got:
            raise BadAction("scores")
        d = self._action_day(c, a)
        if d == c.today and set(got) == {"physical"} and await F.morning_checkin_row(c.s, d) is not None:
            await self._save_energy_update(c, got["physical"])  # уточнение по ходу дня, утреннюю оценку не трогаем
            done.receipts.append(f"✓ Записал: физическая энергия сейчас {got['physical']}/10.")
        else:
            msg = await self._save_scores(c, d, got, None, from_survey=False)
            done.receipts.append("✓ " + (msg or f"Записал оценки: {T.scores_line(got)}."))
        if d == c.today:
            done.reason = done.reason or "оценки"
            if (await F.current_checkin(c.s, c.today)).complete:
                await repo.clear_state(c.s, "survey")

    async def _do_sleep(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        hours = number(a, "hours", 0, 16)
        if hours is None:
            raise BadAction("hours")
        d = self._action_day(c, a)
        await self._save_sleep(c, d, hours)
        done.receipts.append(f"✓ Записал сон{'' if d == c.today else ' за вчера'}: {T.num(hours)} ч.")
        if d == c.today:
            done.reason = done.reason or "сон"

    async def _do_walk(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        minutes = number(a, "minutes", 1, 600)
        off = (self._action_day(c, a) - c.today).days
        await self._report_walk(c, P.WalkReport(int(minutes) if minutes else None, off))
        done.receipts.append(f"✓ Отметил прогулку{' за вчера' if off else ''}" + (f": {int(minutes)} минут." if minutes else "."))

    async def _measure(self, c: Ctx, a: dict[str, Any], done: Applied, kind: str, unit: str, low: int, high: int) -> None:
        v = number(a, "value", low, high)
        if v is None:
            raise BadAction("value")
        d = self._action_day(c, a)
        c.s.add(Measurement(kind=kind, value=v, unit=unit, local_date=d))
        await c.s.flush()
        done.receipts.append(f"✓ Записал {'вес' if kind == 'weight' else 'талию'}{'' if d == c.today else ' за вчера'}: "
                             f"{T.num(v)} {'кг' if unit == 'kg' else 'см'}.")

    async def _do_weight(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        await self._measure(c, a, done, "weight", "kg", 30, 250)

    async def _do_waist(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        await self._measure(c, a, done, "waist", "cm", 40, 200)

    async def _do_sets(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        sets = []
        for x in [x for x in a.get("done_sets") or [] if isinstance(x, dict)][:20]:
            reps, count = number(x, "reps", 1, 100), number(x, "count", 1, 20)
            if reps is None:
                raise BadAction("reps")
            name = str(x.get("exercise") or "").strip().lower()[:80] or None
            sets.append(P.SetEntry(name, number(x, "weight_kg", 0, 500), int(reps), int(count or 1)))
        if not sets:
            raise BadAction("done_sets")
        done.receipts.append("✓ " + await self._save_sets(c, sets))

    async def _do_workout(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        number(a, "minutes", 10, 300)
        merged = dict(done.workout or {})
        for k, v in a.items():
            merged[k] = [*merged[k], *v] if isinstance(v, list) and isinstance(merged.get(k), list) else v
        done.workout = merged

    async def _do_workout_done(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        done.finished = await self._finish_session(c, text)

    async def _do_skip_workout(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        await self.set_day_flags(c, skip=True)
        done.receipts.append("✓ Зал на сегодня снял.")
        done.reason = done.reason or "зал отменён"

    async def _do_pain(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        on = a.get("active") is not False
        await self.set_day_flags(c, pain=on)
        done.receipts.append("✓ Учёл дискомфорт: сегодня только движения без боли." if on
                             else "✓ Дискомфорт прошёл, ограничение на сегодня снял.")
        done.reason = done.reason or "дискомфорт"

    async def _do_commitment(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        kind, verdict, d = a.get("kind"), a.get("verdict"), self._action_day(c, a)
        if kind not in ("walk", "gym") or verdict not in ("done", "partial", "no"):
            raise BadAction("commitment")
        if d == c.today and kind == "gym" and verdict != "partial":
            await (self._do_workout_done if verdict == "done" else self._do_skip_workout)(c, a, text, done)
            return
        cm = (await c.s.execute(select(Commitment).where(
            Commitment.due_date == d, Commitment.kind == kind, Commitment.status.in_(("proposed", "agreed", "no_report")))
            .order_by(desc(Commitment.id)).limit(1))).scalar_one_or_none()
        if cm is None:
            if verdict == "no":
                raise BadAction("commitment")
            cm = Commitment(due_date=d, kind=kind, text={"walk": "прогулка", "gym": "зал"}[kind], status="agreed")
            c.s.add(cm)
        done.receipts.append("✓ " + self._mark_commitment(c, cm, verdict, text))
        await c.s.flush()

    async def _do_wake(self, c: Ctx, a: dict[str, Any], text: str, done: Applied) -> None:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(a.get("time") or ""))
        if not m or int(m[1]) > 23 or int(m[2]) > 59:
            raise BadAction("time")
        day = c.today + timedelta(days=0 if a.get("day") == "today" else 1)
        done.receipts.append("✓ " + await self._set_wake(c, day, clock.parse_hhmm(f"{int(m[1]):02d}:{m[2]}")))
