"""Точка входа: БД → импорт профиля → тренер → расписание → long polling."""

from __future__ import annotations

import asyncio
import logging
import re
import signal

from app import wiring
from app.config import Settings, get_settings
from app.domain import clock
from app.jobs import outbox
from app.jobs.scheduler import Jobs
from app.storage import bootstrap, repo
from app.storage.db import init_engine, session_scope
from app.storage.models import Preference
from app.telegram.bot import build_dispatcher, make_bot, send_reply, set_commands

log = logging.getLogger("coach")

_SECRET_PATTERNS = [
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),  # токен Telegram-бота
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{10,}"),
    re.compile(r'(?i)("?(?:access|refresh|id)_token"?\s*[:=]\s*"?)[^"\s,}]+'),
    re.compile(r"(?i)(code=)[^&\s]+"),
]


class RedactSecrets(logging.Filter):
    """Маскирует токены в любых сообщениях журнала, включая чужие библиотеки."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        red = msg
        for p in _SECRET_PATTERNS:
            red = p.sub(lambda m: (m.group(1) if m.groups() else "") + "***", red)
        if red != msg:
            record.msg, record.args = red, None
        return True


def setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.addFilter(RedactSecrets())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    # httpx пишет адреса запросов на INFO; там могут быть параметры OAuth.
    for noisy in ("httpx", "httpcore", "mcp", "apscheduler.executors.default"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


async def seed_prefs(settings: Settings) -> None:
    """Флаги окружения — потолок: выключенное в .env нельзя включить из бота.
    Включённое в .env становится стартовым значением, только если владелец его ещё не менял."""
    async with session_scope() as s:
        for key, env_on in (
            ("model_enabled", settings.model_enabled),
            ("garmin_enabled", settings.garmin_enabled),
            ("garmin_write_enabled", settings.garmin_write_enabled),
        ):
            stored = await s.get(Preference, key)
            if not env_on:
                if stored is not None and stored.value.get("v"):
                    await repo.set_pref(s, key, False)
            elif stored is None:
                await repo.set_pref(s, key, True)
        if await s.get(Preference, "delivery_mode") is None and settings.delivery_mode in ("off", "log", "on"):
            await repo.set_pref(s, "delivery_mode", settings.delivery_mode)


async def import_bootstrap(settings: Settings) -> str:
    path = settings.bootstrap_path
    if not path.exists():
        return "absent"
    try:
        data, sha = bootstrap.load(path)
    except (bootstrap.BootstrapError, OSError, ValueError) as e:
        log.error("bootstrap: файл не принят: %s", e)
        return "invalid"
    async with session_scope() as s:
        result = await bootstrap.apply(s, data, sha, clock.local_date(clock.now()))
    if result == "conflict":
        log.warning("bootstrap: версия %s уже импортирована с другим содержимым — пропускаю. "
                    "Чтобы применить правки, увеличьте version.", data.get("version"))
    else:
        log.info("bootstrap: %s (version %s)", result, data.get("version"))
    return result


async def run() -> None:
    setup_logging()
    settings = get_settings()
    clock.set_timezone(settings.timezone)
    init_engine(settings.database_url)

    await import_bootstrap(settings)
    await seed_prefs(settings)
    recovered = await outbox.recover_after_restart()
    if recovered:
        log.warning("outbox: %d сообщений в неясном статусе после рестарта, повторять не буду", recovered)

    if not settings.bot_token or not settings.owner_telegram_id:
        log.error("BOT_TOKEN или OWNER_TELEGRAM_ID не заданы — бот не запущен. Заполните deploy/.env.")
        await asyncio.Event().wait()  # контейнер живёт, чтобы можно было запускать tools и тесты

    parts = wiring.build(settings)
    coach = parts.coach
    bot = make_bot(settings.bot_token)
    dp = build_dispatcher(coach, settings.owner_telegram_id)

    async def sender(chat_id: int, reply: object) -> int | None:
        return await send_reply(bot, chat_id, reply)  # type: ignore[arg-type]

    jobs = Jobs(coach, settings.owner_telegram_id, sender)
    async with session_scope() as s:
        reminders = await repo.get_pref(s, "reminders") or repo.DEFAULT_PREFS["reminders"]
    jobs.start(reminders)
    try:
        caught = await jobs.catch_up()
        if caught:
            log.info("catch-up после старта: %s", caught)
    except Exception:
        log.exception("catch-up failed")

    try:
        await set_commands(bot)
    except Exception:
        log.exception("set_my_commands failed")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass

    polling = asyncio.create_task(
        dp.start_polling(bot, allowed_updates=["message", "callback_query"], handle_signals=False)
    )
    log.info("бот запущен")
    await asyncio.wait([polling, asyncio.create_task(stop.wait())], return_when=asyncio.FIRST_COMPLETED)
    log.info("останавливаюсь")
    if jobs.scheduler is not None:
        jobs.scheduler.shutdown(wait=False)
    await dp.stop_polling()
    await parts.aclose()
    await bot.session.close()


if __name__ == "__main__":
    asyncio.run(run())
