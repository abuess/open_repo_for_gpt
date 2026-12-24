"""Контрольные сценарии ТЗ (раздел 7) и диалог первого дня (раздел 1).

Идут через настоящий диспетчер aiogram и тренера с поддельным Bot API (app/sim.py)
на PostgreSQL. Запуск: `docker compose run --rm coach pytest` на сервере.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select

from app.ai.provider import ChatReply
from app.coach.service import Coach
from app.domain import clock
from app.sim import STRANGER_ID, Sim
from app.storage import repo
from app.storage.db import session_scope
from app.storage.models import (
    Checkin,
    Commitment,
    Confirmation,
    DailyPlan,
    ExerciseSet,
    FoodEntry,
    FoodSnapshot,
    GarminActivity,
    GarminSync,
    InboundEvent,
    MetricSample,
    Outbox,
    TrainingSession,
)

pytestmark = pytest.mark.db

BOOTSTRAP = Path(__file__).resolve().parents[1] / "coach.bootstrap.example.yaml"
TUE = date(2026, 12, 22)
WED = date(2026, 12, 23)
SUN = date(2026, 12, 27)


def at(d: date, hhmm: str) -> datetime:
    return clock.at(d, clock.parse_hhmm(hhmm))


async def make_sim(start: datetime, coach: Coach | None = None, **prefs: Any) -> Sim:
    sim = Sim(start, coach)
    sim.__enter__()
    assert await sim.load_bootstrap(BOOTSTRAP) == "imported"
    async with session_scope() as s:
        await repo.set_pref(s, "delivery_mode", "on")
        await repo.set_pref(s, "onboarded", True)
        await repo.set_pref(s, "privacy_shown", True)
        rem = dict(await repo.get_pref(s, "reminders"))
        rem["briefing"] = dict(rem["briefing"], time="09:15")  # сценарии написаны под сводку в 09:15
        await repo.set_pref(s, "reminders", rem)
        for k, v in prefs.items():
            await repo.set_pref(s, k, v)
    return sim


@pytest.fixture
async def sims(clean_db):
    made: list[Sim] = []

    async def factory(start: datetime, coach: Coach | None = None, **prefs: Any) -> Sim:
        sim = await make_sim(start, coach, **prefs)
        made.append(sim)
        return sim

    yield factory
    for sim in made:
        sim.__exit__(None, None, None)


async def count(model: Any, *where: Any) -> int:
    async with session_scope() as s:
        return (await s.execute(select(func.count()).select_from(model).where(*where))).scalar_one()


def texts(outs: list[Any]) -> str:
    return "\n".join(o.text for o in outs)


def labels(outs: list[Any]) -> list[str]:
    return [t for o in outs for row in o.buttons for t, _ in row]


# ---------------------------------------------------------------------------- раздел 1


async def test_day_one_dialog(sims):
    sim = await sims(at(TUE, "20:00"))
    # Вторник: договорились о прогулке на вечер
    async with session_scope() as s:
        s.add(Commitment(due_date=TUE, kind="walk", text="прогулка 15 минут", status="agreed"))

    sim.at("09:15", days=1)
    assert await sim.job("briefing") == "sent"
    morning = sim.last()
    assert "19:30" in morning.text
    assert "Вчера по плану была прогулка" in morning.text
    assert "физическая энергия" in morning.text.lower()
    assert "Оценить по очереди" in labels([morning])

    sim.wait(20)
    outs = await sim.say("4 5 7 8 9. Спал 6 часов, вчера гулял минут 25. Сегодня на зал есть только полчаса.")
    reply = texts(outs)
    assert "Прогулку за вчера отметил" in reply
    assert "4/10" in reply and "9/10" in reply
    assert "План: " in reply and "30 минут" in reply  # усталость облегчает зал, а не отменяет
    assert "2600" in reply and "170" in reply
    assert "00:00" in reply and "23:30" in reply
    assert "Иду в зал" in labels(outs)

    async with session_scope() as s:
        walk = (await s.execute(select(Commitment).where(Commitment.due_date == TUE, Commitment.kind == "walk"))).scalar_one()
        assert walk.status == "done"
        morning_row = (await s.execute(select(Checkin).where(Checkin.local_date == WED, Checkin.kind == "morning"))).scalar_one()
        assert (morning_row.physical, morning_row.work_stress, morning_row.sleep_hours) == (4, 9, Decimal("6"))

    sim.at("19:10")
    outs = await sim.say("Сил уже 7, чувствую себя нормально, иду в зал.")
    reply = texts(outs)
    assert "30 минут" in reply
    assert "велосипед" in reply
    assert "оставь 3 повтора в запасе" in reply
    assert "Начал" in labels(outs)

    async with session_scope() as s:
        # утренние оценки не тронуты, вечернее уточнение — отдельной записью
        morning_row = (await s.execute(select(Checkin).where(Checkin.local_date == WED, Checkin.kind == "morning",
                                                             Checkin.superseded.is_(False)))).scalar_one()
        assert morning_row.physical == 4
        plans = (await s.execute(select(DailyPlan).where(DailyPlan.local_date == WED).order_by(DailyPlan.version))).scalars().all()
        assert len(plans) >= 2 and plans[-1].is_current and plans[-1].mode.startswith("gym")
        assert sum(p.is_current for p in plans) == 1


async def test_evening_skip_closes_gym_commitment(sims):
    sim = await sims(at(WED, "09:20"))
    await sim.say("Оценки 6 6 7 7 4")
    sim.at("18:00")
    await sim.say("идти не буду")
    async with session_scope() as s:
        gym = (await s.execute(select(Commitment).where(Commitment.due_date == WED, Commitment.kind == "gym"))).scalars().all()
        assert gym and all(c.status in ("cancelled", "moved") for c in gym)
    # Завтра бот не спрашивает про зал
    sim.at("09:15", days=1)
    await sim.job("briefing")
    assert "Вчера по плану был" not in sim.last().text or "зал" not in sim.last().text.split("Вчера")[1][:30]


async def test_restart_keeps_agreement(sims):
    await sims(at(TUE, "20:00"))
    async with session_scope() as s:
        s.add(Commitment(due_date=TUE, kind="walk", text="прогулка 15 минут", status="agreed"))
    # «Рестарт»: новый тренер и диспетчер, та же база
    sim2 = Sim(at(WED, "09:15"))
    with sim2:
        assert await sim2.job("briefing") == "sent"
        assert "Вчера по плану была прогулка" in sim2.last().text


# ---------------------------------------------------------------------------- раздел 7


async def test_stale_garmin_summary(sims):
    sim = await sims(at(date(2026, 12, 22), "09:15"), garmin_enabled=True)
    async with session_scope() as s:
        s.add(GarminSync(category="daily", last_success_at=at(date(2026, 12, 19), "03:30"),
                         last_complete_date=date(2026, 12, 18)))
        s.add(MetricSample(metric="stress_avg", value=Decimal(41), metric_date=date(2026, 12, 18),
                           source="garmin", completeness="complete"))
        s.add(MetricSample(metric="stress_avg", value=Decimal(96), metric_date=date(2026, 12, 19),
                           source="garmin", completeness="partial",
                           observed_at=at(date(2026, 12, 19), "03:26")))
        s.add(MetricSample(metric="sleep_seconds", value=Decimal(25200), metric_date=date(2026, 12, 18),
                           source="garmin", completeness="complete"))
    assert await sim.job("briefing") == "sent"
    text = sim.last().text
    assert "96" not in text
    import re

    assert not re.search(r"(?<![\d.,])0(?:[.,]0)? ?(?:ч|шаг|%)", text)
    for d in ("20 дек", "21 дек"):
        assert d not in text
    assert "сколько спал" in text
    assert "18 дек" in text or "18.12" in text


async def test_scores_correction_and_duplicate_update(sims):
    sim = await sims(at(WED, "09:15"))
    await sim.job("briefing")
    n_out = len(sim.outbox_log)
    await sim.say("4 5 7 8 9", update_id=100)
    assert len(sim.outbox_log) == n_out + 1
    await sim.say("4 5 7 8 9", update_id=100)  # тот же update пришёл повторно
    assert len(sim.outbox_log) == n_out + 1
    assert await count(Checkin, Checkin.local_date == WED) == 1
    assert await count(InboundEvent, InboundEvent.update_id == 100) == 1

    outs = await sim.say("стресс всё-таки 7")
    assert "7/10" in texts(outs) or "стресс" in texts(outs).lower()
    async with session_scope() as s:
        cur = (await s.execute(select(Checkin).where(Checkin.local_date == WED, Checkin.superseded.is_(False),
                                                     Checkin.kind == "morning"))).scalar_one()
        assert (cur.physical, cur.mental, cur.mood, cur.motivation, cur.work_stress) == (4, 5, 7, 8, 7)
        old = (await s.execute(select(Checkin).where(Checkin.local_date == WED, Checkin.superseded.is_(True)))).scalars().all()
        assert len(old) == 1 and old[0].work_stress == 9


async def test_food_snapshot_replaces_previous(sims):
    sim = await sims(at(WED, "15:00"))
    outs = await sim.say("Пока 1450 ккал и 95 белка")
    assert "1150" in texts(outs) and "75" in texts(outs)
    sim.at("22:00")
    outs = await sim.say("итого 1900 и 130")
    reply = texts(outs)
    assert "700" in reply and "40" in reply
    assert "жир" not in reply.lower() or "неизвест" in reply.lower()
    assert await count(FoodSnapshot, FoodSnapshot.local_date == WED, FoodSnapshot.superseded.is_(False)) == 1


async def test_manual_walk_then_garmin_sync_no_duplicate(sims):
    sim = await sims(at(TUE, "10:00"))
    async with session_scope() as s:
        s.add(Commitment(due_date=TUE, kind="walk", text="прогулка 15 минут", status="agreed"))
    sim.at("21:00")
    outs = await sim.say("погулял 40 минут")
    assert "отметил" in texts(outs)
    async with session_scope() as s:
        s.add(GarminActivity(garmin_id="g-walk-1", activity_type="walking", start_at=at(TUE, "20:10"),
                             duration_s=2400, local_date=TUE))
    async with session_scope() as s:
        await sim.coach.link_pending_activities(s, at(TUE, "22:50"))
    async with session_scope() as s:
        await sim.coach.link_pending_activities(s, at(TUE, "23:50"))  # повторная синхронизация
    walks = await count(Commitment, Commitment.kind == "walk", Commitment.due_date == TUE)
    assert walks == 1
    async with session_scope() as s:
        cm = (await s.execute(select(Commitment).where(Commitment.kind == "walk"))).scalar_one()
        assert cm.status == "done" and cm.garmin_activity_id == "g-walk-1"
        act = await s.get(GarminActivity, "g-walk-1")
        assert act.linked


async def test_weekly_coverage_three_of_seven(sims):
    sim = await sims(at(SUN, "09:15"), garmin_enabled=True)
    async with session_scope() as s:
        for d in (date(2026, 12, 21), date(2026, 12, 23), date(2026, 12, 25)):
            s.add(MetricSample(metric="sleep_seconds", value=Decimal(25200), metric_date=d,
                               source="garmin", completeness="complete"))
        for d in (date(2026, 12, 14), date(2026, 12, 15)):
            s.add(MetricSample(metric="sleep_seconds", value=Decimal(21600), metric_date=d,
                               source="garmin", completeness="complete"))
    assert await sim.job("briefing") == "sent"
    weekly = texts(sim.outbox_log)
    assert "3/7" in weekly
    assert "пропуск" in weekly.lower() or "нет данных" in weekly.lower()


class Broken:
    async def refresh_recent(self, *a: Any, **k: Any) -> Any:
        raise RuntimeError("geekist down")


def broken_provider(prefs: dict[str, Any]) -> Any:
    class P:
        async def phrase(self, **k: Any) -> str:
            raise RuntimeError("model down")

        chat = phrase

    return P()


async def test_both_services_down(sims):
    coach = Coach(provider_factory=broken_provider, garmin_sync=Broken())
    sim = await sims(at(WED, "09:15"), coach, garmin_enabled=True, model_enabled=True)
    assert await sim.job("briefing") == "sent"
    assert len(sim.outbox_log) == 1
    assert "оцен" in sim.last().text.lower()
    sim.at("19:00")
    assert await sim.job("charge") == "sent"
    assert "%" not in sim.last().text
    assert "заряд" in sim.last().text.lower()


async def test_stranger_gets_nothing(sims):
    sim = await sims(at(WED, "10:00"))
    await sim.say("Пока 1450 ккал и 95 белка")
    n = len(sim.outbox_log)
    await sim.say("/today", user_id=STRANGER_ID)
    await sim.say("Сегодня", user_id=STRANGER_ID)
    assert len(sim.outbox_log) == n
    await sim.callback("set:delivery:off", user_id=STRANGER_ID)
    assert len(sim.outbox_log) == n
    async with session_scope() as s:
        assert await repo.get_pref(s, "delivery_mode") == "on"


class FakeWriter:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def preview(self, spec: dict[str, Any]) -> Any:
        return SimpleNamespace(spec=spec, token=f"tok-{len(spec['steps'])}", summary_text="Full Body, 3 упражнения",
                               expires_at=None)

    async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.created.append(payload)
        return {"status": "saved", "workout_id": "w1"}


async def _gym_session(sim: Sim) -> int:
    await sim.say("Оценки 7 7 7 7 3")
    sim.at("19:10")
    await sim.say("иду в зал, есть 45 минут")
    async with session_scope() as s:
        return (await s.execute(select(TrainingSession.id).where(TrainingSession.local_date == sim.now.date()))).scalar_one()


async def test_changed_preview_cannot_be_saved_with_old_confirmation(sims):
    writer = FakeWriter()
    coach = Coach(garmin_writer=writer)
    sim = await sims(at(WED, "09:30"), coach, garmin_write_enabled=True)
    sid = await _gym_session(sim)
    await sim.callback(f"gprev:{sid}")
    assert "Сохранить в Garmin" in labels([sim.last()])
    _, save_data = sim.find_button("Сохранить в Garmin")
    # План изменился после предпросмотра
    async with session_scope() as s:
        sess = await s.get(TrainingSession, sid)
        planned = dict(sess.planned)
        planned["exercises"] = list(planned["exercises"])[:-1]
        sess.planned = planned
    await sim.callback(save_data)
    assert "изменился" in sim.last().text
    assert writer.created == []
    # Чужой не может нажать даже свежую кнопку
    await sim.callback(f"gprev:{sid}")
    _, fresh = sim.find_button("Сохранить в Garmin")
    n = len(sim.outbox_log)
    await sim.callback(fresh, user_id=STRANGER_ID)
    assert len(sim.outbox_log) == n and writer.created == []
    # Владелец сохраняет один раз; повторное нажатие ничего не шлёт в Garmin
    await sim.callback(fresh)
    assert "Сохранил" in sim.last().text
    await sim.callback(fresh)
    assert "уже использовано" in sim.last().text
    assert len(writer.created) == 1


async def test_plan_goes_to_garmin_in_two_taps(sims):
    writer = FakeWriter()
    sim = await sims(at(WED, "09:30"), Coach(garmin_writer=writer), garmin_write_enabled=True)
    outs = await sim.say("Оценки 7 7 7 7 3")
    assert "Занести в Garmin" in labels(outs)  # кнопка сразу под планом дня, до «иду в зал»
    preview = await sim.press("Занести в Garmin")
    text = texts(preview)
    assert "ещё не сохранено" in text and "Full Body 23.12" in text and "повторов" in text and writer.created == []
    assert "Сохранил" in texts(await sim.press("Сохранить в Garmin"))
    assert len(writer.created) == 1
    # тот же план второй раз не создаётся
    assert "уже сохранена" in texts(await sim.say("занеси тренировку в гармин"))
    assert len(writer.created) == 1
    # после замены упражнения — новый вариант с предупреждением о старом
    async with session_scope() as s:
        key = (await s.execute(select(TrainingSession))).scalar_one().planned["exercises"][0]
    outs = await sim.callback(f"swap:{key}")
    text = texts(await sim.say("занеси тренировку в гармин"))
    assert "другой вариант" in text and len(writer.created) == 1


async def test_workout_request_makes_real_plan(sims):
    """Живой случай 23.12: просьба ушла модели, та придумала тренировку, а заносить оказалось нечего."""
    writer = FakeWriter()

    def inventor(prefs: Any) -> Any:
        class P:
            async def chat(self, **k: Any) -> ChatReply:
                return ChatReply("Тренировка «Тест»: жим гантелей сидя, тяга блока, сгибание рук.")

        return P()

    sim = await sims(at(WED, "03:37"), Coach(garmin_writer=writer, provider_factory=inventor),
                     garmin_write_enabled=True, model_enabled=True)
    # модель всё же расписала упражнения — бот честно говорит, что это не план
    outs = await sim.say("Что думаешь про плечи и спину")
    assert "в план он не записан" in texts(outs) and "Составить тренировку" in labels(outs)
    outs = await sim.press("Составить тренировку")
    assert "Занести в Garmin" in labels(outs) and "Тест" not in texts(outs)
    assert "Full Body 23.12" in texts(await sim.say("занеси тренировку в гармин"))
    assert "Сохранил" in texts(await sim.press("Сохранить в Garmin")) and len(writer.created) == 1


async def test_garmin_uses_confirmed_working_weight(sims):
    writer = FakeWriter()
    sim = await sims(at(WED, "09:30"), Coach(garmin_writer=writer), garmin_write_enabled=True)
    async with session_scope() as s:
        old = TrainingSession(local_date=date(2026, 12, 21), status="done", template="full_body", planned={})
        s.add(old)
        await s.flush()
        s.add(ExerciseSet(session_id=old.id, position=1, exercise="жим в тренажёре", weight_kg=Decimal("42.5"), reps=8))
    await _gym_session(sim)
    assert "42,5 кг" in texts(await sim.press("Занести в Garmin"))
    assert "Сохранил" in texts(await sim.press("Сохранить в Garmin"))


async def test_garmin_text_without_gym_or_permission(sims):
    sim = await sims(at(WED, "09:30"), Coach(garmin_writer=FakeWriter()), garmin_write_enabled=True)
    outs = await sim.say("занеси тренировку в гармин")
    assert "нечего" in texts(outs) and "Составить тренировку" in labels(outs)
    outs = await sim.press("Составить тренировку")  # из тупика — сразу к плану с кнопкой записи
    assert "Занести в Garmin" in labels(outs)
    async with session_scope() as s:
        await repo.set_pref(s, "garmin_write_enabled", False)
    assert "выключено" in texts(await sim.say("занеси тренировку в гармин"))
    assert "Занести в Garmin" not in labels(await sim.say("Оценки 7 7 7 7 3"))


async def test_expired_confirmation(sims):
    writer = FakeWriter()
    sim = await sims(at(WED, "09:30"), Coach(garmin_writer=writer), garmin_write_enabled=True)
    sid = await _gym_session(sim)
    await sim.callback(f"gprev:{sid}")
    _, data = sim.find_button("Сохранить в Garmin")
    sim.wait(16)
    await sim.callback(data)
    assert "устарел" in sim.last().text
    assert writer.created == []
    async with session_scope() as s:
        assert (await s.execute(select(Confirmation.status))).scalar_one() == "expired"


# ---------------------------------------------------------------------------- расписание и доставка


async def test_scheduler_repeat_does_not_duplicate(sims):
    sim = await sims(at(WED, "09:15"))
    assert await sim.job("briefing") == "sent"
    assert await sim.job("briefing") == "nothing"
    sim.wait(30)
    assert await sim.job("briefing") == "nothing"
    assert len(sim.outbox_log) == 1


async def test_unknown_delivery_is_not_retried(sims):
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import SendMessage

    sim = await sims(at(WED, "19:00"))
    sim.fail_next_send = TelegramNetworkError(SendMessage(chat_id=1, text="x"), "timeout")
    assert await sim.job("charge") == "unknown"
    assert await sim.job("charge") == "nothing"
    async with session_scope() as s:
        row = (await s.execute(select(Outbox).where(Outbox.event_type == "charge"))).scalar_one()
        assert row.status == "unknown"


async def test_briefing_after_downtime_not_at_night(sims):
    sim = await sims(at(WED, "02:00"))
    assert await sim.job("briefing") in ("quiet hours", "outside window")
    sim.at("14:00")
    assert await sim.jobs.catch_up() == []
    assert sim.outbox_log == []
    sim.at("11:00")
    out = await sim.jobs.catch_up()
    assert ("briefing", "sent") in out


async def test_log_mode_sends_nothing(sims):
    sim = await sims(at(WED, "09:15"), delivery_mode="log")
    assert await sim.job("briefing") == "logged"
    assert sim.outbox_log == []


async def test_charge_skipped_after_confirmation(sims):
    sim = await sims(at(WED, "18:30"))
    await sim.say("зарядил")
    sim.at("19:00")
    assert await sim.job("charge") in ("nothing", "skipped")
    assert all("заряд" not in o.text.lower() or o.at.hour < 19 for o in sim.outbox_log)


async def test_pause_blocks_initiatives(sims):
    sim = await sims(at(WED, "10:00"))
    await sim.say("пауза до понедельника")
    sim.at("09:15", days=1)
    assert await sim.job("briefing") == "paused"


# ---------------------------------------------------------------------------- контекст сообщений


async def test_yesterday_after_midnight(sims):
    sim = await sims(at(WED, "00:30"))
    await sim.say("вчера гулял 30 минут")
    async with session_scope() as s:
        cm = (await s.execute(select(Commitment).where(Commitment.kind == "walk"))).scalar_one()
        assert cm.due_date == TUE


async def test_ambiguous_seventy_asks_once(sims):
    sim = await sims(at(WED, "12:00"))
    outs = await sim.say("70")
    assert "?" in texts(outs)
    assert len(labels(outs)) >= 2
    await sim.press(labels(outs)[0])
    assert await count(Checkin, Checkin.source != "bootstrap") == 0  # ни как оценка, ни как что-то ещё не записано без выбора


async def test_food_question_mid_survey_keeps_survey(sims):
    sim = await sims(at(WED, "09:15"))
    await sim.job("briefing")
    outs = await sim.say("что поесть?")
    assert any(x in texts(outs).lower() for x in ("ккал", "белк", "ужин", "курица", "творог"))
    await sim.say("4 5 7 8 9")
    assert await count(Checkin, Checkin.local_date == WED) == 1


async def test_reply_binds_to_message_date(sims):
    sim = await sims(at(TUE, "09:15"))
    await sim.job("briefing")
    briefing = sim.last()
    sim.at("10:00", days=1)
    await sim.say("4 5 7 8 9", reply_to=briefing)
    async with session_scope() as s:
        row = (await s.execute(select(Checkin).where(Checkin.source != "bootstrap"))).scalar_one()
        assert row.local_date == TUE


async def test_severe_symptom_stops_sport(sims):
    sim = await sims(at(WED, "12:00"))
    outs = await sim.say("болит в груди и темнеет в глазах")
    assert "103" in texts(outs) or "112" in texts(outs)
    async with session_scope() as s:
        plan = (await s.execute(select(DailyPlan).where(DailyPlan.is_current.is_(True)))).scalar_one()
        assert plan.mode == "stop"


async def test_bootstrap_reimport_does_not_overwrite(sims):
    sim = await sims(at(WED, "12:00"))
    await sim.say("вес 85,6")
    assert await sim.load_bootstrap(BOOTSTRAP) == "already"
    async with session_scope() as s:
        assert await repo.get_pref(s, "delivery_mode") == "on"
    assert await count(Checkin, Checkin.source == "bootstrap") == 1


async def test_export_has_no_secrets(sims):
    sim = await sims(at(WED, "12:00"))
    await sim.say("вес 85,6")
    await sim.say("/export")
    assert sim.documents, "экспорт не пришёл файлом"
    blob = sim.documents[-1].decode("utf-8")
    assert "85.6" in blob or "85,6" in blob
    for bad in ("access_token", "refresh_token", "BOT_TOKEN", "Bearer"):
        assert bad not in blob


class _SleepSync:
    """Поддельная синхронизация: сон за сегодня появляется, когда задан sleep."""

    def __init__(self) -> None:
        self.sleep: Decimal | None = None
        self.calls = 0

    async def refresh_recent(self, *a: Any, **k: Any) -> Any:
        self.calls += 1
        if self.sleep is not None:
            async with session_scope() as s:
                s.add(MetricSample(metric="sleep_seconds", value=self.sleep, metric_date=WED,
                                   source="garmin", completeness="complete"))
        return type("Rep", (), {"updated": {"sleep": 1}, "errors": {}, "privacy_notice": None})()


async def _default_briefing_time() -> None:
    async with session_scope() as s:
        await repo.set_pref(s, "reminders", repo.DEFAULT_PREFS["reminders"])


async def test_morning_sync_then_briefing_at_eleven(sims):
    sync = _SleepSync()
    sim = await sims(at(WED, "09:15"), Coach(garmin_sync=sync), garmin_enabled=True, garmin_privacy_shown=True)
    await _default_briefing_time()
    assert await sim.jobs.catch_up() == [("sync", "sent")]
    msg = sim.last()
    assert msg.text.startswith("Доброе утро") and "Garmin Connect" in msg.text and "11:00" in msg.text
    assert await sim.jobs.catch_up() == []
    sync.sleep = Decimal(25920)
    sim.wait(10)
    assert "7,2 ч" in texts(await sim.press("Синхронизировал"))
    sync.sleep = None
    sim.at("11:00")
    assert await sim.jobs.catch_up() == [("briefing", "sent")]
    assert "7,2 ч" in sim.last().text


async def test_morning_sync_when_sleep_already_there(sims):
    sync = _SleepSync()
    sync.sleep = Decimal(25920)
    sim = await sims(at(WED, "09:15"), Coach(garmin_sync=sync), garmin_enabled=True, garmin_privacy_shown=True)
    assert await sim.job("sync") == "sent"
    assert "уже подтянулся" in sim.last().text and not labels([sim.last()])


async def test_morning_sync_silent_without_garmin(sims):
    sim = await sims(at(WED, "09:15"))
    assert await sim.job("sync") == "nothing"


async def test_morning_synced_text_keeps_evening_reminder(sims):
    sim = await sims(at(WED, "09:20"), Coach(garmin_sync=_SleepSync()), garmin_enabled=True, garmin_privacy_shown=True)
    assert "Синхронизация" in texts(await sim.say("синхронизировал"))
    sim.at("19:00")
    assert await sim.job("charge") == "sent"


async def test_garmin_privacy_shown_before_first_read(sims):
    calls: list[str] = []

    class Sync:
        async def refresh_recent(self, *a: Any, **k: Any) -> Any:
            calls.append("refresh")
            return None

    sim = await sims(at(WED, "12:00"), Coach(garmin_sync=Sync()), garmin_enabled=True,
                     garmin_privacy_shown=False)
    outs = await sim.say("/sync")
    assert calls == [] and ("данн" in texts(outs).lower())
    await sim.press("Понятно, читать")
    assert calls == ["refresh"]


# ---------------------------------------------------------------------------- исправления после ревью GPT


async def test_delete_requires_server_confirmation(sims):
    sim = await sims(at(WED, "12:00"))
    await sim.say("вес 85,6")
    # Подделанная или старая кнопка без серверного подтверждения ничего не удаляет
    for data in ("del:yes", "del:yes:deadbeef", "del:ask2:xyz"):
        await sim.callback(data)
        assert "удалил" not in sim.last().text.lower() or "ничего не удалил" in sim.last().text.lower()
        assert "Журнал удалён" not in sim.last().text
    assert await count(Checkin) >= 1
    await sim.callback("del:ask")
    _, step2 = sim.find_button("Да, удалить")
    await sim.callback("del:cancel")
    await sim.callback(step2)  # после отмены старая кнопка не работает
    assert "устарело" in sim.last().text
    await sim.say("удали все мои данные")
    await sim.press("Да, удалить")
    await sim.press("Удалить навсегда")
    assert "Журнал удалён" in sim.last().text


async def test_malformed_callbacks_do_not_crash(sims):
    sim = await sims(at(WED, "12:00"))
    for data in ("sc", "sc:physical:x", "fu:xyz:1", "fu:done", "act:1", "set:rem:evil", "set:delivery:max",
                 "fix:meas", "rm:meas:abc", "gsave:not-a-uuid", "gcancel:zzz", "plan:set", ":::"):
        await sim.callback(data)
        assert sim.last().text  # ответ есть, исключения нет
    async with session_scope() as s:
        assert "evil" not in (await repo.get_pref(s, "reminders") or {})
        assert await repo.get_pref(s, "delivery_mode") == "on"


async def test_garmin_cancel_and_disable_block_old_confirmation(sims):
    writer = FakeWriter()
    sim = await sims(at(WED, "09:30"), Coach(garmin_writer=writer), garmin_write_enabled=True)
    sid = await _gym_session(sim)
    await sim.callback(f"gprev:{sid}")
    _, save1 = sim.find_button("Сохранить в Garmin")
    await sim.press("Не надо")
    await sim.callback(save1)
    assert writer.created == []
    # Новый предпросмотр отменяет старый; выключение записи блокирует свежий
    await sim.callback(f"gprev:{sid}")
    _, save2 = sim.find_button("Сохранить в Garmin")
    await sim.callback(f"gprev:{sid}")
    _, save3 = sim.find_button("Сохранить в Garmin")
    await sim.callback(save2)
    assert "уже использовано или отменено" in sim.last().text
    async with session_scope() as s:
        await repo.set_pref(s, "garmin_write_enabled", False)
    await sim.callback(save3)
    assert "выключено" in sim.last().text and writer.created == []


async def test_unknown_writer_status_is_not_success(sims):
    class Odd(FakeWriter):
        async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
            self.created.append(payload)
            return {"status": "pending"}

    writer = Odd()
    sim = await sims(at(WED, "09:30"), Coach(garmin_writer=writer), garmin_write_enabled=True)
    sid = await _gym_session(sim)
    await sim.callback(f"gprev:{sid}")
    await sim.press("Сохранить в Garmin")
    assert "не подтвердил" in sim.last().text
    async with session_scope() as s:
        assert (await s.execute(select(Confirmation.status))).scalar_one() == "unknown"


async def test_finish_twice_creates_one_session(sims):
    sim = await sims(at(WED, "09:30"))
    await _gym_session(sim)
    await sim.press("Начал")
    await sim.callback("gym:finish")
    await sim.callback("gym:finish")
    await sim.say("закончил")
    assert await count(TrainingSession, TrainingSession.status == "done") == 1


async def test_skip_survives_next_message(sims):
    sim = await sims(at(WED, "12:00"))
    await sim.say("сегодня в зал не пойду, завал на работе")
    sim.wait(30)
    await sim.say("Оценки 8 8 8 8 2")
    async with session_scope() as s:
        plan = (await s.execute(select(DailyPlan).where(DailyPlan.is_current.is_(True)))).scalar_one()
    assert not plan.mode.startswith("gym")


async def test_clarify_dumbbells_is_not_body_weight(sims):
    sim = await sims(at(WED, "12:00"))
    await sim.say("70")
    await sim.say("это гантели")
    from app.storage.models import Measurement
    assert await count(Measurement) == 0


async def test_yesterday_food_and_scores_without_reply(sims):
    sim = await sims(at(WED, "12:00"))
    outs = await sim.say("вчера съел 2100 ккал и 140 белка")
    assert texts(outs).strip()
    async with session_scope() as s:
        snap = (await s.execute(select(FoodSnapshot))).scalar_one()
    assert snap.local_date == TUE
    outs = await sim.say("вчерашние оценки 5 5 5 5 5")
    assert texts(outs).strip()


async def test_reminder_time_change_applies_without_restart(sims):
    sim = await sims(at(WED, "09:15"))
    async with session_scope() as s:
        rem = dict(await repo.get_pref(s, "reminders"))
        rem["briefing"] = dict(rem["briefing"], time="10:40")
        await repo.set_pref(s, "reminders", rem)
    assert ("briefing", "sent") not in await sim.jobs.catch_up()
    sim.at("10:41")
    assert ("briefing", "sent") in await sim.jobs.catch_up()
    assert await sim.jobs.catch_up() == []  # слот уже занят — дубля нет


async def test_unknown_delivery_mode_sends_nothing(sims):
    sim = await sims(at(WED, "09:15"), delivery_mode="ON ")
    assert await sim.job("briefing") == "delivery off"
    assert sim.outbox_log == []


async def test_server_error_on_send_is_unknown(sims):
    from aiogram.exceptions import TelegramServerError
    from aiogram.methods import SendMessage

    sim = await sims(at(WED, "09:15"))
    sim.fail_next_send = TelegramServerError(method=SendMessage(chat_id=1, text="x"), message="Bad Gateway")
    assert await sim.job("briefing") == "unknown"
    assert "briefing" not in dict(await sim.jobs.catch_up())


async def test_pending_slot_is_freed_after_crash(sims):
    from app.jobs import outbox

    sim = await sims(at(WED, "09:15"))
    async with session_scope() as s:
        s.add(Outbox(owner_id=sim.owner_id, local_date=WED, event_type="briefing", slot="main", status="pending"))
    await outbox.recover_after_restart()
    assert ("briefing", "sent") in await sim.jobs.catch_up()


async def test_handler_error_tells_owner_to_retry(sims):
    class Boom(Coach):
        async def handle_text(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("db down")

    sim = await sims(at(WED, "12:00"), Boom())
    outs = await sim.say("вес 85")
    assert "пошло не так" in texts(outs)


async def test_briefing_keeps_agreed_plan(sims):
    sim = await sims(at(WED, "08:00"))
    await sim.say("иду в зал, есть 45 минут")  # план зала, договорённость agreed
    async with session_scope() as s:
        before = (await s.execute(select(DailyPlan).where(DailyPlan.is_current.is_(True)))).scalar_one()
        s.add(MetricSample(metric="body_battery_morning", value=Decimal(10), metric_date=WED,
                           source="garmin", completeness="complete"))
    sim.at("09:15")
    assert await sim.job("briefing") == "sent"
    async with session_scope() as s:
        after = (await s.execute(select(DailyPlan).where(DailyPlan.is_current.is_(True)))).scalar_one()
    assert after.id == before.id


async def test_stale_accept_button_does_not_accept_new_plan(sims):
    sim = await sims(at(WED, "12:00"))
    await sim.say("Оценки 2 3 3 3 9")
    _, old_accept = sim.find_button("Отдыхаю")
    await sim.say("Сил уже 8, иду в зал")
    await sim.callback(old_accept)
    assert "изменился" in sim.last().text


async def test_garmin_save_refuses_cancelled_session(sims):
    writer = FakeWriter()
    sim = await sims(at(WED, "09:30"), Coach(garmin_writer=writer), garmin_write_enabled=True)
    sid = await _gym_session(sim)
    await sim.callback(f"gprev:{sid}")
    _, save = sim.find_button("Сохранить в Garmin")
    async with session_scope() as s:
        (await s.get(TrainingSession, sid)).status = "cancelled"
    await sim.callback(save)
    assert writer.created == [] and "изменился" in sim.last().text


def echo_provider(prefs: dict[str, Any]) -> Any:
    class P:
        async def chat(self, **k: Any) -> ChatReply:
            return ChatReply("Нормально, Владелец. Как самочувствие?")

    return P()


async def test_free_text_uses_model_answer(sims):
    sim = await sims(at(WED, "10:00"), Coach(provider_factory=echo_provider), model_enabled=True)
    await sim.say("Как дела сейчас бро")
    assert sim.last().text == "Нормально, Владелец. Как самочувствие?"
    async with session_scope() as s:
        turns = [t.text for t in await repo.recent_turns(s, 2)]
    assert "Нормально, Владелец. Как самочувствие?" in turns


async def test_free_text_model_down_keeps_history_clean(sims):
    sim = await sims(at(WED, "10:00"), Coach(provider_factory=broken_provider), model_enabled=True)
    await sim.say("Как дела сейчас бро")
    assert "без модели" in sim.last().text
    async with session_scope() as s:
        turns = [t.text for t in await repo.recent_turns(s, 6)]
    assert not any("Ответь коротко" in t for t in turns)


def photo_provider(seen: dict[str, Any]) -> Any:
    def factory(prefs: dict[str, Any]) -> Any:
        class P:
            async def describe_photo(self, **k: Any) -> str:
                seen.update(k)
                return "Вижу лосось с картофелем и овощами — примерно 500–650 ккал."

            async def chat(self, **k: Any) -> ChatReply:
                seen.update(k)
                return ChatReply("Ок.")

        return P()

    return factory


async def test_photo_described_by_model_and_not_logged(sims):
    seen: dict[str, Any] = {}
    sim = await sims(at(WED, "14:00"), Coach(provider_factory=photo_provider(seen)), model_enabled=True)
    async with session_scope() as s:
        r = await sim.coach.photo(s, b"\xff\xd8img", "Не записывай в память\nПросто скажи что увидел", now=sim.now)
    assert "лосось" in r.text
    assert seen["image"] == b"\xff\xd8img" and seen["facts"]["target"]["kcal"]
    async with session_scope() as s:
        turns = [t.text for t in await repo.recent_turns(s, 10)]
        n_food = (await s.execute(select(func.count()).select_from(FoodEntry))).scalar_one()
    assert not any("фото" in t or "лосось" in t for t in turns)
    assert n_food == 0


async def test_photo_kept_in_history_without_opt_out(sims):
    sim = await sims(at(WED, "14:00"), Coach(provider_factory=photo_provider({})), model_enabled=True)
    async with session_scope() as s:
        await sim.coach.photo(s, b"img", "обед", now=sim.now)
    async with session_scope() as s:
        turns = [t.text for t in await repo.recent_turns(s, 10)]
    assert "[фото] обед" in turns


async def test_photo_without_model_explains(sims):
    sim = await sims(at(WED, "14:00"))
    async with session_scope() as s:
        r = await sim.coach.photo(s, b"img", "", now=sim.now)
    assert "модел" in r.text and "не храню" in r.text


async def test_free_text_gets_capabilities(sims):
    seen: dict[str, Any] = {}
    sim = await sims(at(WED, "10:00"), Coach(provider_factory=photo_provider(seen)), model_enabled=True)
    await sim.say("Как дела сейчас бро")
    assert seen["facts"]["capabilities"]


# ---------------------------------------------------------------------------- правки занятия словами


async def planned_now() -> dict[str, Any]:
    async with session_scope() as s:
        sess = (await s.execute(select(TrainingSession).where(TrainingSession.status.in_(("planned", "active")))
                                .order_by(TrainingSession.id.desc()).limit(1))).scalar_one()
        plan = (await s.execute(select(DailyPlan).where(DailyPlan.is_current.is_(True), DailyPlan.local_date == sess.local_date)
                                )).scalar_one()
        assert plan.payload["session"] == sess.planned  # план дня и занятие не расходятся
        return dict(sess.planned)


async def test_owner_edits_workout(sims):
    """Живой случай 23.12: просьбу про 4 подхода и пару упражнений бот пропустил мимо ушей."""
    sim = await sims(at(WED, "03:40"))
    outs = await sim.say("Составь тренировку")
    assert "Тренировка на 60 минут" in texts(outs)  # без оценок — обычный зал, а не «на всякий случай лёгкий»
    before = await planned_now()
    outs = await sim.say("Сегодня есть полтора часа\nДавай добавим по 4 подхода и еще пару упражнений")
    after = await planned_now()
    assert after["sets"] == 4 and len(after["exercises"]) >= len(before["exercises"]) + 2
    assert "Тренировка на 90 минут" in texts(outs) and "По 4 подхода" in texts(outs) and "Добавил" in texts(outs)
    # правки переживают утренние оценки и не удваиваются
    sim.at("11:00")
    await sim.say("Оценки 7 7 7 7 3")
    outs = await sim.say("иду в зал")
    again = await planned_now()
    assert again["sets"] == 4 and sorted(after["exercises"]) == sorted(again["exercises"])
    # «отдых 2 минуты» — это не две минуты на зал
    await sim.say("отдых 2 минуты")
    now = await planned_now()
    assert now["rest_s"] == 120 and now["minutes"] == again["minutes"]


async def test_edit_questions_and_buttons(sims):
    sim = await sims(at(WED, "12:00"))
    await sim.say("Оценки 7 7 7 7 3")
    outs = await sim.say("убери тягу")
    assert "Что именно убрать?" in texts(outs)
    await sim.press("горизонтальная тяга")
    assert "row" not in (await planned_now())["exercises"]
    outs = await sim.say("добавь тягу к подбородку")
    assert "Не нашёл в моём наборе" in texts(outs)
    outs = await sim.say("замени сгибание ног сидя на бицепс")
    assert "barbell_curl" in (await planned_now())["exercises"]
    await sim.say("закончил")
    n = await count(TrainingSession)
    assert "уже сделана" in texts(await sim.say("добавь бицепс")) and await count(TrainingSession) == n


async def test_owner_decides_against_advice(sims):
    """Совет остаётся советом: сил мало — бот предлагает вариант легче, но в зал пускает."""
    sim = await sims(at(WED, "12:00"))
    assert "лёгкий зал" in texts(await sim.say("Оценки 3 5 5 5 5"))
    outs = await sim.say("иду в зал")
    assert "не советую" not in texts(outs) and "повторов" in texts(outs)
    outs = await sim.say("сделай обычную тренировку")
    assert "По 3 подхода" in texts(outs) and "сбавь веса" in texts(outs)
    # вечернее «сил нет» — новое слово владельца, прежнее решение не держим
    assert "По 3 подхода" not in texts(await sim.say("сил нет"))
    async with session_scope() as s:
        plan = (await s.execute(select(DailyPlan).where(DailyPlan.is_current.is_(True)))).scalar_one()
        assert plan.mode != "gym"
    # день без зала — тоже не отказ
    sim.at("12:00", days=1)
    await sim.say("Оценки 7 7 7 7 3")
    outs = await sim.say("составь тренировку")
    assert "не советую" not in texts(outs) and "По 3 подхода" in texts(outs)


async def test_pain_stays_a_hard_limit(sims):
    sim = await sims(at(WED, "12:00"))
    await sim.say("Оценки 7 7 7 7 3")
    await sim.say("болит колено")
    outs = await sim.say("давай по 5 подходов")
    assert "дискомфорт" in texts(outs)
    assert "Остановимся" in texts(await sim.say("боль в груди"))
    assert "повторов" not in texts(await sim.say("иду в зал"))


async def test_allowed_exercises_from_profile(sims):
    sim = await sims(at(WED, "12:00"))
    async with session_scope() as s:
        await repo.new_profile_version(s, WED, {"allowed_exercises": ["leg_press_short", "leg_extension"]}, "тест")
    await sim.say("Оценки 7 7 7 7 3")
    await sim.say("составь тренировку на ноги")
    assert "leg_press_short" in (await planned_now())["exercises"]
    await sim.say("болит колено")  # разрешение не действует, пока есть дискомфорт
    await sim.say("иду в зал")
    assert not {"leg_press_short", "leg_extension"} & set((await planned_now())["exercises"])


async def test_yesterday_workout_changes_today(sims):
    sim = await sims(at(WED, "12:00"))
    await sim.say("Оценки 7 7 7 7 3")
    outs = await sim.say("Вчера качал грудь, спину, плечи и бицепс\nНапиши тренировку с учётом этого")
    assert "другие мышцы" in texts(outs)
    from app.training.edit import group_of
    assert {group_of(k) for k in (await planned_now())["exercises"]} == {"legs", "core"}
    assert await count(ExerciseSet) == 0  # рассказ в журнал не пишем


async def test_model_finds_exercise_name(sims):
    asked: list[dict[str, Any]] = []

    def factory(prefs: Any) -> Any:
        class P:
            async def chat(self, **k: Any) -> None:
                return None

            async def extract(self, **k: Any) -> dict[str, Any]:
                asked.append(k)
                return {"add": ["hyperextension"], "remove": [], "not_found": []}

        return P()

    sim = await sims(at(WED, "12:00"), Coach(provider_factory=factory), model_enabled=True)
    await sim.say("Оценки 7 7 7 7 3")
    outs = await sim.say("добавь разгибания спины на тренажёре")
    assert "hyperextension" in (await planned_now())["exercises"] or not asked, texts(outs)
    outs = await sim.say("добавь тренажёр для поясницы")
    assert asked and "hyperextension" in (await planned_now())["exercises"]


async def test_new_focused_workout_is_not_described_as_edit(sims):
    sim = await sims(at(WED, "12:00"))
    await sim.say("Оценки 7 7 7 7 3")
    outs = texts(await sim.say("Напиши тренировку на ноги"))
    assert "Тренировка на ноги." in outs and "обавил" not in outs and "убрал" not in outs
    # а правка показанного плана по-прежнему называет изменения
    assert "Добавил: " in texts(await sim.say("добавь бицепс"))


def gym_in_september() -> GarminActivity:
    return GarminActivity(
        garmin_id="5", activity_type="strength_training", name="Город Силовая", local_date=date(2026, 9, 15),
        start_at=datetime(2026, 9, 15, 17, 21, tzinfo=timezone.utc), duration_s=3537, calories=433,
        details={"avg_hr": 114, "max_hr": 146, "exercises": [
            {"category": "BENCH_PRESS", "sets": 7, "reps": 56, "max_kg": None},
            {"category": "UNKNOWN", "sets": 11, "reps": 97, "max_kg": None}]})


async def test_last_workout_is_visible(sims):
    seen: dict[str, Any] = {}
    sim = await sims(at(WED, "10:05"), Coach(provider_factory=photo_provider(seen)), model_enabled=True)
    async with session_scope() as s:
        s.add(gym_in_september())
    await sim.say("Что скажешь по последней доступной тренировке?")
    line = seen["facts"]["past_workouts"]["garmin_от_новых_к_старым"][0]
    assert "15 сентября (99 дней назад), силовая, 59 минут" in line
    assert "Жим от груди — 7 подходов, 56 повторов" in line and "Веса в Garmin не записаны" in line
    assert "Город" not in str(seen["facts"])


async def test_last_workout_without_model(sims):
    sim = await sims(at(WED, "10:05"))
    assert "пока не вижу" in texts(await sim.say("Что скажешь по последней тренировке?"))
    async with session_scope() as s:
        s.add(gym_in_september())
    outs = texts(await sim.say("Что скажешь по последней тренировке?"))
    assert "15 сентября" in outs and "новых тренировок в Garmin нет" in outs


async def test_denied_workout_frees_muscles(sims):
    sim = await sims(at(WED, "12:00"))
    await sim.say("Оценки 7 7 7 7 3")
    await sim.say("Вчера качал грудь, спину, плечи и бицепс\nНапиши тренировку с учётом этого")
    outs = texts(await sim.say("Сделай по 4 подхода. Прошлой тренировки не было, это фейк"))
    now = await planned_now()
    assert "не учитываю" in outs and "chest_press" in now["exercises"] and now["sets"] == 4


async def test_remake_keeps_owner_sets_and_shows_list(sims):
    sim = await sims(at(WED, "12:00"))
    await sim.say("Оценки 7 7 7 7 3")
    await sim.say("составь тренировку")
    await sim.say("по 4 подхода")
    await sim.say("добавь бицепс")
    outs = texts(await sim.say("составь тренировку"))
    now = await planned_now()
    assert now["sets"] == 4 and "barbell_curl" not in now["exercises"] and "\n• " in outs
    shown = texts(await sim.say("Окей, дай списком что делаем"))
    assert shown.count("\n• ") == len(now["exercises"]) and "По 4 подхода" in shown
    await sim.say("составь тренировку с нуля")
    assert (await planned_now())["sets"] == 3


async def test_model_limit_is_named(sims):
    def tired(prefs: Any) -> Any:
        class P:
            exhausted = True

            async def chat(self, **k: Any) -> None:
                return None

        return P()

    sim = await sims(at(WED, "10:05"), Coach(provider_factory=tired), model_enabled=True)
    outs = texts(await sim.say("Как дела сейчас бро"))
    assert "лимит свободных ответов кончился" in outs and "Не уверен" not in outs


async def test_model_knows_history_is_cut(sims):
    seen: dict[str, Any] = {}
    sim = await sims(at(WED, "10:05"), Coach(provider_factory=photo_provider(seen)), model_enabled=True)
    async with session_scope() as s:
        for i in range(12):
            s.add(GarminActivity(garmin_id=str(i), activity_type="cycling", local_date=date(2026, 8, 1 + i), duration_s=3600))
    await sim.say("А до этого что было?")
    past = seen["facts"]["past_workouts"]
    assert len(past["garmin_от_новых_к_старым"]) == 10 and "10 из загруженных 12" in past["это_не_вся_история"]


# ---------------------------------------------------------------------------- живой разговор (24.12)

THU = date(2026, 12, 24)


class Talker:
    """Модель по сценарию: отдаёт заготовленные ответы и запоминает, что ей показали."""

    def __init__(self, *replies: ChatReply) -> None:
        self.replies, self.asked = list(replies), []

    def __call__(self, prefs: Any) -> Any:
        return self

    async def chat(self, **k: Any) -> ChatReply | None:
        self.asked.append(k)
        return self.replies.pop(0) if self.replies else None

    async def phrase(self, **k: Any) -> None:
        return None


async def eaten() -> tuple[int | None, int | None]:
    async with session_scope() as s:
        c = await Coach().ctx(s, at(THU, "20:00"))
        e = (await Coach()._day_total(c, THU)).eaten
        return (int(e.kcal) if e.kcal is not None else None, int(e.protein_g) if e.protein_g is not None else None)


async def test_snack_is_added_to_the_day(sims):
    talk = Talker(ChatReply("Сушки — это почти чистые углеводы.", [
        {"type": "food_add", "name": "сушки 50 г", "kcal": 190, "protein_g": 5, "approx": True}]))
    sim = await sims(at(THU, "15:00"), Coach(provider_factory=talk), model_enabled=True)
    await sim.say("итого 1250 ккал и 70 г белка")  # короткая команда: модель не нужна
    assert not talk.asked and await eaten() == (1250, 70)
    out = texts(await sim.say("Съел 50 грамм сушек, прибавь"))
    assert "почти чистые углеводы" in out
    assert "✓ Записал: сушки 50 г — примерно 190 ккал и 5 г белка." in out and "Всего за сегодня: 1440 ккал и 75 г белка" in out
    assert await eaten() == (1440, 75)
    # модель видела и прошлые реплики, и уже записанное
    assert "итого 1250 ккал и 70 г белка" in [t for _, t in talk.asked[0]["history"]]
    assert "1250 ккал" in talk.asked[0]["facts"]["еда_сегодня"]["всего"]


async def test_rules_add_small_number_instead_of_replacing(sims):
    sim = await sims(at(THU, "15:00"))
    await sim.say("1250 и 70 белка")
    assert await eaten() == (1250, 70)
    out = texts(await sim.say("150 ккал 0 белка запиши"))
    assert await eaten() == (1400, 70) and "Прибавил" in out
    await sim.say("итого 150 ккал и 0 г белка")  # подсказанная ботом фраза действительно работает
    assert await eaten() == (150, 0)


async def test_food_delete_restores_previous_numbers(sims):
    talk = Talker(ChatReply("Понял.", [{"type": "food_total", "kcal": 150, "protein_g": 0}]))
    sim = await sims(at(THU, "15:00"), Coach(provider_factory=talk), model_enabled=True)
    await sim.say("итого 1250 ккал и 70 г белка")
    await sim.say("ну запиши 150 то что выше")
    assert await eaten() == (150, 0)
    rows = (await _food_rows())
    talk.replies.append(ChatReply("Поправил.", [{"type": "food_delete", "id": f"s{rows[-1]}"}]))
    out = texts(await sim.say("не то, верни как было"))
    assert "✓ Убрал" in out and await eaten() == (1250, 70)


async def _food_rows() -> list[int]:
    async with session_scope() as s:
        return list((await s.execute(select(FoodSnapshot.id).where(FoodSnapshot.superseded.is_(False))
                                     .order_by(FoodSnapshot.id))).scalars())


async def test_button_says_what_was_marked_and_stays_in_history(sims):
    talk = Talker(ChatReply("Вчерашнюю прогулку."))
    sim = await sims(at(WED, "20:00"), Coach(provider_factory=talk), model_enabled=True)
    async with session_scope() as s:
        s.add(Commitment(due_date=WED, kind="walk", text="прогулка 15 минут", status="agreed"))
    sim.at("09:15", days=1)
    await sim.job("briefing")
    assert "Прогулка была" in labels([sim.last()]) and "Да" not in labels([sim.last()])
    out = texts(await sim.press("Прогулка была"))
    assert "за вчера" in out and "прогулка 15 минут" in out and "сделано" in out
    await sim.say("Что отметил?")
    said = [t for _, t in talk.asked[-1]["history"]]
    assert "[кнопка] Прогулка была" in said and any("прогулка 15 минут" in t for t in said)
    assert any("Вчера по плану была прогулка" in t for t in said)  # сама сводка тоже в истории


async def test_day_off_with_energy_offers_gym(sims):
    sim = await sims(at(THU, "12:00"))
    outs = await sim.say("Оценки 9 8 8 9 3")
    assert "Предлагаю зал" in texts(outs) and "Иду в зал" in labels(outs)
    async with session_scope() as s:  # предложение, а не обещание: завтра за пропуск не спросят
        assert not (await s.execute(select(Commitment).where(Commitment.kind == "gym"))).scalars().all()
    outs = await sim.press("Иду в зал")
    assert "\n• " in texts(outs) and "не советую" not in texts(outs)
    async with session_scope() as s:
        assert (await s.execute(select(Commitment).where(Commitment.kind == "gym"))).scalar_one().status == "agreed"


async def test_menu_gym_opens_workout_on_day_off(sims):
    sim = await sims(at(THU, "12:00"))
    outs = await sim.say("Зал")
    assert "\n• " in texts(outs) and "Начал" in labels(outs)
    outs = await sim.say("есть 120 минут")
    assert "Тренировка на 120 минут" in texts(outs) and "\n• " in texts(outs)


async def test_model_workout_goes_through_code(sims):
    talk = Talker(ChatReply("Погнали.", [{"type": "workout", "minutes": 120, "add": ["barbell_curl"]}]))
    sim = await sims(at(THU, "12:00"), Coach(provider_factory=talk), model_enabled=True)
    outs = await sim.say("слушай, а давай всё-таки сегодня потренируемся часа два и бицепс туда")
    sp = await planned_now()
    assert texts(outs).startswith("Погнали.") and "barbell_curl" in sp["exercises"] and sp["minutes"] == 120
    assert "Начал" in labels(outs)


async def test_bad_action_does_not_spoil_the_rest(sims):
    talk = Talker(ChatReply("Ок.\n✓ Записал: борщ — 900 ккал.", [
        {"type": "weight", "value": 9000}, {"type": "launch"}, {"type": "sleep", "hours": 7.5}]))
    sim = await sims(at(THU, "12:00"), Coach(provider_factory=talk), model_enabled=True)
    out = texts(await sim.say("в общем вешу я 9000, а поспал семь с половиной"))
    assert "борщ" not in out and "✓ Записал сон: 7,5 ч." in out and "Не получилось записать: вес" in out
    async with session_scope() as s:
        row = (await s.execute(select(Checkin).where(Checkin.local_date == THU))).scalar_one()
        assert row.sleep_hours == Decimal("7.5")


async def test_false_claim_is_corrected(sims):
    sim = await sims(at(THU, "12:00"), Coach(provider_factory=Talker(ChatReply("Записал, красавчик."))), model_enabled=True)
    assert "ничего не записано" in texts(await sim.say("ну как тебе мой обед сегодня, норм?"))


async def test_messages_are_answered_in_turn(sims):
    """Два сообщения подряд: второе должно видеть первое и ответ на него."""
    import asyncio

    class Slow(Talker):
        async def chat(self, **k: Any) -> ChatReply | None:
            await asyncio.sleep(0.05)
            return await super().chat(**k)

    talk = Slow(ChatReply("Первый ответ."), ChatReply("Второй ответ."))
    sim = await sims(at(THU, "12:00"), Coach(provider_factory=talk), model_enabled=True)
    await asyncio.gather(sim.say("слушай, как думаешь, сушки это вредно?"), sim.say("ну и сколько их можно за день-то?"))
    second = [t for _, t in talk.asked[1]["history"]]
    assert "Первый ответ." in second and len(talk.asked) == 2


async def test_skip_in_talk_does_not_push_a_walk(sims):
    talk = Talker(ChatReply("Отдыхай.", [{"type": "skip_workout"}]))
    sim = await sims(at(WED, "18:00"), Coach(provider_factory=talk), model_enabled=True)
    await sim.say("Оценки 6 6 6 6 4")
    out = texts(await sim.say("да ну его, не хочу я никуда сегодня идти"))
    assert "✓ Зал на сегодня снял." in out and "прогул" not in out
