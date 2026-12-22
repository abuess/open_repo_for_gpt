"""Прогон сценариев переписки на тестовой БД и печать расшифровок.

    docker compose run --rm coach python -m tools.simulate            # все сценарии
    docker compose run --rm coach python -m tools.simulate day1 food  # выбранные

Использует TEST_DATABASE_URL (база очищается!). В Telegram ничего не отправляет.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Awaitable, Callable

from app.domain import clock
from app.sim import Sim
from app.storage import db, repo
from app.storage.db import session_scope
from app.storage.models import Base, Commitment, GarminSync, MetricSample

BOOTSTRAP = Path(__file__).resolve().parents[1] / "coach.bootstrap.example.yaml"


def at(d: date, hhmm: str):  # noqa: ANN201
    return clock.at(d, clock.parse_hhmm(hhmm))


async def reset() -> None:
    eng = db.engine()
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)


async def prepare(start, **prefs) -> Sim:  # noqa: ANN001
    await reset()
    sim = Sim(start)
    sim.__enter__()
    await sim.load_bootstrap(BOOTSTRAP)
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


async def day1() -> Sim:
    """Раздел 1 ТЗ: тренировочная среда, утро → вечернее уточнение → зал → следующее утро."""
    tue, wed = date(2026, 12, 22), date(2026, 12, 23)
    sim = await prepare(at(tue, "20:00"))
    async with session_scope() as s:
        s.add(Commitment(due_date=tue, kind="walk", text="прогулка 15 минут", status="agreed"))
    sim.at("09:15", days=1)
    await sim.job("briefing")
    sim.wait(25)
    await sim.say("4 5 7 8 9. Спал 6 часов, вчера гулял минут 25. Сегодня на зал есть только полчаса.")
    sim.at("19:00")
    await sim.job("charge")
    sim.wait(10)
    await sim.say("Сил уже 7, чувствую себя нормально, иду в зал.")
    sim.wait(5)
    await sim.press("Начал")
    sim.wait(12)
    await sim.say("Жим 60×8, 60×8")
    sim.wait(8)
    await sim.say("тяга 50x10 50x9")
    sim.wait(10)
    await sim.say("готово, было тяжело, колено норм")
    sim.at("09:15", days=1)
    await sim.job("briefing")
    _ = wed
    return sim


async def evening_skip() -> Sim:
    """Утром план на зал, вечером «идти не буду», на следующий день — без вопроса про жим."""
    wed = date(2026, 12, 23)
    sim = await prepare(at(wed, "09:15"))
    await sim.job("briefing")
    await sim.say("6 6 7 7 5, спал 7,5")
    sim.at("18:40")
    await sim.say("идти не буду, завал на работе")
    sim.at("09:15", days=1)
    await sim.job("briefing")
    return sim


async def food() -> Sim:
    """Итоги питания, вопрос про ужин, замена итога, исправление."""
    wed = date(2026, 12, 23)
    sim = await prepare(at(wed, "15:30"))
    await sim.say("Пока 1450 ккал и 95 белка")
    sim.at("18:00")
    await sim.say("что на ужин?")
    sim.at("22:30")
    await sim.say("итого 1900 и 130")
    await sim.say("исправь последнее")
    return sim


async def interruptions() -> Sim:
    """Прерывания: еда посреди опроса, «70», исправление стресса, «вчера» после полуночи, сон, пауза."""
    wed = date(2026, 12, 23)
    sim = await prepare(at(wed, "09:15"))
    await sim.job("briefing")
    sim.wait(5)
    await sim.say("что поесть?")
    await sim.say("4 5 7 8 9")
    await sim.say("стресс всё-таки 7")
    sim.at("12:00")
    await sim.say("70")
    out = sim.last()
    if out.buttons:
        await sim.press(out.buttons[0][0][0])
    sim.at("21:00")
    await sim.say("Когда лечь?")
    await sim.say("завтра встаю в 7")
    sim.at("00:30", days=1)
    await sim.say("вчера гулял 30 минут")
    sim.at("10:00")
    await sim.say("пауза до понедельника")
    return sim


async def stale_garmin() -> Sim:
    """Контрольный сценарий: последняя полная сводка 18.12, 19.12 до 03:26, запрос 22.12."""
    d = date(2026, 12, 22)
    sim = await prepare(at(d, "09:15"), garmin_enabled=True, garmin_privacy_shown=True)
    async with session_scope() as s:
        s.add(GarminSync(category="daily", last_success_at=at(date(2026, 12, 19), "03:30"),
                         last_complete_date=date(2026, 12, 18)))
        s.add(MetricSample(metric="stress_avg", value=Decimal(96), metric_date=date(2026, 12, 19),
                           source="garmin", completeness="partial"))
    await sim.job("briefing")
    await sim.say("Сегодня")
    return sim


async def sunday() -> Sim:
    """Воскресный разбор с неполными данными (3 ночи из 7)."""
    sun = date(2026, 12, 27)
    sim = await prepare(at(sun, "09:15"), garmin_enabled=True, garmin_privacy_shown=True)
    async with session_scope() as s:
        for d, h in ((date(2026, 12, 21), 7), (date(2026, 12, 23), 6), (date(2026, 12, 25), 8)):
            s.add(MetricSample(metric="sleep_seconds", value=Decimal(h * 3600), metric_date=d,
                               source="garmin", completeness="complete"))
        for d, w in ((date(2026, 12, 15), "86.4"), (date(2026, 12, 22), "85.9"), (date(2026, 12, 25), "85.6")):
            from app.storage.models import Measurement

            s.add(Measurement(kind="weight", value=Decimal(w), unit="kg", local_date=d))
    await sim.job("briefing")
    return sim


async def menu() -> Sim:
    """Все пункты постоянного меню подряд, без данных."""
    wed = date(2026, 12, 23)
    sim = await prepare(at(wed, "11:00"))
    for item in ("Сегодня", "Зал", "Питание", "Сон", "Прогресс", "Настройки"):
        await sim.say(item)
    return sim


async def first_start() -> Sim:
    """Самое первое сообщение владельца."""
    await reset()
    sim = Sim(at(date(2026, 12, 23), "10:00"))
    sim.__enter__()
    await sim.load_bootstrap(BOOTSTRAP)
    await sim.say("/start")
    if sim.outbox_log and sim.last().buttons:
        await sim.press(sim.last().buttons[0][0][0])
    await sim.say("Доброе утро")
    return sim


SCENARIOS: dict[str, Callable[[], Awaitable[Sim]]] = {
    "first_start": first_start,
    "day1": day1,
    "evening_skip": evening_skip,
    "food": food,
    "interruptions": interruptions,
    "stale_garmin": stale_garmin,
    "sunday": sunday,
    "menu": menu,
}


async def main(names: list[str]) -> None:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        sys.exit("Нужен TEST_DATABASE_URL (тестовая база будет очищена).")
    db.init_engine(url)
    for name in names or list(SCENARIOS):
        fn = SCENARIOS[name]
        sim = await fn()
        sim.__exit__(None, None, None)
        print(f"===== {name}: {(fn.__doc__ or '').strip()}\n")
        print(sim.render())
    await db.engine().dispose()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
