"""Telegram: только личный чат владельца. Каждый update и callback проверяется по числовому ID.

Повтор того же update ничего не добавляет: update_id фиксируется в одной транзакции
с изменениями, которые он вызвал.
"""

from __future__ import annotations

import asyncio
import io
import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    TelegramObject,
    Update,
)
from aiogram.utils.chat_action import ChatActionSender
from sqlalchemy.dialects.postgresql import insert

from app.coach.service import MENU, Coach, Reply
from app.ai.provider import MAX_IMAGE_BYTES
from app.domain import clock
from app.storage import repo
from app.storage.db import session_scope
from app.storage.models import InboundEvent

log = logging.getLogger(__name__)

MENU_KB = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=MENU[0]), KeyboardButton(text=MENU[1]), KeyboardButton(text=MENU[2])],
        [KeyboardButton(text=MENU[3]), KeyboardButton(text=MENU[4]), KeyboardButton(text=MENU[5])],
    ],
    resize_keyboard=True,
    is_persistent=True,
)


def inline(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup | None:
    if not rows:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows]
    )


class OwnerOnly(BaseMiddleware):
    """Отбрасывает всё, что не от владельца или не из личного чата. Первый написавший владельцем не становится."""

    def __init__(self, owner_id: int) -> None:
        self.owner_id = owner_id

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        user = getattr(event, "from_user", None)
        chat = getattr(event, "chat", None) or getattr(getattr(event, "message", None), "chat", None)
        if user is None or user.id != self.owner_id or not self.owner_id:
            if isinstance(event, CallbackQuery):
                await event.answer("Недоступно.", show_alert=False)
            log.info("rejected update from non-owner")
            return None
        if chat is not None and chat.type != "private":
            return None
        return await handler(event, data)


async def _send_message(bot: Bot, chat_id: int, text: str, markup: Any) -> Any:
    """RetryAfter означает, что Telegram сообщение не принял, — один повтор после паузы безопасен."""
    try:
        return await bot.send_message(chat_id, text[:4096], reply_markup=markup)
    except TelegramRetryAfter as e:
        await asyncio.sleep(min(float(e.retry_after), 30.0))
        return await bot.send_message(chat_id, text[:4096], reply_markup=markup)


async def send_reply(bot: Bot, chat_id: int, reply: Reply, reply_to: int | None = None) -> int | None:
    """Отправка ответа на входящее сообщение. Возвращает message_id основного сообщения."""
    first_id = None
    if reply.text:
        msg = await _send_message(bot, chat_id, reply.text, inline(reply.buttons) or MENU_KB)
        first_id = msg.message_id
    if reply.document:
        name, blob = reply.document
        await bot.send_document(chat_id, BufferedInputFile(blob, filename=name))
    for extra in reply.extra:
        if extra and extra.text:
            await _send_message(bot, chat_id, extra.text, inline(extra.buttons) or MENU_KB)
    return first_id


def button_label(cb: CallbackQuery) -> str:
    """Надпись на нажатой кнопке."""
    markup = getattr(cb.message, "reply_markup", None)
    for row in getattr(markup, "inline_keyboard", None) or []:
        for b in row:
            if b.callback_data == cb.data:
                return b.text
    return ""


def build_dispatcher(coach: Coach, owner_id: int) -> Dispatcher:
    dp = Dispatcher()
    # Два сообщения подряд aiogram обрабатывает одновременно, и второе не видело бы первого. Отвечаем по очереди.
    turn = asyncio.Lock()
    router = Router()
    mw = OwnerOnly(owner_id)
    router.message.outer_middleware(mw)
    router.callback_query.outer_middleware(mw)

    async def _claim(s: Any, update_id: int | None) -> bool:
        if update_id is None:
            return True
        res = await s.execute(
            insert(InboundEvent).values(update_id=update_id).on_conflict_do_nothing().returning(InboundEvent.update_id)
        )
        return res.scalar_one_or_none() is not None

    @router.message(F.text)
    async def on_text(message: Message, event_update: Update, bot: Bot) -> None:
        sent_at = clock.to_local(message.date) if message.date else clock.now()
        src = message.reply_to_message
        async with turn, ChatActionSender.typing(bot=bot, chat_id=message.chat.id):
            async with session_scope() as s:
                if not await _claim(s, event_update.update_id):
                    return
                reply = await coach.handle_text(s, message.text or "", now=sent_at, reply_to=src.message_id if src else None,
                                                reply_text=(src.text or src.caption or "") if src else "")
            mid = await send_reply(bot, message.chat.id, reply)
            if mid and reply.link:
                async with session_scope() as s:
                    entity, eid, d = reply.link
                    await repo.link_message(s, mid, entity, eid, d)

    @router.message(F.photo)
    async def on_photo(message: Message, event_update: Update, bot: Bot) -> None:
        sent_at = clock.to_local(message.date) if message.date else clock.now()
        async with turn, ChatActionSender.typing(bot=bot, chat_id=message.chat.id):
            async with session_scope() as s:
                if not await _claim(s, event_update.update_id):
                    return
            # Самый крупный вариант, но не больше лимита модели. Фото живёт только в памяти этого вызова.
            sizes = [p for p in (message.photo or []) if not p.file_size or p.file_size <= MAX_IMAGE_BYTES]
            image = b""
            if sizes:
                try:
                    buf = await bot.download(sizes[-1], destination=io.BytesIO())
                    image = buf.getvalue() if buf is not None else b""
                except Exception:
                    log.warning("photo download failed", exc_info=True)
            async with session_scope() as s:
                reply = await coach.photo(s, image, message.caption or "", "image/jpeg", now=sent_at)
            await send_reply(bot, message.chat.id, reply)

    @router.message(F.voice | F.audio | F.video_note)
    async def on_voice(message: Message, event_update: Update, bot: Bot) -> None:
        async with session_scope() as s:
            if not await _claim(s, event_update.update_id):
                return
        await bot.send_message(message.chat.id, "Голосовые пока не понимаю — напиши текстом.", reply_markup=MENU_KB)

    @router.callback_query()
    async def on_callback(cb: CallbackQuery, event_update: Update, bot: Bot) -> None:
        now = clock.now()
        try:
            await cb.answer()  # сразу: иначе кнопка «крутится», пока ждём очереди или модель
        except Exception:  # noqa: BLE001
            log.warning("callback answer failed", exc_info=True)
        async with turn:
            async with session_scope() as s:
                if not await _claim(s, event_update.update_id):
                    return
                reply = await coach.handle_callback(s, cb.data or "", now=now, label=button_label(cb))
            if cb.message is not None:
                mid = await send_reply(bot, cb.message.chat.id, reply)
                if mid and reply.link:
                    async with session_scope() as s:
                        entity, eid, d = reply.link
                        await repo.link_message(s, mid, entity, eid, d)

    dp.include_router(router)

    @dp.errors()
    async def on_error(event: ErrorEvent, bot: Bot) -> bool:
        """aiogram ловит исключение сам и подтверждает update, поэтому без ответа сообщение
        пропало бы молча. Транзакция откатилась — говорим владельцу повторить."""
        log.error("update failed: %s", type(event.exception).__name__, exc_info=event.exception)
        upd = event.update
        chat_id = None
        if upd.message is not None and upd.message.from_user and upd.message.from_user.id == owner_id:
            chat_id = upd.message.chat.id
        elif upd.callback_query is not None and upd.callback_query.from_user.id == owner_id:
            chat_id = upd.callback_query.from_user.id
        if chat_id is not None:
            try:
                await bot.send_message(chat_id, "Что-то пошло не так при обработке. Проверь «Сегодня» и, "
                                                "если нужно, повтори сообщение.", reply_markup=MENU_KB)
            except Exception:  # noqa: BLE001
                log.warning("error notice not sent")
        return True

    return dp


def make_bot(token: str) -> Bot:
    return Bot(token, default=DefaultBotProperties(link_preview_is_disabled=True))


async def set_commands(bot: Bot) -> None:
    from aiogram.types import BotCommand

    await bot.set_my_commands([
        BotCommand(command="today", description="Сегодня"),
        BotCommand(command="gym", description="Зал"),
        BotCommand(command="food", description="Питание"),
        BotCommand(command="sleep", description="Сон"),
        BotCommand(command="progress", description="Прогресс"),
        BotCommand(command="settings", description="Настройки"),
        BotCommand(command="week", description="Отчёт за неделю"),
        BotCommand(command="sync", description="Обновить Garmin"),
        BotCommand(command="help", description="Что я понимаю"),
    ])
