"""Расписание инициатив бота (Europe/Moscow). Плановое время зала само рассылку не запускает.

Раз в минуту проверяем, у каких напоминаний открыто окно (время из настроек + запас). Поэтому
смена времени в настройках действует сразу, а после простоя работает та же проверка.
Каждая задача: проверить режим доставки, паузу, тихие часы и условия → занять слот outbox
вместе с изменением состояния → ещё раз проверить паузу и тихие часы → отправить.
Слот outbox уникален, поэтому повторная проверка дубль не шлёт.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select

from app.coach import facts as F
from app.coach.service import Coach, Reply
from app.domain import clock
from app.jobs import outbox
from app.storage import repo
from app.storage.db import session_scope
from app.storage.models import Outbox, TrainingSession

log = logging.getLogger(__name__)

# Сколько после планового времени задача ещё актуальна (при запуске после простоя)
GRACE = {
    "sync": timedelta(minutes=90),
    "briefing": timedelta(hours=4),
    "charge": timedelta(hours=3),
    "nudge": timedelta(hours=3),
    "pregym": timedelta(minutes=50),
    "sleep": timedelta(minutes=25),
}


class Jobs:
    def __init__(self, coach: Coach, owner_id: int, sender: outbox.Sender,
                 now_fn: Callable[[], datetime] = clock.now) -> None:
        self.coach = coach
        self.owner_id = owner_id
        self.sender = sender
        self.now_fn = now_fn
        self.scheduler: AsyncIOScheduler | None = None

    # -------------------------------------------------------------- общие проверки

    @staticmethod
    def _blocked(prefs: dict[str, Any], now: datetime) -> str | None:
        if (prefs.get("delivery_mode") or "off") not in ("on", "log"):
            return "delivery off"
        pause = prefs.get("pause_until")
        if pause:
            try:
                if clock.local_date(now) <= date.fromisoformat(pause):
                    return "paused"
            except ValueError:
                pass
        if clock.is_quiet(now):
            return "quiet hours"
        return None

    async def _gate(self, kind: str, now: datetime) -> tuple[bool, str, dict[str, Any]]:
        async with session_scope() as s:
            prefs = await repo.all_prefs(s)
        mode = prefs.get("delivery_mode") or "off"
        rem = (prefs.get("reminders") or {}).get(kind) or {}
        if mode not in ("on", "log"):
            return False, "delivery off", prefs
        if not rem.get("enabled"):
            return False, "disabled", prefs
        blocked = self._blocked(prefs, now)
        if blocked:
            return False, blocked, prefs
        planned = clock.at(clock.local_date(now), clock.parse_hhmm(rem.get("time", "09:15")))
        if now < planned - timedelta(minutes=2) or now > planned + GRACE.get(kind, timedelta(hours=1)):
            return False, "outside window", prefs
        return True, mode, prefs

    async def run(self, kind: str, now: datetime | None = None) -> str:
        now = clock.to_local(now or self.now_fn())
        ok, why, prefs = await self._gate(kind, now)
        if not ok:
            log.info("job %s skipped: %s", kind, why)
            return why
        builder = getattr(self, f"_build_{kind}")
        prepared = await outbox.prepare(self.owner_id, now.date(), kind, "main", lambda s: builder(s, now, prefs))
        if prepared is None:
            return "nothing"
        claimed, reply = prepared
        try:
            # Сборка могла занять время (Garmin, модель): пауза, тихие часы или отключение могли наступить.
            async with session_scope() as s:
                fresh = await repo.all_prefs(s)
            late = max(now, clock.to_local(self.now_fn()))
            blocked = self._blocked(fresh, late)
            if not ((fresh.get("reminders") or {}).get(kind) or {}).get("enabled"):
                blocked = "disabled"
            if blocked:
                await outbox.mark(claimed.id, "skipped", error=blocked)
                return blocked
        except Exception:
            # До отправки дело не дошло: слот закрываем как failed, чтобы он не висел в pending
            log.exception("job %s: ошибка перед отправкой", kind)
            try:
                await outbox.mark(claimed.id, "failed", error="before send")
            except Exception:
                log.exception("job %s: не удалось отметить слот", kind)
            return "failed"
        result = await outbox.deliver(claimed, reply, self.sender, fresh.get("delivery_mode") or "off")
        if result == "sent":
            async with session_scope() as s:
                if reply.link and claimed.message_id:
                    entity, eid, d = reply.link
                    await repo.link_message(s, claimed.message_id, entity, eid, d)
                if reply.text and not reply.remembered:  # на напоминание могут ответить: разговор должен его помнить
                    await repo.remember_turn(s, "coach", reply.text, now.date())
        return result

    # -------------------------------------------------------------- построители сообщений

    async def _build_sync(self, s: Any, now: datetime, prefs: dict[str, Any]) -> Reply | None:
        """Доброе утро: попросить открыть Garmin Connect. Если сон уже пришёл сам — не просим."""
        if not prefs.get("garmin_enabled"):
            return None
        if self.coach.garmin_ready(prefs):
            await self.coach._garmin_refresh(force=False)
        fresh = await F.garmin_freshness(s, now.date(), True)
        brief = (prefs.get("reminders") or {}).get("briefing") or {}
        tail = f" В {brief['time']} сверимся по плану на день." if brief.get("enabled") and brief.get("time") else ""
        if fresh.has_today_sleep:
            return Reply("Доброе утро! Сон уже подтянулся из Garmin." + tail)
        return Reply("Доброе утро! Синхронизируй сон: открой Garmin Connect и дождись обновления." + tail,
                     [[("Синхронизировал", "garmin:sync")]])

    async def _build_briefing(self, s: Any, now: datetime, prefs: dict[str, Any]) -> Reply | None:
        cur = await F.current_checkin(s, now.date())
        reply = await self.coach.briefing(s, now)
        if reply is not None and cur.complete:
            # Опрос уже пройден раньше: только новое, без повторного вопроса
            reply.buttons = [row for row in reply.buttons if not any(d.startswith("survey") for _, d in row)]
        return reply

    async def _build_charge(self, s: Any, now: datetime, prefs: dict[str, Any]) -> Reply | None:
        if prefs.get("charged_on") == now.date().isoformat():
            return None
        text = ("Вечерняя проверка: посмотри заряд часов и телефона, при необходимости заряди по очереди "
                "и синхронизируй Garmin Connect. Напиши «зарядил», когда готово.")
        return Reply(text)

    async def _build_nudge(self, s: Any, now: datetime, prefs: dict[str, Any]) -> Reply | None:
        cur = await F.current_checkin(s, now.date())
        survey = await repo.get_state(s, "survey", now)
        if cur.complete or survey is None or survey.get("declined"):
            return None
        return Reply("Напомню про утренние оценки: пять чисел от 0 до 10 — физическая и психологическая энергия, "
                     "настроение, мотивация, рабочий стресс.", [[("Оценить по очереди", "survey:step"), ("Позже", "survey:later")]])

    async def _build_pregym(self, s: Any, now: datetime, prefs: dict[str, Any]) -> Reply | None:
        plan = await F.current_plan(s, now.date())
        if plan is None or not plan.mode.startswith("gym"):
            return None
        done = (
            await s.execute(
                select(TrainingSession).where(TrainingSession.local_date == now.date(),
                                              TrainingSession.status.in_(("active", "done", "cancelled")))
            )
        ).first()
        if done:
            return None
        return Reply(f"Через час зал ({self.coach.training_time(await self.coach.ctx(s, now))}). Как силы сейчас, от 0 до 10? "
                     "По ответу подберу нагрузку.",
                     [[("Иду в зал", "gym:go"), ("Изменить план", "plan:change")]])

    async def _build_sleep(self, s: Any, now: datetime, prefs: dict[str, Any]) -> Reply | None:
        if prefs.get("day_closed") == now.date().isoformat():
            return None
        c = await self.coach.ctx(s, now)
        bed, wind = self.coach.bedtime(c, now.date())
        if clock.at(now.date(), bed) < now and bed > time(12, 0):
            return None
        return Reply(f"Пора закругляться: в {wind.strftime('%H:%M')} заканчиваем дела, в {bed.strftime('%H:%M')} отбой.")

    # -------------------------------------------------------------- запуск

    def start(self, prefs_reminders: dict[str, Any] | None = None) -> AsyncIOScheduler:
        sch = AsyncIOScheduler(timezone=clock.TZ)
        sch.add_job(self.tick, IntervalTrigger(minutes=1, timezone=clock.TZ), id="tick",
                    replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=50)
        # Garmin: обновление перед брифингом и днём; связывание ручных отчётов с появившимися записями
        sch.add_job(self.garmin_tick, CronTrigger(hour="8,13,18,22", minute=50, timezone=clock.TZ),
                    id="garmin", replace_existing=True, coalesce=True, max_instances=1)
        sch.start()
        self.scheduler = sch
        return sch

    async def tick(self) -> None:
        try:
            await self.catch_up()
        except Exception:
            log.exception("scheduler tick failed")

    async def garmin_tick(self) -> None:
        if self.coach.garmin_sync is None:
            return
        async with session_scope() as s:
            if not self.coach.garmin_ready(await repo.all_prefs(s)):
                return
        try:
            await self.coach.garmin_sync.refresh_recent(days=3, force=False)
        except Exception:
            log.exception("garmin tick failed")
            return
        async with session_scope() as s:
            await self.coach.link_pending_activities(s)

    async def catch_up(self) -> list[tuple[str, str]]:
        """После рестарта: прогнать задачи, чьё время сегодня уже прошло, но окно ещё не закрыто."""
        out = []
        now = clock.to_local(self.now_fn())
        async with session_scope() as s:
            rem = await repo.get_pref(s, "reminders") or {}
            if not rem:
                return out
            done = set((await s.execute(
                select(Outbox.event_type).where(Outbox.local_date == now.date(), Outbox.slot == "main")
            )).scalars())
        for kind, cfg in rem.items():
            if not cfg.get("enabled") or kind in done or not hasattr(self, f"_build_{kind}"):
                continue
            try:
                planned = clock.at(now.date(), clock.parse_hhmm(cfg.get("time", "09:15")))
            except (ValueError, TypeError):
                log.warning("reminder %s: неверное время %r", kind, cfg.get("time"))
                continue
            if planned <= now <= planned + GRACE.get(kind, timedelta(hours=1)):
                try:
                    out.append((kind, await self.run(kind, now)))
                except Exception:
                    log.exception("job %s failed", kind)
                    out.append((kind, "error"))
        return out
