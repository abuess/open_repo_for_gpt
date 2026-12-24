"""Тренер: единая точка для текста, кнопок и рассылок.

Команда, кнопка и свободная фраза попадают в один обработчик. Короткие однозначные команды
разбирают правила, остальной разговор ведёт модель (app/coach/talk.py), а если она недоступна,
те же правила. Все записи и расчёты делаются здесь и в чистых модулях.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import delete, desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.coach import facts as F
from app.coach import texts as T
from app.coach import workouts as W
from app.coach.base import Ctx, Replan, Reply
from app.coach.base import btn as _btn
from app.coach.base import glue as _glue
from app.coach.decide import BONUS, OFF_DAY, DayInputs, Decision, decide, fatigue_level
from app.coach.talk import PAST_WORKOUT_RE, Talk, food_words
from app.dialog import parse as P
from app.domain import clock
from app.garmin.workout import describe_spec, takes_weight, workout_spec
from app.nutrition import calc as N
from app.storage import repo
from app.storage.models import (
    Base,
    Checkin,
    Commitment,
    Confirmation,
    DailyPlan,
    ExerciseSet,
    FoodEntry,
    FoodSnapshot,
    GarminActivity,
    Measurement,
    ServiceNotice,
    TrainingSession,
)
from app.training import edit as E
from app.training import templates as TR

log = logging.getLogger(__name__)

WEEKDAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
MENU = ("Сегодня", "Зал", "Питание", "Сон", "Прогресс", "Настройки")


# Режим зала ↔ интенсивность шаблона
GYM_MODES = {"normal": "gym", "light": "gym_light", "short": "gym_short"}
INTENSITY = {mode: name for name, mode in GYM_MODES.items()}
LAST_WORKOUT_RE = re.compile(r"(?:последн|прошл|предыдущ|крайн|недавн|вчерашн)\w*(?: \w+){0,2} (?:трениров|силов|заезд|пробежк|активност)",
                             re.IGNORECASE)
KEEP_OPS = {"sets", "reps", "rest", "rir", "effort"}  # общие подходы, повторы, отдых и запас
NO_MEMORY_RE = re.compile(r"не\s+(записыва|запомина|сохраня|запиш|запомн|сохран)", re.IGNORECASE)


# «Прибавь 150 ккал» — это добавка, «пока 1450 и 95 белка» — итог за день
ADD_FOOD_RE = re.compile(r"\b(?:добав\w*|прибав\w*|плюс|ещ[её]|перекус\w*)\b", re.IGNORECASE)
TOTAL_FOOD_RE = re.compile(r"\b(?:пока|уже|итог|итого|всего|за день|за сегодня)\b", re.IGNORECASE)
DONE_WORDS = {"done": "сделано", "partial": "сделано частично", "cancelled": "не вышло", "no_report": "без ответа"}
SILENT_BUTTONS = ("sc", "survey", "del", "set")  # пошаговый опрос и настройки в историю разговора не пишем


class Coach(Talk):
    def __init__(
        self,
        provider_factory: Callable[[dict[str, Any]], Any] | None = None,
        garmin_sync: Any | None = None,
        garmin_writer: Any | None = None,
        delivery_ceiling: str = "on",
    ) -> None:
        self.provider_factory = provider_factory
        self.garmin_sync = garmin_sync
        self.garmin_writer = garmin_writer
        self.delivery_ceiling = delivery_ceiling if delivery_ceiling in ("off", "log", "on") else "off"

    # ------------------------------------------------------------------ общие помощники

    async def ctx(self, s: AsyncSession, now: datetime | None = None) -> Ctx:
        now = clock.to_local(now or clock.now())
        today = now.date()
        return Ctx(s, now, today, await repo.all_prefs(s), await repo.current_profile(s, today))

    def training_day(self, c: Ctx, d: date | None = None) -> bool:
        d = d or c.today
        days = c.profile.get("training_days") or []
        return WEEKDAY_KEYS[d.weekday()] in days

    def training_time(self, c: Ctx) -> str:
        return str(c.profile.get("training_time") or "19:30")

    def wake_time(self, c: Ctx, d: date) -> time:
        override = c.prefs.get("wake_override") or {}
        if override.get("date") == d.isoformat():
            return clock.parse_hhmm(override["time"])
        return clock.parse_hhmm(str(c.profile.get("wake_time") or "09:00"))

    def bedtime(self, c: Ctx, d: date) -> tuple[time, time]:
        """Отбой и начало подготовки ко сну на вечер даты d (под подъём d+1)."""
        base_wake = clock.parse_hhmm(str(c.profile.get("wake_time") or "09:00"))
        base_bed = clock.parse_hhmm(str(c.profile.get("bedtime") or "00:00"))
        in_bed = (datetime.combine(date(2000, 1, 2), base_wake) - datetime.combine(date(2000, 1, 1), base_bed))
        wake_next = self.wake_time(c, d + timedelta(days=1))
        bed_dt = datetime.combine(date(2000, 1, 2), wake_next) - in_bed
        bed = bed_dt.time()
        wind = int(c.profile.get("wind_down_minutes") or 30)
        return bed, T.minus_minutes(bed, wind)

    async def _remember(self, c: Ctx, reply: Reply) -> Reply:
        """Любой ответ попадает в историю: иначе на «что отметил?» модели нечего ответить."""
        if reply.text and not reply.remembered:
            await repo.remember_turn(c.s, "coach", reply.text, c.today)
            reply.remembered = True
        return reply

    async def finalize(self, c: Ctx, reply: Reply) -> Reply:
        """Модель переписывает черновик, если включена и бюджет позволяет. Иначе — черновик.
        В историю диалога попадает тот текст, который реально уходит владельцу."""
        if not reply.use_model or c.model_down or not self._can_talk(c):
            return await self._remember(c, reply)
        try:
            provider = self.provider_factory(c.prefs)
            text = await provider.phrase(
                instructions=str(c.profile.get("coach_instructions") or ""),
                facts=reply.facts,
                draft=reply.text,
                history=await self._history(c, 8),
            )
        except Exception:  # модель никогда не ломает ответ
            log.exception("model phrase failed")
            text = None
        if text:
            reply.text = text
        return await self._remember(c, reply)

    # ------------------------------------------------------------------ план дня

    async def recent_groups(self, c: Ctx) -> set[str]:
        """Мышцы, работавшие вчера: по журналу подходов, сделанному занятию и рассказу в чате.
        Рассказ в журнал не пишем, он только меняет выбор упражнений."""
        from app.storage.models import ChatTurn

        y = c.today - timedelta(days=1)
        rows = (await c.s.execute(select(ChatTurn).where(ChatTurn.local_date >= y)
                                  .order_by(desc(ChatTurn.id)).limit(100))).scalars().all()
        turns = [(t.role, t.text, (t.local_date - c.today).days) for t in reversed(rows)]
        told = E.yesterday_groups(turns)
        if any(role == "user" and day == 0 and E.denies_yesterday(text) for role, text, day in turns):
            return told  # «тренировки вчера не было» сильнее записи в дневнике
        out: set[str] = set()
        sessions = (await c.s.execute(select(TrainingSession).where(
            TrainingSession.local_date == y, TrainingSession.status.in_(("done", "active"))))).scalars().all()
        for sess in sessions:
            names = (await c.s.execute(select(ExerciseSet.exercise).where(
                ExerciseSet.session_id == sess.id, ExerciseSet.deleted.is_(False)))).scalars().all()
            if names:
                out |= E.groups_in(", ".join(names))
            elif sess.status == "done":
                out |= {g for k in (sess.planned or {}).get("exercises", []) if k in TR.CATALOG for g in TR.CATALOG[k].groups}
        return out | told

    @staticmethod
    def _excluded(c: Ctx, pain: bool) -> list[str]:
        """Исключения и личные разрешения. При дискомфорте разрешения на нагрузку колена не действуют."""
        allowed = [k for k in c.profile.get("allowed_exercises") or []
                   if not (pain and k in TR.CATALOG and TR.CATALOG[k].knee_load)]
        return TR.with_allowed(c.profile.get("excluded_exercises"), allowed)

    async def _limits(self, c: Ctx) -> E.Limits:
        pain = bool((await self.day_flags(c)).get("pain"))
        return E.Limits(
            restrictions=list(c.profile.get("restrictions") or []),
            excluded=self._excluded(c, pain),
            recent=await self.recent_groups(c),
            pain=pain,
        )

    async def save_plan(self, c: Ctx, dec: Decision, reason: str, minutes: int | None = None, *,
                        by_user: bool = False, picked: str | None = None, fresh: bool = False,
                        keep_load: bool = False) -> DailyPlan:
        """by_user — зал сегодня решил сам владелец, picked — выбранный им режим.
        fresh — составляем заново, без прежних правок; иначе правки повторяются на новой основе.
        keep_load — упражнения новые, но подходы, повторы и отдых, заданные владельцем сегодня, остаются."""
        prev = await F.current_plan(c.s, c.today)
        old = prev.payload if prev is not None else {}
        payload: dict[str, Any] = {
            "reasons": dec.reasons,
            "tentative": dec.tentative,
            "minutes": dec.minutes,
            "intensity": dec.intensity,
            "minutes_available": minutes if minutes is not None else (prev.payload.get("minutes_available") if prev else None),
        }
        edits = list(old.get("edits") or [])
        if fresh:
            edits = [o for o in edits if keep_load and o["op"] in KEEP_OPS and not (o.get("keys") or o.get("groups"))]
        if edits:
            payload["edits"] = edits
        if dec.mode.startswith("gym"):
            lim = await self._limits(c)
            payload["recent"] = sorted(lim.recent)
            payload["by_user"] = by_user or bool(old.get("by_user"))
            payload["picked"] = picked or (None if fresh else old.get("picked"))
            sess = TR.build_session(
                str(c.profile.get("training_template") or "full_body"),
                dec.minutes or payload["minutes_available"] or 60,
                dec.intensity,
                lim.restrictions,
                lim.excluded,
                lim.recent,
            )
            payload["session"] = E.apply_ops(sess.as_payload(), edits, lim).session
        version = 1
        if prev is not None:
            prev.is_current = False
            version = prev.version + 1
        plan = DailyPlan(
            local_date=c.today, version=version, mode=dec.mode, reason=reason, payload=payload,
            previous_id=prev.id if prev else None, is_current=True,
        )
        c.s.add(plan)
        await c.s.flush()
        await self._sync_main_commitment(c, plan, prev)
        return plan

    async def _decide(self, c: Ctx, prev: DailyPlan | None, *, go: bool = False, level: str | None = None,
                      sticky: bool = True, minutes: int | None = None, over: dict[str, Any] | None = None,
                      ) -> tuple[Decision, str]:
        """Правила + воля владельца. Решил идти в зал — составляем зал, а сомнение говорим одной фразой.
        Отказ остаётся при опасных симптомах, при боли вместе с сильной усталостью и после сделанной тренировки."""
        mine = prev.payload if prev is not None and prev.mode.startswith("gym") else {}
        own = go or (sticky and bool(mine.get("by_user")))
        kw = dict(over or {})
        if minutes is not None:
            kw["minutes_available"] = minutes
        if own:
            kw["training_day"] = True
        inp = await self.day_inputs(c, **kw)
        dec = decide(inp)
        if dec.mode == "gym" and not inp.minutes_available:
            dec.minutes = self.default_minutes(c)
        if not own or dec.mode == "stop" or inp.gym_done or inp.skip_requested or inp.pain:
            note = "Есть дискомфорт, поэтому только лёгкий вариант." if inp.pain and level == "normal" else ""
            return dec, note if dec.mode.startswith("gym") else ""
        if go:
            dec.tentative = False
        strain = fatigue_level(inp)
        have = inp.minutes_available
        want = level or (INTENSITY.get(str(mine.get("picked"))) if strain != "high" else None)
        why = ", ".join(dec.reasons)
        if want:
            note = (f"Сил сегодня немного ({why}): станет тяжело — сбавь веса."
                    if want == "normal" and strain in ("high", "moderate") and dec.reasons else "")
            return Decision(GYM_MODES[want], dec.reasons, intensity=want,
                            minutes=have or {"short": 30, "light": 45}.get(want) or self.default_minutes(c)), note
        if not dec.mode.startswith("gym"):
            return (Decision("gym_light", dec.reasons, minutes=have or 45, intensity="light"),
                    f"Сил сегодня мало ({why}), поэтому вариант лёгкий. Нужен обычный — скажи «сделай обычную тренировку».")
        if dec.mode == "gym_light" and have:
            dec.minutes = have
        return dec, ""

    @staticmethod
    def default_minutes(c: Ctx) -> int:
        """Сколько обычно есть на зал, если сегодня человек этого не говорил."""
        v = c.profile.get("available_minutes")
        v = v[0] if isinstance(v, list) and v else v
        return int(v) if isinstance(v, (int, float)) and 10 <= v <= 300 else 60

    async def _plan_agreed(self, c: Ctx, plan: DailyPlan) -> bool:
        """Владелец уже согласился с этим планом — молча его не меняем."""
        row = (await c.s.execute(
            select(Commitment.id).where(Commitment.plan_id == plan.id, Commitment.status == "agreed").limit(1)
        )).first()
        return row is not None

    async def _sync_main_commitment(self, c: Ctx, plan: DailyPlan, prev: DailyPlan | None) -> None:
        kind = "gym" if plan.mode.startswith("gym") else ("walk" if plan.mode == "walk" else None)
        open_ = [x for x in await F.open_commitments(c.s, c.today) if x.kind in ("gym", "walk")]
        for x in open_:
            if x.kind != kind:
                x.status = "cancelled"
                x.report = f"план изменён: {T.MODE_TITLES.get(plan.mode, plan.mode)}"
        # Несыгранная (ещё не начатая) сессия зала устарела, если план поменялся
        if prev is not None and prev.mode != plan.mode:
            for sess in (await c.s.execute(
                select(TrainingSession).where(TrainingSession.local_date == c.today, TrainingSession.status == "planned")
            )).scalars():
                sess.status = "cancelled"
                sess.report = "план изменён"
        if kind is None or (BONUS in (plan.payload.get("reasons") or []) and not plan.payload.get("by_user")):
            return  # зал вне графика — предложение, пропуск не считаем
        already = (await c.s.execute(
            select(Commitment.id).where(Commitment.due_date == c.today, Commitment.kind == kind,
                                        Commitment.status.in_(("done", "partial"))).limit(1)
        )).first()
        if already is not None:
            return
        same = [x for x in open_ if x.kind == kind]
        text = self._commitment_text(c, plan)
        if same:
            same[-1].plan_id = plan.id
            same[-1].text = text
        else:
            c.s.add(Commitment(due_date=c.today, kind=kind, text=text, status="proposed", plan_id=plan.id))

    def _commitment_text(self, c: Ctx, plan: DailyPlan) -> str:
        if plan.mode == "walk":
            return f"прогулка {plan.payload.get('minutes') or 15} минут"
        return f"{T.MODE_TITLES.get(plan.mode, 'зал')} в {self.training_time(c)}"

    async def day_flags(self, c: Ctx) -> dict[str, Any]:
        st = await repo.get_state(c.s, "day_flags", c.now)
        return st if st and st.get("date") == c.today.isoformat() else {}

    async def set_day_flags(self, c: Ctx, **flags: bool) -> None:
        """Отмена зала, боль и тяжёлые симптомы действуют до конца дня, а не до следующего сообщения."""
        st = dict(await self.day_flags(c))
        st.update(flags)
        st["date"] = c.today.isoformat()
        await repo.set_state(c.s, "day_flags", st, expires_at=clock.at(c.today + timedelta(days=1), time(0, 0)))

    async def day_inputs(self, c: Ctx, **over: Any) -> DayInputs:
        cur = await F.current_checkin(c.s, c.today)
        flags = await self.day_flags(c)
        sleep = cur.sleep_hours
        if sleep is None:
            g = await F.metric_on(c.s, "sleep_seconds", c.today)
            if g and g.value is not None and g.completeness == "complete":
                sleep = (g.value / 3600).quantize(Decimal("0.1"))
        bb = await F.metric_on(c.s, "body_battery_morning", c.today)
        plan = await F.current_plan(c.s, c.today)
        sess_done = await self._gym_done_today(c)
        kw: dict[str, Any] = dict(
            training_day=self.training_day(c),
            sleep_hours=sleep,
            minutes_available=(plan.payload.get("minutes_available") if plan else None),
            gym_done=sess_done,
            body_battery_morning=bb.value if bb and bb.completeness == "complete" else None,
            pain=bool(flags.get("pain")),
            skip_requested=bool(flags.get("skip")),
            severe_symptom=bool(flags.get("severe")),
            trained_yesterday=await self._trained_yesterday(c),
            **{k: cur.scores.get(k) for k in F.SCORE_FIELDS},
        )
        kw.update(over)
        return DayInputs(**kw)

    async def _trained_yesterday(self, c: Ctx) -> bool:
        """Вчерашняя силовая: из дневника, договорённостей, Garmin или рассказа в чате."""
        y = c.today - timedelta(days=1)
        for q in (
            select(TrainingSession.id).where(TrainingSession.local_date == y, TrainingSession.status == "done"),
            select(Commitment.id).where(Commitment.due_date == y, Commitment.kind == "gym",
                                        Commitment.status.in_(("done", "partial"))),
            select(GarminActivity.garmin_id).where(GarminActivity.local_date == y,
                                                   GarminActivity.activity_type == "strength_training"),
        ):
            if (await c.s.execute(q.limit(1))).first() is not None:
                return True
        return bool(await self.recent_groups(c))

    async def _gym_done_today(self, c: Ctx) -> bool:
        row = (
            await c.s.execute(
                select(TrainingSession).where(
                    TrainingSession.local_date == c.today, TrainingSession.status == "done"
                )
            )
        ).first()
        return row is not None

    def plan_text(self, c: Ctx, plan: DailyPlan) -> str:
        p = plan.payload
        tt = self.training_time(c)
        m = p.get("minutes") or 15
        reasons = p.get("reasons") or []
        if plan.mode == "stop":
            return T.SEVERE
        if plan.mode == "rest":
            if "тренировка уже сделана" in reasons:
                return "Тренировка сегодня уже сделана — дальше отдых и восстановление."
            if OFF_DAY in reasons:
                return "Сегодня без зала: по графику отдых, и сил мало."
            if p.get("tentative"):
                return "Сил почти нет, поэтому пока отдых. Станет лучше — жми «Иду в зал»."
            return "Сегодня отдых. Завтра по обычному плану."
        if plan.mode == "walk":
            if "зал отменён" in reasons:
                return f"Вместо зала можно прогуляться {m} минут."
            if OFF_DAY in reasons:
                return f"По графику сегодня без зала: прогулка {m} минут. Хочешь потренироваться — жми «Иду в зал»."
            if p.get("tentative"):
                return f"Сна совсем мало, поэтому пока прогулка {m} минут. Станет лучше — жми «Иду в зал»."
            return f"План: прогулка {m} минут."
        if BONUS in reasons and not p.get("by_user"):
            return (f"По графику сегодня без зала, но сил много, а вчерашней тренировки я не вижу. "
                    f"Предлагаю зал в {tt}. Решил идти — жми «Иду в зал», дам подходы.")
        title = T.MODE_TITLES.get(plan.mode, "зал") + (" с твоими правками" if p.get("edits") else "")
        mins = p.get("minutes") or p.get("minutes_available")
        tail = f", {mins} минут" if mins else ""
        return f"План: {title} в {tt}{tail}. Когда соберёшься, напиши «иду в зал» — дам подходы."

    def plan_buttons(self, c: Ctx, plan: DailyPlan) -> list[list[tuple[str, str]]]:
        if plan.mode == "walk":
            return [[_btn("Иду в зал", "gym:go"), _btn("Беру прогулку", f"plan:accept:{plan.id}")],
                    [_btn("Сегодня отдыхаю", "plan:set:rest"), _btn("Изменить план", "plan:change")]]
        if plan.mode == "rest":
            if "тренировка уже сделана" in (plan.payload.get("reasons") or []):
                return []
            return [[_btn("Иду в зал", "gym:go"), _btn("Отдыхаю", f"plan:accept:{plan.id}")],
                    [_btn("Изменить план", "plan:change")]]
        if plan.mode.startswith("gym"):
            return [[_btn("Иду в зал", "gym:go"), _btn("Изменить план", "plan:change")]] + self._garmin_rows(c)
        return []

    def garmin_can_write(self, c: Ctx) -> bool:
        return bool(c.prefs.get("garmin_write_enabled") and self.garmin_writer is not None)

    def _garmin_rows(self, c: Ctx) -> list[list[tuple[str, str]]]:
        return [[_btn("Занести в Garmin", "gplan")]] if self.garmin_can_write(c) else []

    def nutrition_line(self, c: Ctx) -> str:
        kcal = c.profile.get("kcal_target")
        prot = c.profile.get("protein_g_target")
        if kcal and prot:
            return f"По питанию держим {T.num(kcal)} ккал и {T.num(prot)} г белка."
        return ""

    def sleep_line(self, c: Ctx) -> str:
        bed, wind = self.bedtime(c, c.today)
        return f"В {T.hhmm(wind)} заканчивай дела, в {T.hhmm(bed)} отбой."

    def target_macros(self, c: Ctx) -> N.Macros:
        def dec(k: str) -> Decimal | None:
            v = c.profile.get(k)
            return Decimal(str(v)) if v is not None else None

        return N.Macros(dec("kcal_target"), dec("protein_g_target"), dec("fat_g_target"), dec("carbs_g_target"))

    # ------------------------------------------------------------------ утренний брифинг

    async def briefing(self, s: AsyncSession, now: datetime | None = None, refresh: bool = True) -> Reply | None:
        c = await self.ctx(s, now)
        if refresh and self.garmin_ready(c.prefs):
            await self._garmin_refresh(force=False)
        await self._close_stale_commitments(c)
        cur = await F.current_checkin(s, c.today)
        name = c.profile.get("name") or ""
        lines: list[str] = []
        plan = await F.current_plan(s, c.today)
        dec, _ = await self._decide(c, plan)
        if plan is None:
            plan = await self.save_plan(c, dec, "утренний план")
        elif (plan.reason != "изменено пользователем" and not await self._plan_agreed(c, plan)
              and (plan.mode != dec.mode or bool(plan.payload.get("tentative")) != dec.tentative)):
            plan = await self.save_plan(c, dec, "новые данные к брифингу")
        head = self.plan_text(c, plan)
        lines.append(f"{name}, {head[0].lower()}{head[1:]}" if name else head)

        # Вчерашняя договорённость
        y = c.today - timedelta(days=1)
        prev = await F.last_agreed_commitment(s, y)
        fu_buttons: list[tuple[str, str]] = []
        if prev is not None and (prev.status == "agreed" or (prev.status == "proposed" and prev.kind == "gym")):
            what = {"walk": "прогулка", "gym": "зал"}.get(prev.kind, prev.text)
            was = "был" if prev.kind == "gym" else "была"
            lines.append(f"Вчера по плану {was} {what}. Удалось?")
            prev.asked_at = c.now
            title = {"walk": "Прогулка", "gym": "Зал"}.get(prev.kind)
            fu_buttons = [_btn(f"{title} {was}" if title else "Сделано", f"fu:done:{prev.id}"),
                          _btn("Частично", f"fu:partial:{prev.id}"), _btn("Не вышло", f"fu:no:{prev.id}")]

        # Сон и Garmin
        fresh = await F.garmin_freshness(s, c.today, bool(c.prefs.get("garmin_enabled")))
        buttons: list[list[tuple[str, str]]] = []
        if fu_buttons:
            buttons.append(fu_buttons)
        if cur.complete:
            lines.append(f"Оценки за сегодня уже есть: {T.scores_line(cur.scores)}.")
        else:
            if fresh.connected and not fresh.has_today_sleep:
                lines.append("Garmin за эту ночь пока не передал сон. Напиши, сколько спал, и дай пять оценок от 0 до 10. "
                             "По порядку — физическая энергия, психологическая энергия, настроение, мотивация, рабочий стресс.")
                if fresh.last_complete_date:
                    lines.append(f"Последняя полная сводка Garmin — за {clock.human_date(fresh.last_complete_date, c.today)}.")
            elif fresh.connected and fresh.sleep_today and fresh.sleep_today.value is not None:
                h = (fresh.sleep_today.value / 3600).quantize(Decimal("0.1"))
                lines.append(f"Сон по Garmin: {T.num(h)} ч. {T.SURVEY_ASK}")
            else:
                lines.append("Напиши, сколько спал, и " + T.SURVEY_ASK[0].lower() + T.SURVEY_ASK[1:])
            await repo.set_state(s, "survey", {"date": c.today.isoformat()},
                                 expires_at=clock.at(c.today, time(23, 59)))
            row = [_btn("Оценить по очереди", "survey:step")]
            if fresh.connected:
                row.append(_btn("Обновить Garmin", "garmin:sync"))
            row.append(_btn("Позже", "survey:later"))
            buttons.append(row)

        # Недельный разбор по воскресеньям
        extra: list[Reply] = []
        if c.today.weekday() == 6:
            extra.append(await self.weekly(c))
        # Напоминание о замерах
        if c.today.weekday() in (0, 3):
            lines.append("Если удобно, взвесься натощак и напиши «вес …».")

        notices = await self._pending_notices(c)
        if notices:
            extra.append(notices)
        reply = Reply(" ".join(lines) if len(" ".join(lines)) < 600 else "\n".join(lines), buttons,
                      link=("survey", None, c.today), use_model=True,
                      facts={"date": c.today.isoformat(), "plan": plan.mode, "profile_name": name})
        reply.extra = extra
        reply = await self.finalize(c, reply)
        if c.today.weekday() == 6:
            await repo.remember_turn(s, "coach", extra[0].text, c.today)  # о недельном разборе могут спросить
        return reply

    async def _close_stale_commitments(self, c: Ctx) -> None:
        """Договорённости старше вчера без отчёта получают статус no_report."""
        await c.s.execute(
            update(Commitment)
            .where(Commitment.due_date < c.today - timedelta(days=1), Commitment.status.in_(("proposed", "agreed")))
            .values(status="no_report")
        )

    def garmin_ready(self, prefs: dict[str, Any]) -> bool:
        """Читать Garmin можно только после пояснения о данных и при включённом подключении."""
        return bool(self.garmin_sync is not None and prefs.get("garmin_enabled") and prefs.get("garmin_privacy_shown"))

    async def _garmin_refresh(self, force: bool) -> Any:
        if self.garmin_sync is None:
            return None
        try:
            return await self.garmin_sync.refresh_recent(days=3, force=force)
        except Exception:
            log.exception("garmin refresh failed")
            return None

    async def _pending_notices(self, c: Ctx) -> Reply | None:
        rows = list(
            (await c.s.execute(select(ServiceNotice).where(ServiceNotice.shown_at.is_(None)))).scalars()
        )
        if not rows:
            return None
        parts = []
        for n in rows:
            label = n.heading or "Сообщение сервиса Geekist"
            if n.action_required:
                label += " (требует действия)"
            quoted = "\n".join("> " + ln for ln in (n.text or "").splitlines())
            parts.append(f"{label}:\n{quoted}")
            n.shown_at = c.now
        return Reply("\n\n".join(parts))

    # ------------------------------------------------------------------ входящий текст

    async def handle_text(
        self, s: AsyncSession, text: str, now: datetime | None = None, reply_to: int | None = None, reply_text: str = ""
    ) -> Reply:
        c = await self.ctx(s, now)
        text = (text or "").strip()
        await repo.remember_turn(s, "user", text, c.today)
        return await self._remember(c, await self._route_text(c, text, reply_to, reply_text))

    async def _route_text(self, c: Ctx, text: str, reply_to: int | None, reply_text: str) -> Reply:
        if text in MENU:
            return await self.menu(c, text)
        if text.startswith("/"):
            return await self.command(c, text)
        intents = P.detect_intents(text)
        if "severe_symptom" in intents:
            await self.set_day_flags(c, severe=True)
            await self.save_plan(c, Decision("stop", ["сообщение о резком ухудшении"]), "самочувствие")
            await repo.clear_state(c.s, "survey")
            return await self.finalize(c, Reply(T.SEVERE))
        clarify = await repo.get_state(c.s, "clarify", c.now)
        if clarify and len(text.split()) <= 4 and (r := await self._answer_clarify(c, clarify, text)):
            return r
        if self._can_talk(c):
            link = await repo.get_link(c.s, reply_to) if reply_to else None
            survey = bool(await repo.get_state(c.s, "survey", c.now)) or (link is not None and link.entity == "survey")
            if not await self._plain_command(c, text, intents, survey):
                answer, c.limit_reached = await self._talk(c, text, reply_text)
                if answer is not None:
                    return answer
                c.model_down = True
        return await self._by_rules(c, text, intents, reply_to)

    async def _by_rules(self, c: Ctx, text: str, intents: list[str], reply_to: int | None = None) -> Reply:
        """Разбор без модели: короткие команды и запасной путь, когда модель недоступна."""
        s = c.s
        target = c.today
        link = None
        if reply_to:
            link = await repo.get_link(s, reply_to)
            if link is not None:
                target = link.local_date
        walk = P.parse_walk(text)
        rel = P.parse_relative_day(text)
        if (link is None and rel in (-1, -2) and "сегодня" not in text.lower()
                and not (walk is not None and walk.day_offset == rel)):
            # «вчера съел 2100 и 140 белка», «вчерашние оценки …» — запись на тот день
            target = c.today + timedelta(days=rel)

        survey = await repo.get_state(s, "survey", c.now)
        if reply_to and link is not None and link.entity == "survey" and survey is None:
            survey = {"date": target.isoformat(), "via_reply": True}

        acks: list[str] = []
        replan = False
        replan_reason = ""
        over: dict[str, Any] = {}
        minutes: int | None = None
        after: list[str] = []
        buttons: list[list[tuple[str, str]]] = []
        handled = False

        # 1) Оценки (пятёрка — только при открытом опросе или подписи; подписанные поля — всегда)
        sc = P.parse_scores(text, expecting=bool(survey))
        energy = P.parse_energy_update(text)
        sleep_h = P.parse_sleep_hours(text)
        if sc is not None and sc.filled():
            msg = await self._save_scores(c, target, sc.filled(), sleep_h, from_survey=bool(survey))
            acks.append(msg)
            handled = True
            if target == c.today:
                replan, replan_reason = True, replan_reason or "оценки"
                if survey and (await F.current_checkin(s, c.today)).complete:
                    await repo.clear_state(s, "survey")
        elif sleep_h is not None:
            await self._save_sleep(c, c.today if link is None else target, sleep_h)
            acks.append(f"Сон {T.num(sleep_h)} ч записал.")
            handled = True
            if link is None or target == c.today:
                replan, replan_reason = True, replan_reason or "сон"
        if energy is not None and not (sc and sc.physical is not None):
            await self._save_energy_update(c, energy)
            acks.append(f"Энергию обновил: {energy}/10.")
            handled, replan, replan_reason = True, True, replan_reason or "вечернее уточнение"

        # 2) Прогулка
        if walk is not None:
            acks.append(await self._report_walk(c, walk))
            handled = True

        # 3) Питание
        food = P.parse_food_total(text)
        if food is not None:
            after.append(await self._save_food_total(c, target, food, text))
            handled = True

        # 4) Измерения
        meas = P.parse_measurements(text)
        if meas:
            r = await self._save_measurements(c, target, meas)
            if isinstance(r, Reply):
                after.append(r.text)
                buttons += r.buttons
            else:
                after.append(r)
            handled = True

        # 5) Подходы
        sets = P.parse_sets(text)
        if sets:
            after.append(await self._save_sets(c, sets))
            handled = True

        # 6) Время на тренировку
        edit = E.Parsed(text=text)
        making = "workout_make" in intents
        if not sets and food is None and not {"gym_skip", "gym_done", "food_question"} & set(intents):
            edit = E.parse_edit(text, making=making)
        if (edit.ops or edit.unclear) and rel > 0 and "сегодня" not in text.lower():
            edit = E.Parsed(text=text)
            if not making:
                after.append("Правки вношу только в сегодняшнюю тренировку. Про завтра напиши завтра.")
                handled = True
        editing = bool(edit.ops or edit.unclear)
        dur = P.parse_available_minutes(edit.text)
        if dur is not None:
            minutes = dur
            handled, replan, replan_reason = True, True, replan_reason or f"есть {dur} минут"

        # 7) Намерения
        if "pain" in intents:
            over["pain"] = True
            await self.set_day_flags(c, pain=True)
            replan, replan_reason = True, replan_reason or "дискомфорт"
            handled = True
        if "no_energy" in intents and energy is None and not (sc and sc.physical is not None):
            over["physical"] = min((await F.current_checkin(s, c.today)).scores.get("physical", 3), 3)
            await self._save_energy_update(c, over["physical"])
            replan, replan_reason, handled = True, replan_reason or "нет сил", True
        if "gym_skip" in intents:
            over["skip_requested"] = True
            await self.set_day_flags(c, skip=True)
            replan, replan_reason, handled = True, replan_reason or "зал отменён", True
        go = "gym_go" in intents or editing
        if minutes is not None and not acks and not over and "gym_skip" not in intents:
            today_plan = await F.current_plan(s, c.today)  # зал уже решён — сразу показываем тренировку под новое время
            go = go or (today_plan is not None and today_plan.mode.startswith("gym") and bool(today_plan.payload.get("by_user")))
        if "workout_make" in intents:
            if rel > 0:
                after.append("Тренировку собираю в тот же день, по утренним оценкам. Напиши тогда «составь тренировку».")
                handled = True
            else:
                go = True  # «составь тренировку» — настоящий план с подходами, а не текст от модели
        done = "gym_done" in intents
        if go and "gym_skip" not in intents and (await self.day_flags(c)).get("skip"):
            # «Передумал, иду в зал» снимает утреннюю отмену
            await self.set_day_flags(c, skip=False)
        for it in intents:
            if it == "greeting" and (handled or replan or go or done or len(intents) > 1):
                continue
            if it == "gym_swap" and editing:
                continue  # уже ясно, что на что менять
            if it == "show_plan" and (go or set(intents) - {"show_plan", "greeting"}):
                continue
            if it == "garmin_save" and go:
                continue  # план ещё составляется ниже — под ним будет кнопка «Занести в Garmin»
            r = await self._simple_intent(c, it, text)
            if r is not None:
                if isinstance(r, Reply):
                    if not handled and not replan:
                        return await self.finalize(c, r)
                    after.append(r.text)
                    buttons += r.buttons
                else:
                    after.append(r)
                handled = True

        # Перепланирование (после «закончил» план дня не пересчитываем: ощущения идут в отчёт)
        plan_line = ""
        if E.told_yesterday(text) and not go and not done and E.yesterday_groups(
                [(t.role, t.text, 0) for t in await repo.recent_turns(s, 8)]):
            today_plan = await F.current_plan(s, c.today)
            if today_plan is not None and today_plan.mode.startswith("gym"):
                replan, replan_reason = True, replan_reason or "вчерашняя нагрузка"
            elif not replan:
                after.append("Учту вчерашнюю нагрузку, когда буду составлять тренировку.")
            handled = True
        if E.denies_yesterday(text):
            acks.append("Понял, вчерашнюю тренировку не учитываю.")
            today_plan = await F.current_plan(s, c.today)
            if today_plan is not None and today_plan.mode.startswith("gym"):
                replan, replan_reason = True, replan_reason or "вчерашней тренировки не было"
            handled = True
        if done and not go:
            replan = False
        if replan or go:
            r = await self._replan(c, reason=replan_reason if replan else "", go=go, edit=edit, making=making,
                                   minutes=minutes, over=over)
            if go and r.plan.mode.startswith("gym"):
                after.append(r.text)
                buttons = r.buttons + buttons
            elif go:
                plan_line = r.text
                buttons = r.buttons + buttons
            else:
                cur = await F.current_checkin(s, c.today)
                state = []
                if "physical" in cur.scores:
                    state.append(f"физическая энергия {cur.scores['physical']}/10")
                if cur.scores.get("work_stress", 0) >= 7:
                    state.append(f"стресс {cur.scores['work_stress']}/10")
                if over.get("skip_requested"):
                    plan_line = "Понял, зал сегодня отменяю. "
                elif state and not r.note and replan_reason in ("оценки", "вечернее уточнение"):
                    plan_line = "Сегодня " + ", ".join(state) + ". "
                prev, plan = r.prev, r.plan
                if prev is not None and plan is not prev and prev.mode != plan.mode and not over.get("skip_requested"):
                    plan_line += (f"План меняю: было «{T.MODE_TITLES.get(prev.mode, prev.mode)}», "
                                  f"теперь «{T.MODE_TITLES.get(plan.mode, plan.mode)}». ")
                if plan.mode.startswith("gym"):
                    plan_line += "".join(x + " " for x in (r.note, r.load) if x)
                plan_line += self.plan_text(c, plan)
                if replan_reason == "оценки":
                    plan_line += " " + self.nutrition_line(c) + " " + self.sleep_line(c)
                buttons = self.plan_buttons(c, plan) + buttons
        if done:
            r = await self._finish_session(c, text)
            after.append(r.text)
            buttons += r.buttons

        if not handled and not go and not done:
            return await self.fallback(c, text)

        body = _glue([*acks, plan_line, *after])
        if not body.strip():
            body = "Записал."
        return await self.finalize(
            c, Reply(body.strip(), buttons, link=("day", None, target), use_model=bool(plan_line),
                     facts={"date": c.today.isoformat()})
        )

    async def _replan(self, c: Ctx, *, reason: str = "", go: bool = False, edit: E.Parsed | None = None, making: bool = False,
                      minutes: int | None = None, over: dict[str, Any] | None = None) -> Replan:
        """Пересчитать день. go — владелец хочет в зал: в ответе сразу тренировка с его правками."""
        edit = edit or E.Parsed()
        editing = bool(edit.ops or edit.unclear)
        prev = await F.current_plan(c.s, c.today)
        old = prev.payload if prev is not None and prev.mode.startswith("gym") else {}
        recent = await self.recent_groups(c)
        fresh_load = recent != set(old.get("recent") or [])
        kinds = {o["op"] for o in edit.ops}
        fresh = "reset" in kinds or (making and "other" not in kinds)
        note = ""
        if (old and go and not reason and not fresh and edit.level is None and not fresh_load
                and (editing or old.get("by_user")) and not await self._gym_done_today(c)):
            plan, changed = prev, False  # зал уже решён — правим его, а не решаем заново
        else:
            # Вечером «сил нет» важнее утреннего решения идти в зал
            sticky = reason not in ("вечернее уточнение", "нет сил")
            dec, note = await self._decide(c, prev, go=go, level=edit.level, sticky=sticky, minutes=minutes, over=over)
            changed = prev is None or prev.mode != dec.mode or (prev.payload.get("minutes") != dec.minutes) \
                or bool(prev.payload.get("tentative")) != dec.tentative or minutes is not None or fresh \
                or (go and not old.get("by_user")) or (dec.mode.startswith("gym") and fresh_load)
            plan = await self.save_plan(
                c, dec, reason or ("правка владельца" if editing else "уточнение"), minutes, by_user=go,
                picked=GYM_MODES.get(edit.level or ""), fresh=fresh,
                keep_load=making and "reset" not in kinds and edit.level is None) if changed else prev
        load = E.recent_line(recent, (plan.payload.get("session") or {}).get("exercises", [])) if changed and recent else ""
        out = Replan(plan, prev, note, load if fresh_load else "")
        if not go:
            return out
        if not plan.mode.startswith("gym"):
            out.text, out.buttons = self.plan_text(c, plan), self.plan_buttons(c, plan)
            why = plan.payload.get("reasons") or []
            if plan.mode in ("walk", "rest") and why and not await self._gym_done_today(c):
                out.text = "Сегодня зал не советую: " + ", ".join(why) + ". " + out.text
            return out
        if editing:
            created = (making and fresh) or (not old and "focus" in kinds)
            r = await self._edit_session(c, plan, [o for o in edit.ops if o["op"] != "reset"],
                                         unclear=edit.unclear, note=note, show=changed, created=created)
        else:
            r = await self._start_session_plan(c, plan)
            back = "Вернул исходный вариант." if "reset" in kinds and not making else ""
            r.text = _glue([back, note, load, r.text])
        out.text, out.buttons = r.text, r.buttons
        return out

    async def _simple_intent(self, c: Ctx, intent: str, text: str) -> Reply | str | None:
        if intent == "food_question":
            return await self.food_answer(c)
        if intent == "sleep_question":
            return await self.sleep_answer(c)
        if intent == "show_plan":
            return await self.show_session(c)
        if intent == "wake_change":
            t = P.parse_clock_time(text)
            if t is None:
                return "Во сколько встаёшь? Напиши, например, «завтра встаю в 7»."
            day = c.today + timedelta(days=max(P.parse_relative_day(text), 0) or 1)
            return await self._set_wake(c, day, t)
        if intent == "pause":
            until = self._pause_until(c, text)
            await repo.set_pref(c.s, "pause_until", until.isoformat())
            resume = until + timedelta(days=1)
            return (f"Хорошо, первым не пишу до {clock.human_date(resume, c.today)} — тогда снова пришлю утренний брифинг. "
                    "Сам пиши в любое время; «снять паузу» — вернуть раньше.")
        if intent == "resume":
            await repo.set_pref(c.s, "pause_until", None)
            return "Паузу снял, утренний брифинг снова приходит."
        if intent == "week_report":
            return await self.weekly(c)
        if intent == "correct_last":
            return await self.correct_last(c)
        if intent == "export":
            return await self.export(c)
        if intent == "delete_data":
            r = await self._cb_delete(c, ["del", "ask"])
            r.text = ("Удалить весь журнал бота (оценки, питание, тренировки, метрики)? Профиль и настройки "
                      "останутся. Данные в Telegram и Garmin это не удаляет.")
            return r
        if intent == "charged":
            if c.now.hour < 15 and "заря" not in text.lower() and c.prefs.get("garmin_enabled") and self.garmin_sync:
                return await self.sync_now(c)  # утреннее «синхронизировал» — про сон, а не про вечернюю зарядку
            await repo.set_pref(c.s, "charged_on", c.today.isoformat())
            return "Отметил: часы и телефон заряжены, Garmin синхронизирован. Сегодня больше не напомню."
        if intent == "garmin_save":
            return await self.garmin_plan(c)
        if intent == "help":
            return T.HELP
        if intent == "gym_swap":
            return await self.swap_menu(c)
        if intent == "greeting":
            return await self.today_summary(c)
        return None

    async def _set_wake(self, c: Ctx, day: date, t: time) -> str:
        value = {"date": day.isoformat(), "time": T.hhmm(t)}
        await repo.set_pref(c.s, "wake_override", value)
        c.prefs["wake_override"] = value
        bed, wind = self.bedtime(c, day - timedelta(days=1))
        when = "завтра" if day == c.today + timedelta(days=1) else clock.human_date(day, c.today)
        return (f"Подъём {when} в {T.hhmm(t)} — разово. "
                f"Тогда в {T.hhmm(wind)} заканчивай дела, в {T.hhmm(bed)} отбой.")

    def _pause_until(self, c: Ctx, text: str) -> date:
        low = text.lower()
        names = {"понедельник": 0, "вторник": 1, "сред": 2, "четверг": 3, "пятниц": 4, "суббот": 5, "воскресень": 6}
        for k, wd in names.items():
            if k in low:
                delta = (wd - c.today.weekday()) % 7 or 7
                return c.today + timedelta(days=delta - 1)
        if "завтра" in low:
            return c.today + timedelta(days=1)
        return c.today

    # ------------------------------------------------------------------ сохранение данных

    async def _save_scores(self, c: Ctx, d: date, filled: dict[str, int], sleep: Decimal | None,
                           from_survey: bool) -> str:
        existing = await F.morning_checkin_row(c.s, d)
        if existing is None:
            c.s.add(Checkin(local_date=d, kind="morning", sleep_hours=sleep, **filled))
            await c.s.flush()
            if len(filled) == 5 and d == c.today:
                return ""  # ответ даст пересчёт плана
            when = "" if d == c.today else f" за {clock.human_date(d, c.today)}"
            return "Записал" + when + ": " + T.scores_line(filled) + "."
        # Исправление: новая версия, остальные поля сохраняются
        data = {k: getattr(existing, k) for k in F.SCORE_FIELDS}
        data.update(filled)
        existing.superseded = True
        c.s.add(Checkin(local_date=d, kind="morning", supersedes_id=existing.id,
                        sleep_hours=sleep if sleep is not None else existing.sleep_hours, **data))
        await c.s.flush()
        when = "" if d == c.today else f" за {clock.human_date(d, c.today)}"
        return "Исправил" + when + ": " + T.scores_line(filled) + ". Остальное без изменений."

    async def _save_sleep(self, c: Ctx, d: date, hours: Decimal) -> None:
        existing = await F.morning_checkin_row(c.s, d)
        if existing is None:
            c.s.add(Checkin(local_date=d, kind="morning", sleep_hours=hours))
        elif existing.sleep_hours is None:
            existing.sleep_hours = hours
        elif existing.sleep_hours != hours:
            # исправление — новая версия, оценки сохраняются
            existing.superseded = True
            c.s.add(Checkin(local_date=d, kind="morning", supersedes_id=existing.id, sleep_hours=hours,
                            **{k: getattr(existing, k) for k in F.SCORE_FIELDS}))
        await c.s.flush()

    async def _save_energy_update(self, c: Ctx, value: int) -> None:
        c.s.add(Checkin(local_date=c.today, kind="update", physical=value))
        await c.s.flush()

    async def _report_walk(self, c: Ctx, w: Any) -> str:
        d = c.today + timedelta(days=w.day_offset)
        mins = f" {w.minutes} минут" if w.minutes else ""
        cm = (
            await c.s.execute(
                select(Commitment)
                .where(Commitment.due_date == d, Commitment.kind == "walk",
                       Commitment.status.in_(("proposed", "agreed", "no_report")))
                .order_by(desc(Commitment.id)).limit(1)
            )
        ).scalar_one_or_none()
        report = f"гулял{mins}".strip()
        if cm is not None:
            cm.status = "done"
            cm.report = report
        else:
            c.s.add(Commitment(due_date=d, kind="walk", text=f"прогулка{mins}", status="done", report=report))
        when = "за вчера" if w.day_offset == -1 else ("сегодня" if w.day_offset == 0 else f"за {clock.human_date(d, c.today)}")
        return f"Прогулку {when} отметил."

    async def _save_food_total(self, c: Ctx, d: date, food: Any, text: str = "") -> str:
        """Числа о еде без модели: обычно это итог за день, но «прибавь» и число меньше уже записанного — добавка."""
        eaten = (await self._day_total(c, d)).eaten
        smaller = food.kcal is not None and eaten.kcal is not None and food.kcal < eaten.kcal
        adding = ADD_FOOD_RE.search(text) is not None
        if not TOTAL_FOOD_RE.search(text) and (adding or smaller):
            line = f"{await self._add_food(c, d, '', food.kcal, food.protein_g, approx=False)} {await self._day_line(c, d)}"
            return line if adding else (f"{line} Прибавил, потому что раньше было больше. Если это итог за весь день, "
                                        f"напиши «итого {food_words(food.kcal, food.protein_g)}».")
        await self._replace_food_total(c, d, food)
        if d != c.today:
            return f"Записал итог за {clock.human_date(d, c.today)}: {food_words(food.kcal, food.protein_g)}."
        eaten = (await self._day_total(c, d)).eaten
        return f"Записал итог на {T.hhmm(c.now.time())}. " + N.describe_remaining(self.target_macros(c), eaten)

    async def _replace_food_total(self, c: Ctx, d: date, food: Any) -> None:
        """Новый итог заменяет прежний и включает всё, что записано раньше. Не названное (только белок) сохраняем."""
        eaten = (await self._day_total(c, d)).eaten
        await c.s.execute(update(FoodSnapshot).where(FoodSnapshot.local_date == d, FoodSnapshot.superseded.is_(False))
                          .values(superseded=True))
        await c.s.execute(update(FoodEntry).where(FoodEntry.local_date == d, FoodEntry.deleted.is_(False))
                          .values(included_in_snapshot=True))
        c.s.add(FoodSnapshot(local_date=d, as_of=c.now, kcal=food.kcal if food.kcal is not None else eaten.kcal,
                             protein_g=food.protein_g if food.protein_g is not None else eaten.protein_g,
                             fat_g=food.fat_g, carbs_g=food.carbs_g, source="text"))
        await c.s.flush()

    async def _add_food(self, c: Ctx, d: date, name: str, kcal: Decimal | None, protein: Decimal | None, *,
                        approx: bool) -> str:
        name = " ".join(name.split())[:120]
        c.s.add(FoodEntry(local_date=d, name=name, kcal=kcal, protein_g=protein, included_in_snapshot=False,
                          accuracy="estimate" if approx else "exact", eaten_at=c.now if d == c.today else None))
        await c.s.flush()
        when = "" if d == c.today else f" за {clock.human_date(d, c.today)}"
        return f"Записал{when}: " + (f"{name} — " if name else "") + food_words(kcal, protein, approx) + "."

    async def _day_line(self, c: Ctx, d: date) -> str:
        """Сколько набралось за день и что осталось."""
        eaten = (await self._day_total(c, d)).eaten
        if eaten.kcal is None and eaten.protein_g is None:
            return f"За {clock.human_date(d, c.today)} по еде больше ничего не записано."
        line = f"Всего за {clock.human_date(d, c.today)}: {food_words(eaten.kcal, eaten.protein_g)}."
        return line + (" " + N.describe_remaining(self.target_macros(c), eaten) if d == c.today else "")

    async def _day_total(self, c: Ctx, d: date) -> N.DayTotal:
        snaps, entries = await F.food_today(c.s, d)
        snap_in = N.latest_snapshot([
            N.SnapshotIn(x.id, x.as_of, N.Macros(x.kcal, x.protein_g, x.fat_g, x.carbs_g)) for x in snaps
        ])
        ent_in = [
            N.EntryIn(e.id, e.eaten_at or e.created_at, N.Macros(e.kcal, e.protein_g, e.fat_g, e.carbs_g),
                      e.included_in_snapshot, e.accuracy, e.kcal_low, e.kcal_high)
            for e in entries
        ]
        return N.day_total(snap_in, ent_in)

    async def _save_measurements(self, c: Ctx, d: date, items: list[Any]) -> str | Reply:
        out = []
        ask: Reply | None = None
        for m in items:
            if isinstance(m, P.Ambiguous):
                if ask is None:
                    await repo.set_state(c.s, "clarify", {"kind": "number", "value": str(m.value), "date": d.isoformat()},
                                         expires_at=c.now + timedelta(hours=2))
                    ask = Reply(f"{T.num(m.value)} — это вес тела или вес снаряда?",
                                [[_btn("Вес тела", "clar:weight"), _btn("Вес снаряда", "clar:gym"),
                                  _btn("Ни то ни другое", "clar:none")]])
                continue
            c.s.add(Measurement(kind=m.kind, value=m.value, unit=m.unit, local_date=d))
            label = "Вес" if m.kind == "weight" else "Талия"
            unit = "кг" if m.unit == "kg" else "см"
            out.append(f"{label} {T.num(m.value)} {unit} — записал на {clock.human_date(d, c.today)}.")
        await c.s.flush()
        if ask is not None:
            ask.text = " ".join(out + [ask.text])
            return ask
        return " ".join(out)

    async def _answer_clarify(self, c: Ctx, st: dict[str, Any], text: str) -> Reply | None:
        import re as _re

        low = text.lower().strip()
        if _re.search(r"снаряд|штанг|гантел|гриф|блин", low):
            return await self._resolve_clarify(c, st, "gym")
        if _re.search(r"\bтел[оау]?\b|\bсвой\b|\bмой\b", low) or low in ("вес", "вес тела"):
            return await self._resolve_clarify(c, st, "weight")
        return None

    async def _resolve_clarify(self, c: Ctx, st: dict[str, Any], choice: str) -> Reply:
        await repo.clear_state(c.s, "clarify")
        value = Decimal(st["value"])
        d = date.fromisoformat(st["date"])
        if choice == "weight":
            c.s.add(Measurement(kind="weight", value=value, unit="kg", local_date=d))
            return await self.finalize(c, Reply(f"Вес {T.num(value)} кг записал."))
        if choice == "gym":
            sess = await F.active_session(c.s, c.today)
            if sess is None:
                return await self.finalize(c, Reply(f"Запомню {T.num(value)} кг, когда напишешь упражнение и повторы, "
                                                    "например «жим 60×8»."))
            return await self.finalize(c, Reply(f"Для какого упражнения {T.num(value)} кг и сколько повторов? "
                                                "Например «жим 60×8»."))
        return await self.finalize(c, Reply("Понял, не записываю."))

    # ------------------------------------------------------------------ зал

    async def _start_session_plan(self, c: Ctx, plan: DailyPlan) -> Reply:
        sp = plan.payload.get("session") or {}
        if not plan.payload.get("by_user"):
            plan.payload = {**plan.payload, "by_user": True}  # раз открыл тренировку, решение за владельцем
        sess = await F.active_session(c.s, c.today)
        if sess is None:
            sess = TrainingSession(local_date=c.today, plan_id=plan.id, status="planned",
                                   template=str(c.profile.get("training_template") or "full_body"), planned=sp)
            c.s.add(sess)
        else:
            sess.planned = sp
            sess.plan_id = plan.id
        await c.s.flush()
        gym = [x for x in await F.open_commitments(c.s, c.today) if x.kind == "gym"]
        for cm in gym:
            cm.status = "agreed"
        if not gym and not await self._gym_done_today(c):  # зал вне графика: теперь это договорённость
            c.s.add(Commitment(due_date=c.today, kind="gym", text=self._commitment_text(c, plan), status="agreed", plan_id=plan.id))
        text = self._render_planned(sp)
        weights = []
        for key in sp.get("exercises", []):
            ex = TR.CATALOG.get(key)
            if ex is None:
                continue
            w = await F.last_working_weight(c.s, ex.name)
            if w is not None:
                weights.append(f"{ex.name} — {T.num(w)} кг")
        if weights:
            text += "\nПоследний подтверждённый рабочий вес: " + "; ".join(weights) + "."
        else:
            text += "\nВес подбирай по усилию."
        buttons = [[_btn("Начал", "gym:start"), _btn("Заменить упражнение", "gym:swap"), _btn("Закончить", "gym:finish")]]
        buttons += self._garmin_rows(c)
        return Reply(text, buttons, link=("session", sess.id, c.today))

    async def _edit_session(self, c: Ctx, plan: DailyPlan, ops: list[dict[str, Any]], *, unclear: list[str] | None = None,
                            note: str = "", show: bool = False, created: bool = False) -> Reply:
        """Применить правки владельца к занятию: план дня и начатая сессия меняются вместе.
        created — тренировка новая: шаблона под ней владелец не видел, поэтому «добавил/убрал» не пишем."""
        sess = await F.active_session(c.s, c.today)
        going = not show and sess is not None and sess.status == "active" and bool((sess.planned or {}).get("exercises"))
        base = dict(sess.planned if going else plan.payload.get("session") or {})
        lim = await self._limits(c)
        missing: list[str] = []
        if unclear:
            more, missing = await self._ops_by_model(c, unclear, base)
            ops = ops + more
        out = E.apply_ops(base, ops, lim)
        doubt = E.doubt(base, out.session, lim, plan.payload.get("minutes_available") or plan.payload.get("minutes"))
        if note and "колено" not in doubt:
            doubt = ""  # одного сомнения достаточно
        what = E.focus_line(ops, out.session) if created else E.describe_change(base, out.session)
        parts = [note, what, doubt, *out.notes]
        rows: list[list[tuple[str, str]]] = []
        for x in missing:
            parts.append(f"Не нашёл в моём наборе: «{x}». Напиши другое упражнение или мышцу, например «добавь спину».")
        for key, src in out.ask_force:
            name = TR.CATALOG[key].name
            parts.append(f"«{name[:1].upper()}{name[1:]}» у тебя в исключённых. Всё равно поставить?")
            rows.append([_btn("Всё равно поставить", f"pedit:swap:{src}:{key}" if src else f"pedit:add:{key}"),
                         _btn("Не надо", "pedit:no")])
        if out.ask_remove:
            parts.append("Что именно убрать?")
            rows += [[_btn(TR.CATALOG[k].name, f"pedit:rm:{k}")] for k in dict.fromkeys(out.ask_remove)]
        head = " ".join(x for x in parts if x)
        if not out.ops and not show:
            return Reply(head or "В плане ничего не изменилось.", rows)
        plan.payload = {**plan.payload, "session": out.session, "by_user": True,
                        "edits": [*(plan.payload.get("edits") or []), *out.ops]}
        r = await self._start_session_plan(c, plan)
        return Reply(f"{head}\n\n{r.text}" if head else r.text, rows + r.buttons, link=r.link)

    async def _ops_by_model(self, c: Ctx, unclear: list[str], session: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
        """Название упражнения не узнали: просим модель найти его в каталоге. Состав решает всё равно код."""
        if c.prefs.get("model_enabled") and self.provider_factory is not None:
            try:
                data = await self.provider_factory(c.prefs).extract(
                    text="; ".join(unclear),
                    context={"сейчас в плане": {k: TR.CATALOG[k].name for k in session.get("exercises", []) if k in TR.CATALOG},
                             "каталог": {k: e.name for k, e in TR.CATALOG.items()}},
                    schema=E.extract_schema(), schema_name="plan_edit",
                )
                if data:
                    ops, missing = E.ops_from_model(data)
                    if ops or missing:
                        return ops, missing
            except Exception:  # модель никогда не ломает ответ
                log.exception("model plan edit failed")
        return [], [re.sub(r"^(?:добавь|убери|замени)\w*\s+", "", x) for x in unclear]

    def _render_planned(self, sp: dict[str, Any]) -> str:
        exercises = [TR.CATALOG[k] for k in sp.get("exercises", []) if k in TR.CATALOG]
        plan = TR.SessionPlan(
            minutes=int(sp.get("minutes") or 30), warmup=sp.get("warmup", "5 минут лёгкого велосипеда"),
            exercises=exercises,
            rx=TR.Prescription(int(sp.get("sets", 2)), str(sp.get("reps", "8–10")), int(sp.get("rest_s", 90)),
                               int(sp.get("rir", 3))),
            stop_rule=sp.get("stop_rule", ""),
            notes=list(sp.get("notes", [])),
        )
        return TR.render_session(plan, sp.get("per"))

    async def swap_menu(self, c: Ctx) -> Reply:
        sess = await F.active_session(c.s, c.today)
        if sess is None or not sess.planned.get("exercises"):
            return Reply("Сейчас нет активного плана зала. Напиши «иду в зал».")
        rows = [[_btn(TR.CATALOG[k].name, f"swap:{k}")] for k in sess.planned["exercises"] if k in TR.CATALOG]
        return Reply("Что заменить?", rows)

    async def _save_sets(self, c: Ctx, sets: list[Any]) -> str:
        sess = await F.active_session(c.s, c.today)
        if sess is None:
            plan = await F.current_plan(c.s, c.today)
            sess = TrainingSession(local_date=c.today, plan_id=plan.id if plan else None, status="active",
                                   started_at=c.now)
            c.s.add(sess)
            await c.s.flush()
        elif sess.status == "planned":
            sess.status, sess.started_at = "active", c.now
        last_name = None
        pos = (await c.s.execute(select(ExerciseSet).where(ExerciseSet.session_id == sess.id))).scalars().all()
        n = len(pos)
        if pos:
            last_name = pos[-1].exercise
        count = 0
        parts: list[str] = []
        for st in sets:
            name = st.exercise or last_name or "упражнение"
            last_name = name
            k = max(1, st.count)
            for _ in range(k):
                n += 1
                count += 1
                c.s.add(ExerciseSet(session_id=sess.id, exercise=name, weight_kg=st.weight_kg, reps=st.reps, position=n))
            w = f"{T.num(st.weight_kg)}×" if st.weight_kg is not None else ""
            parts.append(f"{name} {w}{st.reps}" + (f" ({k} {T.plural(k, 'подход', 'подхода', 'подходов')})" if k > 1 else ""))
        return f"Записал {count} {T.plural(count, 'подход', 'подхода', 'подходов')}: {'; '.join(parts)}."

    async def _finish_session(self, c: Ctx, text: str) -> Reply:
        sess = await F.active_session(c.s, c.today)
        if sess is None and await self._gym_done_today(c):
            return Reply("Тренировку сегодня уже отметил. Если хочешь что-то поправить — «исправь последнее».")
        if sess is None:
            plan = await F.current_plan(c.s, c.today)
            sess = TrainingSession(local_date=c.today, plan_id=plan.id if plan else None, status="active")
            c.s.add(sess)
            await c.s.flush()
        sess.status, sess.finished_at = "done", c.now
        sess.report = text[:500]
        low = text.lower()
        if "тяжел" in low or "тяжёл" in low:
            sess.rpe = 8
        for cm in await F.open_commitments(c.s, c.today):
            if cm.kind == "gym":
                cm.status = "done"
                cm.report = text[:200]
        cands = await self._activity_candidates(c, "gym", sess)
        msg = "Тренировку отметил."
        if "тяжел" in low or "тяжёл" in low:
            msg += " Раз было тяжело, рабочие веса пока не повышаем — в следующий раз тот же вес и запас повторов."
        buttons: list[list[tuple[str, str]]] = []
        if len(cands) == 1:
            await self._link_activity(c, sess, cands[0].garmin_id)
            msg += " Нашёл её в Garmin и связал."
        elif len(cands) > 1:
            msg += " В Garmin несколько похожих записей — какая твоя?"
            buttons = [[_btn(f"{a.activity_type} {clock.to_local(a.start_at).strftime('%H:%M')}", f"act:{sess.id}:{a.garmin_id}")]
                       for a in cands[:4]]
        else:
            msg += " Записи в Garmin пока нет — сохранил твой отчёт, свяжу, когда появится."
        return Reply(msg, buttons)

    async def _activity_candidates(self, c: Ctx, kind: str, sess: TrainingSession) -> list[Any]:
        from app.training import matching as M

        rows = (
            await c.s.execute(
                select(GarminActivity).where(GarminActivity.local_date == c.today, GarminActivity.linked.is_(False))
            )
        ).scalars().all()
        acts = [M.ActivityIn(r.garmin_id, r.activity_type, r.start_at, r.duration_s, r.linked) for r in rows if r.start_at]
        rep = M.ReportIn(kind=kind, reported_at=c.now, local_date=c.today, duration_min=None)
        return M.candidate_activities(rep, acts, clock.TZ)

    async def _link_activity(self, c: Ctx, sess: TrainingSession, garmin_id: str) -> None:
        sess.garmin_activity_id = garmin_id
        act = await c.s.get(GarminActivity, garmin_id)
        if act is not None:
            act.linked = True

    async def link_pending_activities(self, s: AsyncSession, now: datetime | None = None) -> int:
        """После синхронизации: связать ручные отчёты с появившимися записями Garmin (без дублей)."""
        c = await self.ctx(s, now)
        n = 0
        rows = (
            await s.execute(
                select(TrainingSession).where(
                    TrainingSession.status == "done", TrainingSession.garmin_activity_id.is_(None),
                    TrainingSession.local_date >= c.today - timedelta(days=2),
                )
            )
        ).scalars().all()
        for sess in rows:
            cc = Ctx(s, sess.finished_at or c.now, sess.local_date, c.prefs, c.profile)
            cands = await self._activity_candidates(cc, "gym", sess)
            if len(cands) == 1:
                await self._link_activity(cc, sess, cands[0].garmin_id)
                n += 1
        # прогулки, отмеченные вручную, — связываем, чтобы синхронизация не создала вторую
        walks = (
            await s.execute(
                select(Commitment).where(Commitment.kind == "walk", Commitment.status == "done",
                                         Commitment.garmin_activity_id.is_(None),
                                         Commitment.due_date >= c.today - timedelta(days=2))
            )
        ).scalars().all()
        for w in walks:
            act = (
                await s.execute(
                    select(GarminActivity).where(GarminActivity.local_date == w.due_date, GarminActivity.linked.is_(False),
                                                 GarminActivity.activity_type.ilike("%walk%")).limit(1)
                )
            ).scalar_one_or_none()
            if act is not None:
                act.linked = True
                w.garmin_activity_id = act.garmin_id
                n += 1
        return n

    # ------------------------------------------------------------------ ответы на вопросы

    async def show_session(self, c: Ctx) -> Reply | None:
        """Сегодняшняя тренировка списком. Если зала сегодня нет — отвечает обычный разговор."""
        sess = await F.active_session(c.s, c.today)
        plan = await F.current_plan(c.s, c.today)
        if plan is None or not plan.mode.startswith("gym"):
            return None
        sp = (sess.planned if sess is not None else None) or plan.payload.get("session") or {}
        return Reply(self._render_planned(sp), self.plan_buttons(c, plan)) if sp.get("exercises") else None

    async def day_facts(self, c: Ctx) -> dict[str, Any]:
        """Что бот знает о сегодняшнем состоянии: без этого модель отвечала «данных не вижу»."""
        out: dict[str, Any] = {}
        cur = await F.current_checkin(c.s, c.today)
        if cur.scores:
            out["оценки_сегодня"] = T.scores_line(cur.scores)
        if nights := await F.recent_sleep_hours(c.s, c.today, 3):
            out["сон"] = [f"{clock.human_date(d, c.today)}: {T.num(h)} ч" for d, h in nights]
        if c.prefs.get("garmin_enabled"):
            for metric, label, unit in (("resting_hr", "пульс_покоя", ""), ("hrv_last_night", "hrv_ночью", " мс"),
                                        ("steps", "шаги", "")):
                m = await F.latest_metric(c.s, metric, c.today)
                if m is not None and m.value is not None:
                    out[label] = f"{T.num(m.value)}{unit}, {clock.human_date(m.metric_date, c.today)}"
        return out

    async def food_answer(self, c: Ctx) -> Reply:
        total = await self._day_total(c, c.today)
        target = self.target_macros(c)
        if total.basis == "none":
            line = (f"Сколько уже набралось за сегодня? Цель — {T.num(target.kcal)} ккал и "
                    f"{T.num(target.protein_g)} г белка. Напиши итог, например «пока 1450 и 95 белка», — посчитаю остаток.")
        else:
            line = N.describe_remaining(target, total.eaten)
        ideas = list(c.profile.get("meal_ideas") or [])
        if ideas:
            line += " Вариант: " + ideas[(c.today.toordinal() * 3 + c.now.hour // 4) % len(ideas)] + "."
        return Reply(line, use_model=True, facts={"remaining": str(N.remaining(target, total.eaten)), "ideas": ideas})

    async def sleep_answer(self, c: Ctx) -> Reply:
        bed, wind = self.bedtime(c, c.today)
        wake = self.wake_time(c, c.today + timedelta(days=1))
        nights = await F.recent_sleep_hours(c.s, c.today, 3)
        text = f"Подъём в {T.hhmm(wake)}, поэтому в {T.hhmm(wind)} заканчивай дела, в {T.hhmm(bed)} отбой."
        if nights:
            parts = [f"{clock.human_date(d, c.today)} {T.num(h)} ч" for d, h in nights]
            text += " Последние ночи: " + ", ".join(parts) + "."
            short = [h for _, h in nights if h < 7]
            if len(short) >= 2:
                text += " Пару ночей сна мало — сегодня лучше не сдвигать отбой."
        return Reply(text, use_model=True)

    async def fallback(self, c: Ctx, text: str) -> Reply:
        """Правила не поняли реплику: последняя попытка — модель, иначе подсказка по командам."""
        if self._can_talk(c) and not c.model_down:
            answer, c.limit_reached = await self._talk(c, text)
            if answer is not None:
                return answer
        elif PAST_WORKOUT_RE.search(text) and self.garmin_ready(c.prefs) and not c.model_down:
            await self._garmin_refresh(force=False)
        if LAST_WORKOUT_RE.search(text):
            return Reply(W.answer(await W.history(c.s, c.today)))
        if c.limit_reached:
            return Reply(T.MODEL_LIMIT)
        # справку в историю не пишем: в разговоре она только мешает
        return Reply("Не уверен, что понял. " + T.NO_MODEL_MODE + "\n\n" + T.HELP, remembered=True)

    async def photo(self, s: AsyncSession, image: bytes, caption: str = "", mime: str = "image/jpeg",
                    now: datetime | None = None) -> Reply:
        """Фото: модель описывает, что видит, и оценивает еду. Фото не сохраняется, в дневник ничего
        не пишется. По просьбе в подписи («не записывай») реплики не попадают и в историю диалога."""
        c = await self.ctx(s, now)
        caption = (caption or "").strip()
        keep = not NO_MEMORY_RE.search(caption)
        if keep:
            await repo.remember_turn(s, "user", ("[фото] " + caption).strip(), c.today)
        if not c.prefs.get("model_enabled") or self.provider_factory is None:
            return Reply(T.PHOTO_NO_MODEL)
        total = await self._day_total(c, c.today)
        target = self.target_macros(c)
        facts: dict[str, Any] = {"target": {"kcal": target.kcal, "protein_g": target.protein_g}}
        if total.basis != "none":
            facts["eaten_today"] = {"kcal": total.eaten.kcal, "protein_g": total.eaten.protein_g}
        answer: str | None = None
        try:
            provider = self.provider_factory(c.prefs)
            answer = await provider.describe_photo(
                instructions=str(c.profile.get("coach_instructions") or ""),
                image=image, mime=mime, caption=caption, facts=facts,
                history=(await self._history(c, 10))[:-1] if keep else [],  # последняя реплика — сама подпись
            )
        except Exception:  # модель никогда не ломает ответ
            log.exception("model photo failed")
        if not answer:
            return await self._remember(c, Reply(T.PHOTO_FAILED)) if keep else Reply(T.PHOTO_FAILED)
        if keep:
            await repo.remember_turn(s, "coach", answer, c.today)
        return Reply(answer)

    # ------------------------------------------------------------------ меню и команды

    async def menu(self, c: Ctx, item: str) -> Reply:
        if item == "Сегодня":
            r = await self.today_summary(c)
        elif item == "Зал":
            r = await self.gym_menu(c)
        elif item == "Питание":
            r = await self.food_answer(c)
            r.use_model = False
        elif item == "Сон":
            r = await self.sleep_answer(c)
            r.use_model = False
        elif item == "Прогресс":
            r = await self.progress(c)
        else:
            r = await self.settings_view(c)
        return await self.finalize(c, r)

    async def gym_menu(self, c: Ctx) -> Reply:
        """Кнопка «Зал» всегда открывает тренировку, даже если по графику его сегодня нет."""
        sess = await F.active_session(c.s, c.today)
        if sess is not None and (sess.planned or {}).get("exercises"):
            return Reply(self._render_planned(sess.planned),
                         [[_btn("Начал", "gym:start"), _btn("Заменить упражнение", "gym:swap"), _btn("Закончить", "gym:finish")]]
                         + self._garmin_rows(c))
        plan = await F.current_plan(c.s, c.today)
        flags = await self.day_flags(c)
        if plan is not None and (flags.get("skip") or flags.get("severe") or await self._gym_done_today(c)):
            return Reply(self.plan_text(c, plan), self.plan_buttons(c, plan))
        off = not self.training_day(c) and not (plan is not None and plan.payload.get("by_user"))
        r = await self._replan(c, go=True)
        if off and r.plan.mode.startswith("gym"):
            for cm in await F.open_commitments(c.s, c.today):
                if cm.kind == "gym":  # открыть тренировку — ещё не обещание: завтра про неё не спрашиваем
                    cm.status, cm.report = "cancelled", "вне графика, только открыл"
            r.text = "По графику сегодня без зала, но вот тренировка, если пойдёшь.\n\n" + r.text
        return Reply(r.text, r.buttons)

    async def today_summary(self, c: Ctx) -> Reply:
        cur = await F.current_checkin(c.s, c.today)
        plan = await F.current_plan(c.s, c.today)
        lines = []
        if cur.scores:
            lines.append("Оценки: " + T.scores_line(cur.scores) + ".")
        else:
            lines.append("Оценок за сегодня нет. " + T.SURVEY_ASK)
            await repo.set_state(c.s, "survey", {"date": c.today.isoformat()}, expires_at=clock.at(c.today, time(23, 59)))
        if cur.sleep_hours is not None:
            lines.append(f"Сон: {T.num(cur.sleep_hours)} ч (со слов).")
        fresh = await F.garmin_freshness(c.s, c.today, bool(c.prefs.get("garmin_enabled")))
        if fresh.connected:
            if fresh.has_today_sleep and fresh.sleep_today:
                lines.append(f"Сон по Garmin: {T.num((fresh.sleep_today.value / 3600).quantize(Decimal('0.1')))} ч.")
            elif fresh.last_complete_date:
                lines.append(f"Garmin: последняя полная сводка за {clock.human_date(fresh.last_complete_date, c.today)}.")
        if plan:
            lines.append(self.plan_text(c, plan))
        for cm in await F.open_commitments(c.s, c.today):
            if plan is not None and cm.plan_id == plan.id:
                continue  # это и есть план дня — не повторяем
            lines.append(f"Задача: {cm.text}.")
        lines.append(self.sleep_line(c))
        buttons = self.plan_buttons(c, plan) if plan else []
        if not cur.complete:
            row = [_btn("Оценить по очереди", "survey:step")]
            if fresh.connected:
                row.append(_btn("Обновить Garmin", "garmin:sync"))
            buttons = [row] + buttons
        return Reply("\n".join(lines), buttons, link=("survey", None, c.today))

    async def progress(self, c: Ctx) -> Reply:
        start = c.today - timedelta(days=28)
        weights = await F.measurements(c.s, "weight", start, c.today)
        waists = await F.measurements(c.s, "waist", start - timedelta(days=60), c.today)
        lines = []
        if weights:
            last = weights[-1]
            lines.append(f"Вес: последний {T.num(last.value)} кг ({clock.human_date(last.local_date, c.today)}), "
                         f"замеров за 4 недели: {len(weights)}.")
        else:
            lines.append("Замеров веса за 4 недели нет.")
        if waists:
            lines.append(f"Талия: {T.num(waists[-1].value)} см ({clock.human_date(waists[-1].local_date, c.today)}).")
        lines.append("Для недельного разбора напиши «отчёт за неделю». Запиши замер: «вес 85,6», «талия 92».")
        return Reply("\n".join(lines), [[_btn("Отчёт за неделю", "rep:week")]])

    async def weekly(self, c: Ctx) -> Reply:
        from app.reports import weekly as W

        (p_start, p_end), (q_start, q_end) = W.week_bounds(c.today)
        daily: dict[str, dict[date, Decimal | None]] = {}
        for m in ("sleep_seconds", "hrv_last_night", "resting_hr", "body_battery_morning", "steps"):
            series = await F.daily_series(c.s, m, q_start, p_end)
            if m == "sleep_seconds":
                series = {d: (v / 3600).quantize(Decimal("0.1")) if v is not None else None for d, v in series.items()}
            daily[m] = series
        rows = (
            await c.s.execute(
                select(Checkin).where(Checkin.local_date >= q_start, Checkin.local_date <= p_end,
                                      Checkin.superseded.is_(False), Checkin.kind == "morning")
            )
        ).scalars().all()
        daily["physical"] = {r.local_date: Decimal(r.physical) for r in rows if r.physical is not None}
        daily["work_stress"] = {r.local_date: Decimal(r.work_stress) for r in rows if r.work_stress is not None}
        manual_sleep = {r.local_date: r.sleep_hours for r in rows if r.sleep_hours is not None}
        for d, v in manual_sleep.items():
            if daily["sleep_seconds"].get(d) is None:
                daily["sleep_seconds"][d] = v
        weights = [(m.local_date, m.value) for m in await F.measurements(c.s, "weight", q_start, p_end)]
        waists = [(m.local_date, m.value) for m in await F.measurements(c.s, "waist", c.today - timedelta(days=120), p_end)]
        cms = (
            await c.s.execute(select(Commitment).where(Commitment.due_date >= p_start, Commitment.due_date <= p_end))
        ).scalars().all()
        items = [(x.due_date, x.kind, x.status) for x in cms]
        # Тренировки, записанные без договорённости (подходы, «закончил»), тоже идут в зачёт
        gym_days = {x.due_date for x in cms if x.kind == "gym" and x.status in ("done", "partial")}
        sessions = (
            await c.s.execute(select(TrainingSession.local_date).where(
                TrainingSession.local_date >= p_start, TrainingSession.local_date <= p_end,
                TrainingSession.status == "done"))
        ).scalars().all()
        for d in sorted(set(sessions) - gym_days):
            items.append((d, "gym", "done"))
        report = W.build_weekly(c.today, daily, weights, waists, items)
        labels = dict(T.METRIC_LABELS)
        labels["sleep_seconds"] = "Сон, ч"
        text = W.render_weekly(report, labels)
        change = self._weekly_change(report, c)
        return Reply(text + "\n\nНа следующую неделю: " + change, use_model=False)

    def _weekly_change(self, r: Any, c: Ctx | None = None) -> str:
        t = r.training
        n = len((c.profile.get("training_days") if c else None) or []) or 3
        sleep = next((m for m in r.metrics if m.metric == "sleep_seconds"), None)
        if sleep is not None and sleep.mean is not None and sleep.mean < Decimal("7"):
            return "держать отбой по плану минимум 5 вечеров из 7."
        if t.planned and t.done < t.planned:
            return (f"оставить {n} {T.plural(n, 'зал', 'зала', 'залов')} в неделю, но разрешить короткую версию "
                    "на 30 минут, чтобы не пропускать.")
        return "нагрузку оставляем прежней."

    async def settings_view(self, c: Ctx) -> Reply:
        p = c.prefs
        rem = p.get("reminders") or {}
        delivery = {"off": "выключена", "log": "тестовый режим (только журнал)", "on": "включена"}.get(p.get("delivery_mode"), "?")
        lines = [
            f"Часовой пояс: {clock.TZ.key}. Тихие часы: 23:30–09:00 (только для моих инициатив).",
            f"Рассылка: {delivery}.",
        ]
        names = {"sync": "Доброе утро и синхронизация сна", "briefing": "Утренний брифинг", "charge": "Зарядка и синхронизация", "nudge": "Повтор опроса",
                 "pregym": "Проверка перед залом (пн, ср, пт)", "sleep": "Напоминание про сон"}
        for k, label in names.items():
            r = rem.get(k) or {}
            lines.append(f"{label}: {'вкл' if r.get('enabled') else 'выкл'}, {r.get('time', '')}")
        if p.get("pause_until"):
            lines.append(f"Пауза до {p['pause_until']}.")
        lines.append(f"Модель: {'включена' if p.get('model_enabled') else 'выключена'}. "
                     f"Garmin: {'подключён' if p.get('garmin_enabled') else 'не подключён'}. "
                     f"Запись в Garmin: {'разрешена' if p.get('garmin_write_enabled') else 'выключена'}.")
        rows = [[_btn(f"{'✓ ' if (rem.get(k) or {}).get('enabled') else ''}{label.split(' (')[0]}", f"set:rem:{k}")]
                for k, label in names.items()]
        rows.append([_btn("Рассылка: выкл", "set:delivery:off"), _btn("тест", "set:delivery:log"), _btn("вкл", "set:delivery:on")])
        rows.append([_btn("Модель вкл/выкл", "set:model"), _btn("Garmin вкл/выкл", "set:garmin")])
        rows.append([_btn("Экспорт", "set:export"), _btn("Удалить журнал", "del:ask")])
        return Reply("\n".join(lines), rows)

    async def command(self, c: Ctx, text: str) -> Reply:
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/start":
            return await self.start(c)
        if cmd in ("/today", "/сегодня"):
            return await self.menu(c, "Сегодня")
        if cmd == "/gym":
            return await self.menu(c, "Зал")
        if cmd == "/food":
            return await self.menu(c, "Питание")
        if cmd == "/sleep":
            return await self.menu(c, "Сон")
        if cmd == "/progress":
            return await self.menu(c, "Прогресс")
        if cmd == "/settings":
            return await self.menu(c, "Настройки")
        if cmd == "/briefing":
            r = await self.briefing(c.s, c.now)
            return r or Reply("Брифинг уже был.")
        if cmd == "/week":
            return await self.finalize(c, await self.weekly(c))
        if cmd == "/sync":
            return await self.sync_now(c)
        if cmd == "/export":
            return await self.export(c)
        if cmd == "/help":
            return Reply(T.HELP)
        return Reply("Такой команды нет. " + T.HELP)

    async def start(self, c: Ctx) -> Reply:
        prof = c.profile
        if not prof:
            return Reply("Профиль ещё не загружен: положи coach.bootstrap.yaml на сервер и перезапусти бота.")
        days = {"mon": "пн", "tue": "вт", "wed": "ср", "thu": "чт", "fri": "пт", "sat": "сб", "sun": "вс"}
        tdays = ", ".join(days.get(d, d) for d in prof.get("training_days") or [])
        lines = [
            f"Привет{', ' + prof['name'] if prof.get('name') else ''}! Я твой тренер в этом чате.",
            "Профиль:",
            f"• питание: {T.num(prof.get('kcal_target'))} ккал, {T.num(prof.get('protein_g_target'))} г белка",
            f"• подъём {prof.get('wake_time')}, отбой {prof.get('bedtime', '00:00')}",
            f"• зал: {tdays} в {prof.get('training_time', '19:30')}",
        ]
        if prof.get("weight_goal_kg"):
            lines.append(f"• ориентир по весу: {T.num(prof.get('weight_goal_kg'))} кг")
        for r in prof.get("restrictions") or []:
            lines.append(f"• ограничение: {r}")
        lines += [
            "",
            "Как я обращаюсь с данными: всё хранится в базе бота на твоём сервере. Модели (если включена) "
            "передаю последние сообщения чата и короткую сводку — без токенов, GPS-треков и полного журнала. Фото после разбора "
            "не храню. В любой момент: «экспорт» — выгрузка, «удали мои данные» — удаление журнала.",
            "",
            "Поправить параметры можно текстом: «цель 2500 ккал», «белок 160», «подъём 8:30», «зал в 20:00».",
        ]
        await repo.set_pref(c.s, "onboarded", True)
        await repo.set_pref(c.s, "privacy_shown", True)
        return Reply("\n".join(lines), [[_btn("Всё верно", "start:ok"), _btn("Подключения", "start:links")]])

    async def sync_now(self, c: Ctx) -> Reply:
        if not c.prefs.get("garmin_enabled") or self.garmin_sync is None:
            return Reply("Garmin не подключён. Пока работаю по твоим ответам.")
        if not c.prefs.get("garmin_privacy_shown"):
            return Reply(T.GARMIN_PRIVACY, [[_btn("Понятно, читать", "garmin:ok"), _btn("Не сейчас", "garmin:no")]])
        rep = await self._garmin_refresh(force=True)
        if rep is None:
            return Reply("Garmin сейчас не ответил. Опрос и ручной дневник работают как обычно.")
        await self.link_pending_activities(c.s, c.now)
        updated = sum(getattr(rep, "updated", {}).values()) if hasattr(rep, "updated") else 0
        errs = getattr(rep, "errors", {}) or {}
        text = f"Синхронизация: обновлено записей — {updated}."
        if errs:
            text += " Не прочитались: " + ", ".join(errs) + "."
        if 5 <= c.now.hour < 15:
            fresh = await F.garmin_freshness(c.s, c.today, True)
            if fresh.has_today_sleep and fresh.sleep_today and fresh.sleep_today.value is not None:
                text += f" Сон за эту ночь: {T.num((fresh.sleep_today.value / 3600).quantize(Decimal('0.1')))} ч."
            else:
                text += " Сна за эту ночь в Garmin пока нет."
        privacy = getattr(rep, "privacy_notice", None)
        if privacy and not c.prefs.get("garmin_server_privacy_shown"):
            text += "\n\nПояснение Geekist о данных:\n" + "\n".join("> " + ln for ln in str(privacy).splitlines())
            await repo.set_pref(c.s, "garmin_server_privacy_shown", True)
        return Reply(text)

    # ------------------------------------------------------------------ исправления, экспорт, удаление

    async def correct_last(self, c: Ctx) -> Reply:
        since = c.now - timedelta(hours=12)
        cands: list[tuple[datetime, str, int, str]] = []
        for model, entity, describe in (
            (Measurement, "meas", lambda m: f"{'вес' if m.kind == 'weight' else 'талия'} {T.num(m.value)}"),
            (FoodSnapshot, "food", lambda f: "итог по еде " + food_words(f.kcal, f.protein_g)),
            (FoodEntry, "eat", lambda f: f"{f.name or 'еда'}, {food_words(f.kcal, f.protein_g)}"),
            (ExerciseSet, "set", lambda x: f"подход {x.exercise} {T.num(x.weight_kg)}×{x.reps}"),
            (Checkin, "checkin", lambda ch: "оценки " + T.scores_line({k: getattr(ch, k) for k in F.SCORE_FIELDS if getattr(ch, k) is not None})),
        ):
            q = select(model).where(model.created_at >= since).order_by(desc(model.created_at)).limit(1)
            if hasattr(model, "deleted"):
                q = q.where(model.deleted.is_(False))
            if hasattr(model, "superseded"):
                q = q.where(model.superseded.is_(False))
            row = (await c.s.execute(q)).scalar_one_or_none()
            if row is not None:
                cands.append((row.created_at, entity, row.id, describe(row)))
        if not cands:
            return Reply("За последние 12 часов записей нет — нечего исправлять.")
        cands.sort(reverse=True)
        top = cands[0]
        if len(cands) > 1 and (top[0] - cands[1][0]) < timedelta(minutes=2):
            rows = [[_btn(x[3][:40], f"fix:{x[1]}:{x[2]}")] for x in cands[:2]]
            return Reply("Какую запись исправить?", rows)
        return self._fix_card(top[1], top[2], top[3])

    def _fix_card(self, entity: str, eid: int, desc_: str) -> Reply:
        example = {"meas": "«вес 85,4» или «талия 91»", "food": "«итого 1850 и 125 белка»",
                   "eat": "«итого 1850 и 125 белка» за весь день",
                   "set": "«жим 60×8»", "checkin": "«стресс 6» или «физ 5»"}.get(entity, "верное значение")
        return Reply(f"Последняя запись: {desc_}. Пришли правильное значение, например {example}, "
                     "или удали запись.",
                     [[_btn("Удалить", f"rm:{entity}:{eid}"), _btn("Оставить", "rm:keep")]])

    async def _live_row(self, c: Ctx, entity: str, eid: int) -> Any | None:
        model = {"meas": Measurement, "food": FoodSnapshot, "eat": FoodEntry, "set": ExerciseSet, "checkin": Checkin}.get(entity)
        if model is None:
            return None
        row = await c.s.get(model, eid)
        if row is None or getattr(row, "deleted", False) or getattr(row, "superseded", False):
            return None
        return row

    async def _describe_entity(self, c: Ctx, entity: str, eid: int) -> str | None:
        row = await self._live_row(c, entity, eid)
        if row is None:
            return None
        if entity == "meas":
            return f"{'вес' if row.kind == 'weight' else 'талия'} {T.num(row.value)}"
        if entity == "food":
            return "итог по еде " + food_words(row.kcal, row.protein_g)
        if entity == "eat":
            return f"{row.name or 'еда'}, {food_words(row.kcal, row.protein_g)}"
        if entity == "set":
            return f"подход {row.exercise} {T.num(row.weight_kg)}×{row.reps}"
        return "оценки " + T.scores_line({k: getattr(row, k) for k in F.SCORE_FIELDS if getattr(row, k) is not None})

    async def remove_entity(self, c: Ctx, entity: str, eid: int) -> str:
        name = await self._describe_entity(c, entity, eid)
        if name is None:
            return "Эта запись уже изменена или удалена — ничего не трогал."
        tail = "Остальные записи без изменений."
        if entity == "meas":
            row = await c.s.get(Measurement, eid)
            if row:
                row.deleted = True
        elif entity == "food":
            row = await c.s.get(FoodSnapshot, eid)
            if row:
                row.superseded, row.source = True, "removed"
                prev = (
                    await c.s.execute(
                        select(FoodSnapshot).where(FoodSnapshot.local_date == row.local_date, FoodSnapshot.id < eid,
                                                   FoodSnapshot.source != "removed")
                        .order_by(desc(FoodSnapshot.id)).limit(1)
                    )
                ).scalar_one_or_none()
                if prev:
                    prev.superseded = False
                # блюда, которые вошли только в удалённый итог, снова считаются отдельно
                back = update(FoodEntry).where(FoodEntry.local_date == row.local_date, FoodEntry.included_in_snapshot.is_(True))
                await c.s.execute((back.where(FoodEntry.created_at > prev.created_at) if prev else back)
                                  .values(included_in_snapshot=False))
                await c.s.flush()
                tail = await self._day_line(c, row.local_date)
        elif entity == "eat":
            row = await c.s.get(FoodEntry, eid)
            if row:
                row.deleted = True
                await c.s.flush()
                tail = await self._day_line(c, row.local_date)
        elif entity == "set":
            row = await c.s.get(ExerciseSet, eid)
            if row:
                row.deleted = True
        elif entity == "checkin":
            row = await c.s.get(Checkin, eid)
            if row:
                row.superseded = True
                if row.supersedes_id:
                    prev = await c.s.get(Checkin, row.supersedes_id)
                    if prev:
                        prev.superseded = False
        return f"Удалил: {name}. {tail}"

    async def export(self, c: Ctx) -> Reply:
        data: dict[str, Any] = {"exported_at": c.now.isoformat()}
        # Служебные таблицы (очереди, курсоры синхронизации, одноразовые подтверждения) не выгружаем
        skip = {"inbound_events", "outbox", "confirmations", "dialog_state", "message_links", "model_usage",
                "garmin_sync", "bootstrap_imports"}
        for table in Base.metadata.sorted_tables:
            if table.name in skip:
                continue
            rows = (await c.s.execute(select(table))).mappings().all()
            data[table.name] = [dict(r) for r in rows]
        blob = json.dumps(data, ensure_ascii=False, indent=1, default=str).encode()
        return Reply("Выгрузка всех данных бота.", document=(f"coach-export-{c.today.isoformat()}.json", blob))

    async def delete_journal(self, c: Ctx) -> str:
        for model in (ExerciseSet, TrainingSession, Commitment, DailyPlan, FoodEntry, FoodSnapshot, Measurement,
                      Checkin, GarminActivity, ServiceNotice):
            await c.s.execute(delete(model))
        from app.storage.models import ChatTurn, DailyNote, DialogState, MessageLink, MetricSample, GarminSync
        for model in (ChatTurn, DailyNote, DialogState, MessageLink, MetricSample, GarminSync, Confirmation):
            await c.s.execute(delete(model))
        return "Журнал удалён. Профиль и настройки остались. Сообщения в Telegram и данные в Garmin это не затрагивает."

    # ------------------------------------------------------------------ кнопки

    async def handle_callback(self, s: AsyncSession, data: str, now: datetime | None = None, label: str = "") -> Reply:
        """label — надпись на кнопке: в истории разговора нажатие выглядит как обычная реплика."""
        c = await self.ctx(s, now)
        parts = (data or "").split(":")
        silent = parts[0] in SILENT_BUTTONS
        if label and not silent:
            await repo.remember_turn(s, "user", f"[кнопка] {label}", c.today)
        try:
            reply = await self._route_callback(c, parts)
        except (IndexError, ValueError, KeyError):
            # Частично применённые изменения не сохраняем: кнопка либо целиком срабатывает, либо нет
            await s.rollback()
            log.info("malformed callback %r", (data or "")[:20])
            return Reply("Кнопка устарела.")
        return reply if silent else await self._remember(c, reply)

    async def _route_callback(self, c: Ctx, parts: list[str]) -> Reply:
        s = c.s
        head = parts[0]
        if head == "plan":
            return await self._cb_plan(c, parts)
        if head == "gym":
            return await self._cb_gym(c, parts)
        if head == "swap":
            return await self._cb_swap(c, parts[1])
        if head == "pedit":
            return await self._cb_edit(c, parts)
        if head == "survey":
            return await self._cb_survey(c, parts)
        if head == "sc":
            return await self._cb_score(c, parts[1], int(parts[2]))
        if head == "fu":
            if parts[1] not in ("done", "partial", "no"):
                raise ValueError(parts[1])
            return await self._cb_followup(c, parts[1], int(parts[2]))
        if head == "clar":
            st = await repo.get_state(s, "clarify", c.now)
            if not st:
                return Reply("Вопрос уже неактуален.")
            return await self._resolve_clarify(c, st, parts[1])
        if head == "act":
            return await self._cb_link_activity(c, int(parts[1]), parts[2])
        if head == "garmin" and parts[1] == "sync":
            return await self.sync_now(c)
        if head == "garmin" and parts[1] == "ok":
            await repo.set_pref(c.s, "garmin_privacy_shown", True)
            c.prefs["garmin_privacy_shown"] = True
            return await self.sync_now(c)
        if head == "garmin" and parts[1] == "no":
            return Reply("Хорошо, Garmin не читаю. Работаю по твоим ответам; подключить можно в «Настройках».")
        if head == "rep":
            return await self.weekly(c)
        if head == "fix":
            entity, eid = parts[1], int(parts[2])
            desc_ = await self._describe_entity(c, entity, eid)
            if desc_ is None:
                return Reply("Эта запись уже изменена или удалена.")
            return self._fix_card(entity, eid, desc_)
        if head == "rm":
            if parts[1] == "keep":
                return Reply("Оставил как есть.")
            return Reply(await self.remove_entity(c, parts[1], int(parts[2])))
        if head == "set":
            return await self._cb_settings(c, parts)
        if head == "del":
            return await self._cb_delete(c, parts)
        if head == "start":
            if parts[1] == "ok":
                return Reply("Отлично. Утром напишу первым, когда включим рассылку. Меню — внизу.")
            return await self.settings_view(c)
        if head == "gplan":
            return await self.garmin_plan(c)
        if head == "gprev":
            return await self.garmin_preview(c, int(parts[1]))
        if head == "gsave":
            return await self.garmin_save(c, parts[1])
        if head == "gcancel":
            return await self.garmin_cancel(c, parts[1])
        return Reply("Кнопка устарела.")

    async def _cb_delete(self, c: Ctx, parts: list[str]) -> Reply:
        """Удаление журнала: два шага с одноразовым серверным подтверждением на 10 минут."""
        import secrets as _secrets

        step = parts[1]
        st = await repo.get_state(c.s, "delete_journal", c.now)
        if step == "ask":
            nonce = _secrets.token_hex(6)
            await repo.set_state(c.s, "delete_journal", {"nonce": nonce, "stage": 1},
                                 expires_at=c.now + timedelta(minutes=10))
            return Reply("Точно удалить весь журнал? Профиль и настройки останутся.",
                         [[_btn("Да, удалить", f"del:ask2:{nonce}"), _btn("Отмена", "del:cancel")]])
        if step == "cancel":
            await repo.clear_state(c.s, "delete_journal")
            return Reply("Ничего не удалил.")
        nonce = parts[2]
        if not st or st.get("nonce") != nonce:
            return Reply("Подтверждение устарело — ничего не удалил. Начни заново в «Настройках».")
        if step == "ask2" and st.get("stage") == 1:
            await repo.set_state(c.s, "delete_journal", {"nonce": nonce, "stage": 2},
                                 expires_at=c.now + timedelta(minutes=10))
            return Reply("Последнее подтверждение: удаление нельзя отменить.",
                         [[_btn("Удалить навсегда", f"del:yes:{nonce}"), _btn("Отмена", "del:cancel")]])
        if step == "yes" and st.get("stage") == 2:
            await repo.clear_state(c.s, "delete_journal")
            return Reply(await self.delete_journal(c))
        return Reply("Подтверждение устарело — ничего не удалил.")

    async def _cb_link_activity(self, c: Ctx, sid: int, garmin_id: str) -> Reply:
        sess = (await c.s.execute(select(TrainingSession).where(TrainingSession.id == sid).with_for_update())).scalar_one_or_none()
        if sess is None or sess.status != "done":
            return Reply("Кнопка устарела.")
        if sess.garmin_activity_id:
            return Reply("Эта тренировка уже связана с записью Garmin.")
        cc = Ctx(c.s, sess.finished_at or c.now, sess.local_date, c.prefs, c.profile)
        cands = {a.garmin_id for a in await self._activity_candidates(cc, "gym", sess)}
        if garmin_id not in cands:
            return Reply("Эта запись Garmin уже не подходит — свяжу автоматически при следующей синхронизации.")
        await self._link_activity(c, sess, garmin_id)
        return Reply("Связал тренировку с записью Garmin.")

    async def _cb_plan(self, c: Ctx, parts: list[str]) -> Reply:
        action = parts[1]
        plan = await F.current_plan(c.s, c.today)
        if action == "accept":
            if len(parts) > 2 and (plan is None or plan.id != int(parts[2])):
                return Reply("План с тех пор изменился — вот текущий.\n" + (self.plan_text(c, plan) if plan else ""),
                             self.plan_buttons(c, plan) if plan else [])
            deals = [x for x in await F.open_commitments(c.s, c.today) if x.kind in ("walk", "gym")]
            for cm in deals:
                cm.status = "agreed"
            return await self.finalize(c, Reply(f"Договорились: {deals[-1].text}. Завтра утром спрошу, как прошло." if deals
                                                else "Хорошо, сегодня отдых. Завтра по обычному плану."))
        if action == "later":
            return await self.finalize(c, Reply("Хорошо, решим вечером. Напиши, как будут силы."))
        if action == "change":
            return Reply("Как поменять план?", [
                [_btn("Зал по плану", "plan:set:gym"), _btn("Короткий зал", "plan:set:gym_short")],
                [_btn("Прогулка", "plan:set:walk"), _btn("Отдых", "plan:set:rest")],
            ])
        if action == "set":
            mode = parts[2]
            intensity = {"gym": "normal", "gym_short": "short"}.get(mode, "normal")
            minutes = (plan.payload.get("minutes_available") if plan and mode == "gym" else None) or (30 if mode == "gym_short" else None)
            dec = Decision(mode, ["по твоему решению"], minutes=minutes or (20 if mode == "walk" else self.default_minutes(c)), intensity=intensity)
            gym = mode.startswith("gym")
            new = await self.save_plan(c, dec, "изменено пользователем", by_user=gym, picked=mode if gym else None, fresh=gym)
            return await self.finalize(c, Reply(self.plan_text(c, new), self.plan_buttons(c, new)))
        return Reply("Кнопка устарела.")

    async def _cb_gym(self, c: Ctx, parts: list[str]) -> Reply:
        action = parts[1]
        if action == "go":
            plan = await F.current_plan(c.s, c.today)
            if plan is None or not plan.mode.startswith("gym"):
                return await self._by_rules(c, "иду в зал", ["gym_go"])
            return await self.finalize(c, await self._start_session_plan(c, plan))
        if action == "start":
            sess = await F.active_session(c.s, c.today)
            if sess:
                sess.status, sess.started_at = "active", c.now
            return Reply("Поехали. Пиши подходы как удобно: «жим 60×8, 60×8». В конце — «закончил».")
        if action == "swap":
            return await self.swap_menu(c)
        if action == "finish":
            if await F.active_session(c.s, c.today) is None:
                return Reply("Активной тренировки нет. Если занимался без плана — напиши, что сделал, я запишу.")
            return await self.finalize(c, await self._finish_session(c, "закончил"))
        return Reply("Кнопка устарела.")

    async def _cb_swap(self, c: Ctx, key: str) -> Reply:
        sess = await F.active_session(c.s, c.today)
        if sess is None:
            return Reply("Активного плана нет.")
        exs = list((sess.planned or {}).get("exercises", []))
        alt = TR.swap_for(key, list(c.profile.get("restrictions") or []), set(exs),
                         (await self._limits(c)).excluded)
        if alt is None or key not in exs:
            return Reply("Подходящей замены нет — пропусти это упражнение.")
        op = {"op": "swap", "from": [key], "to": [alt.key], "force": True}
        out = E.apply_ops(dict(sess.planned), [op], await self._limits(c))
        if not out.ops:
            return Reply(" ".join(out.notes) or "Подходящей замены нет — пропусти это упражнение.")
        sess.planned = out.session
        plan = await F.current_plan(c.s, c.today)
        if plan is not None and plan.id == sess.plan_id:  # замена переживёт пересборку плана
            plan.payload = {**plan.payload, "session": out.session, "edits": [*(plan.payload.get("edits") or []), op]}
        return Reply(f"Вместо «{TR.CATALOG[key].name}» — {alt.name}. Подходы и отдых те же.", self._garmin_rows(c))

    async def _cb_edit(self, c: Ctx, parts: list[str]) -> Reply:
        """Ответ на вопрос о правке: какую тягу убрать, ставить ли исключённое упражнение."""
        kind = parts[1]
        if kind == "no":
            return Reply("Хорошо, оставил как есть.")
        plan = await F.current_plan(c.s, c.today)
        if plan is None or not plan.mode.startswith("gym") or await self._gym_done_today(c):
            return Reply("Этот план уже неактуален.")
        key = TR.CATALOG[parts[-1]].key
        op = {"add": {"op": "add", "keys": [key], "groups": [], "force": True},
              "rm": {"op": "rm", "keys": [key], "groups": [], "word": TR.CATALOG[key].name},
              "swap": {"op": "swap", "from": [parts[2]], "to": [key], "force": True}}[kind]
        return await self.finalize(c, await self._edit_session(c, plan, [op]))

    async def _cb_survey(self, c: Ctx, parts: list[str]) -> Reply:
        if parts[1] == "later":
            return Reply("Хорошо, напиши, когда будет минутка.")
        return self._ask_score(F.SCORE_FIELDS[0], 0)

    def _ask_score(self, fld: str, idx: int) -> Reply:
        rows = [[_btn(str(v), f"sc:{fld}:{v}") for v in range(0, 6)], [_btn(str(v), f"sc:{fld}:{v}") for v in range(6, 11)]]
        return Reply(f"{idx + 1}/5. {T.SCORE_LABELS[fld].capitalize()} от 0 до 10?", rows)

    async def _cb_score(self, c: Ctx, fld: str, value: int) -> Reply:
        if fld not in F.SCORE_FIELDS or not 0 <= value <= 10:
            return Reply("Кнопка устарела.")
        cur = await F.current_checkin(c.s, c.today)
        existing = await F.morning_checkin_row(c.s, c.today)
        if existing is None:
            c.s.add(Checkin(local_date=c.today, kind="morning", **{fld: value}))
        elif getattr(existing, fld) is None:
            setattr(existing, fld, value)
        else:
            await self._save_scores(c, c.today, {fld: value}, None, from_survey=True)
        await c.s.flush()
        cur = await F.current_checkin(c.s, c.today)
        missing = cur.missing()
        if missing:
            return self._ask_score(missing[0], F.SCORE_FIELDS.index(missing[0]))
        await repo.clear_state(c.s, "survey")
        await repo.remember_turn(c.s, "user", "[кнопки] " + T.scores_line(cur.scores), c.today)
        dec, note = await self._decide(c, await F.current_plan(c.s, c.today))
        plan = await self.save_plan(c, dec, "оценки")
        state = [f"физическая энергия {cur.scores['physical']}/10"]
        if cur.scores.get("work_stress", 0) >= 7:
            state.append(f"стресс {cur.scores['work_stress']}/10")
        text = (note or "Сегодня " + ", ".join(state) + ".") + " " + self.plan_text(c, plan) + " " + self.nutrition_line(c) + " " + self.sleep_line(c)
        return await self.finalize(c, Reply(text, self.plan_buttons(c, plan), use_model=True))

    def _mark_commitment(self, c: Ctx, cm: Commitment, verdict: str, report: str = "") -> str:
        """Отметить договорённость и сказать, что именно отмечено."""
        cm.status = {"done": "done", "partial": "partial"}.get(verdict, "cancelled")
        cm.report = report[:200] or DONE_WORDS[cm.status]
        return f"Отметил за {clock.human_date(cm.due_date, c.today)}: {self._deal_name(cm)} — {DONE_WORDS[cm.status]}."

    @staticmethod
    def _deal_name(cm: Commitment) -> str:
        return "зал" if cm.kind == "gym" else cm.text

    async def _cb_followup(self, c: Ctx, verdict: str, cid: int) -> Reply:
        cm = await c.s.get(Commitment, cid)
        if cm is None:
            return Reply("Кнопка устарела.")
        if cm.status not in ("proposed", "agreed", "no_report"):
            return Reply(f"Это уже отмечено: {self._deal_name(cm)} за {clock.human_date(cm.due_date, c.today)} — "
                         f"{DONE_WORDS.get(cm.status, 'закрыто')}.")
        return Reply(self._mark_commitment(c, cm, verdict))

    async def _cb_settings(self, c: Ctx, parts: list[str]) -> Reply:
        what = parts[1]
        if what == "rem":
            rem = dict(c.prefs.get("reminders") or {})
            if parts[2] not in rem and parts[2] not in repo.DEFAULT_PREFS.get("reminders", {}):
                return Reply("Кнопка устарела.")
            item = dict(rem.get(parts[2]) or {})
            item["enabled"] = not item.get("enabled")
            rem[parts[2]] = item
            await repo.set_pref(c.s, "reminders", rem)
            c.prefs["reminders"] = rem
        elif what == "delivery":
            rank = {"off": 0, "log": 1, "on": 2}
            mode = parts[2]
            if mode not in rank:
                return Reply("Кнопка устарела.")
            if rank[mode] > rank[self.delivery_ceiling]:
                return Reply("Рассылку выше «" + self.delivery_ceiling + "» ограничивает DELIVERY_MODE в .env на сервере.")
            await repo.set_pref(c.s, "delivery_mode", mode)
            c.prefs["delivery_mode"] = mode
        elif what == "model":
            if self.provider_factory is None:
                return Reply("Модель выключена на сервере (.env или нет входа в ChatGPT) — работаю по правилам.")
            c.prefs["model_enabled"] = not c.prefs.get("model_enabled")
            await repo.set_pref(c.s, "model_enabled", c.prefs["model_enabled"])
        elif what == "garmin":
            if self.garmin_sync is None:
                return Reply("Garmin не подключён на сервере — работаю по твоим ответам.")
            c.prefs["garmin_enabled"] = not c.prefs.get("garmin_enabled")
            await repo.set_pref(c.s, "garmin_enabled", c.prefs["garmin_enabled"])
        elif what == "export":
            return await self.export(c)
        else:
            return Reply("Кнопка устарела.")
        return await self.settings_view(c)

    # ------------------------------------------------------------------ сохранение в Garmin (этап 3)

    async def garmin_plan(self, c: Ctx) -> Reply:
        """Занести сегодняшнюю тренировку: берём начатый план зала, а если его ещё нет — собираем из плана дня."""
        if not self.garmin_can_write(c):
            return Reply("Сохранение в Garmin выключено.")
        sess = await F.active_session(c.s, c.today)
        plan = await F.current_plan(c.s, c.today)
        gym_plan = plan is not None and plan.mode.startswith("gym")
        outdated = sess is not None and sess.status == "planned" and gym_plan and sess.plan_id != plan.id
        if sess is None or outdated or not (sess.planned or {}).get("exercises"):
            if plan is None or not plan.mode.startswith("gym"):
                return Reply("Заносить пока нечего: тренировки на сегодня в плане нет. Составить?",
                             [[_btn("Составить тренировку", "gym:go")]])
            await self._start_session_plan(c, plan)
            sess = await F.active_session(c.s, c.today)
            if sess is None:
                return Reply("Не получилось собрать тренировку. Напиши «иду в зал».")
        return await self.garmin_preview(c, sess.id)

    async def _working_weights(self, c: Ctx, planned: dict[str, Any]) -> dict[str, str]:
        out: dict[str, str] = {}
        for key in planned.get("exercises", []):
            if takes_weight(key):
                w = await F.last_working_weight(c.s, TR.CATALOG[key].name)
                if w is not None:
                    out[key] = str(w)
        return out

    async def garmin_preview(self, c: Ctx, session_id: int) -> Reply:
        if not c.prefs.get("garmin_write_enabled") or self.garmin_writer is None:
            return Reply("Сохранение в Garmin выключено.")
        sess = await c.s.get(TrainingSession, session_id)
        if sess is None or sess.local_date != c.today or sess.status not in ("planned", "active"):
            return Reply("Этот план уже неактуален.")
        weights = await self._working_weights(c, sess.planned)
        spec = workout_spec(sess.planned, sess.local_date, weights)
        earlier = list((await c.s.execute(
            select(Confirmation).where(Confirmation.kind == "garmin_workout",
                                       Confirmation.status.in_(("used", "unknown", "sending")),
                                       Confirmation.created_at >= clock.at(c.today, time(0, 0)))
        )).scalars())
        if any(x.status == "used" and x.payload.get("spec_source") == spec for x in earlier):
            return Reply("Эта тренировка уже сохранена в Garmin Connect. " + T.GARMIN_TO_WATCH)
        note = ""
        if any(x.status == "used" for x in earlier):
            note = "\n\nСегодня уже сохранял другой вариант. Если он не нужен, удали его в Garmin Connect."
        if any(x.status != "used" for x in earlier):
            note += "\n\nПрошлая попытка закончилась неясно: сначала проверь, нет ли тренировки в Garmin Connect."
        # Старые предпросмотры этой сессии больше не действуют.
        await c.s.execute(
            update(Confirmation)
            .where(Confirmation.kind == "garmin_workout", Confirmation.status == "pending",
                   Confirmation.payload["session_id"].as_integer() == session_id)
            .values(status="cancelled")
        )
        try:
            prev = await self.garmin_writer.preview(spec)
        except Exception as e:  # noqa: BLE001
            log.warning("garmin preview failed: %s: %s", type(e).__name__, str(e)[:200])
            if type(e).__name__ == "GarminWriteAccessRequired":
                return Reply("Нет права записи в Garmin: нужно заново войти в Geekist с этим правом. "
                             "План в чате остаётся в силе.")
            return Reply("Garmin не дал сделать предпросмотр. План в чате остаётся в силе.")
        payload = {"spec": prev.spec, "token": prev.token, "session_id": session_id, "spec_source": spec,
                   "planned": sess.planned, "weights": weights,
                   "spec_param": getattr(prev, "spec_param", None), "token_param": getattr(prev, "token_param", None),
                   "expires_at": prev.expires_at.isoformat() if getattr(prev, "expires_at", None) else None}
        h = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
        limit = c.now + timedelta(minutes=15)
        conf = Confirmation(kind="garmin_workout", payload_hash=h, payload=payload,
                            expires_at=min(prev.expires_at, limit) if getattr(prev, "expires_at", None) else limit)
        c.s.add(conf)
        await c.s.flush()
        return Reply("Предпросмотр для Garmin (ещё не сохранено):\n" + describe_spec(prev.spec) + note,
                     [[_btn("Сохранить в Garmin", f"gsave:{conf.id}"), _btn("Не надо", f"gcancel:{conf.id}")]])

    async def garmin_cancel(self, c: Ctx, conf_id: str) -> Reply:
        import uuid as _uuid

        conf = (await c.s.execute(
            select(Confirmation).where(Confirmation.id == _uuid.UUID(conf_id)).with_for_update()
        )).scalar_one_or_none()
        if conf is not None and conf.kind == "garmin_workout" and conf.status == "pending":
            conf.status = "cancelled"
        elif conf is not None and conf.status in ("used", "sending", "unknown"):
            return Reply("Эта тренировка уже отправлена в Garmin — отменить отсюда нельзя, проверь Garmin Connect.")
        return Reply("Хорошо, в Garmin не сохраняю. План в чате остаётся.")

    async def garmin_save(self, c: Ctx, conf_id: str) -> Reply:
        import uuid as _uuid

        try:
            cid = _uuid.UUID(conf_id)
        except ValueError:
            return Reply("Кнопка устарела.")
        conf = (await c.s.execute(select(Confirmation).where(Confirmation.id == cid).with_for_update())).scalar_one_or_none()
        if conf is None or conf.kind != "garmin_workout":
            return Reply("Кнопка устарела.")
        if conf.status != "pending":
            return Reply("Это подтверждение уже использовано или отменено.")
        if not c.prefs.get("garmin_write_enabled") or self.garmin_writer is None:
            conf.status = "cancelled"
            return Reply("Сохранение в Garmin выключено — ничего не отправил.")
        now = max(c.now, clock.to_local(clock.now()))  # после ожидания блокировки время могло уйти вперёд
        if conf.expires_at <= now:
            conf.status = "expired"
            return Reply("Предпросмотр устарел — сделай новый.")
        h = hashlib.sha256(json.dumps(conf.payload, sort_keys=True, default=str).encode()).hexdigest()
        sid = int(conf.payload.get("session_id", 0))
        sess = (await c.s.execute(
            select(TrainingSession).where(TrainingSession.id == sid).with_for_update()
        )).scalar_one_or_none()
        if (h != conf.payload_hash or sess is None or sess.status not in ("planned", "active")
                or sess.local_date != clock.local_date(now)
                or sess.planned != conf.payload.get("planned")
                or workout_spec(sess.planned, sess.local_date, conf.payload.get("weights"))
                != conf.payload.get("spec_source")):
            conf.status = "failed"
            return Reply("План изменился после предпросмотра — сделай новый.")
        # «Подтверждение израсходовано» фиксируем ДО внешнего вызова: если процесс упадёт посреди
        # отправки, повторное нажатие не создаст дубль, а статус sending будет видно как неясный.
        conf.status, conf.used_at = "sending", now
        await c.s.commit()
        try:
            res = await self.garmin_writer.create(conf.payload)
        except Exception as e:  # noqa: BLE001
            conf.status = "unknown"
            conf.result = {"error": type(e).__name__}
            return Reply("Ответ Garmin неясен. Не повторяю вслепую — проверь список тренировок в Garmin Connect.")
        conf.result = dict(res) if isinstance(res, dict) else {"result": str(res)[:200]}
        status = conf.result.get("status")
        if status == "saved":
            conf.status = "used"
            return Reply("Сохранил тренировку в Garmin Connect. " + T.GARMIN_TO_WATCH)
        if status in ("failed", "not_confirmed"):
            conf.status = "failed"
            return Reply("Garmin не принял тренировку. План в чате остаётся в силе; повторно не отправляю.")
        conf.status = "unknown"
        return Reply("Garmin не подтвердил сохранение. Проверь в Garmin Connect, повторно не отправляю.")
