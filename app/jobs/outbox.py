"""Исходящие инициативы бота. Слот (owner, local_date, event_type, slot) уникален, поэтому
повторный запуск планировщика не шлёт дубль. Неоднозначная отправка получает статус unknown
и вслепую не повторяется."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Awaitable, Callable

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert

from app.domain import clock
from app.storage.db import session_scope
from app.storage.models import Outbox

log = logging.getLogger(__name__)

Sender = Callable[[int, Any], Awaitable[int | None]]  # (chat_id, Reply) -> message_id


@dataclass
class Claimed:
    id: int
    owner_id: int
    message_id: int | None = None


async def prepare(owner_id: int, d: date, event_type: str, slot: str,
                  build: Callable[[Any], Awaitable[Any]]) -> tuple[Claimed, Any] | None:
    """Занять слот и подготовить сообщение в одной транзакции со всеми изменениями состояния,
    которые делает build(session). None — слот уже занят или сообщение не нужно."""
    async with session_scope() as s:
        res = await s.execute(
            insert(Outbox)
            .values(owner_id=owner_id, local_date=d, event_type=event_type, slot=slot, status="pending")
            .on_conflict_do_nothing()
            .returning(Outbox.id)
        )
        oid = res.scalar_one_or_none()
        if oid is None:
            return None
        reply = await build(s)
        if reply is None or not getattr(reply, "text", ""):
            await s.execute(update(Outbox).where(Outbox.id == oid).values(status="skipped", error="nothing to send"))
            return None
        await s.execute(update(Outbox).where(Outbox.id == oid).values(text=reply.text))
    return Claimed(oid, owner_id), reply


async def mark(oid: int, status: str, **fields: Any) -> None:
    async with session_scope() as s:
        await s.execute(update(Outbox).where(Outbox.id == oid).values(status=status, **fields))


async def deliver(claimed: Claimed, reply: Any, sender: Sender, mode: str) -> str:
    """mode: on — отправить; log — только записать текст; всё остальное — ничего не делать."""
    text = getattr(reply, "text", "") or ""
    if mode not in ("on", "log"):
        await mark(claimed.id, "skipped", text=text, error="delivery off")
        return "skipped"
    if mode == "log":
        await mark(claimed.id, "skipped", text=text, error="test mode")
        log.info("outbox[test] %s", text[:200])
        return "logged"
    await mark(claimed.id, "sending", text=text)
    try:
        mid = await sender(claimed.owner_id, reply)
    except TelegramRetryAfter as e:
        await mark(claimed.id, "failed", error=f"retry after {e.retry_after}")
        return "failed"
    except (TelegramNetworkError, TelegramServerError) as e:
        # Запрос мог дойти: повторять вслепую нельзя.
        await mark(claimed.id, "unknown", error=type(e).__name__)
        return "unknown"
    except TelegramAPIError as e:
        await mark(claimed.id, "failed", error=f"{type(e).__name__}: {getattr(e, 'message', '')}"[:300])
        return "failed"
    except Exception as e:  # noqa: BLE001 — неизвестная ошибка: ушло ли сообщение, неясно
        await mark(claimed.id, "unknown", error=type(e).__name__)
        log.exception("outbox send failed")
        return "unknown"
    claimed.message_id = mid
    await mark(claimed.id, "sent", telegram_message_id=mid, sent_at=datetime.now(clock.TZ))
    return "sent"


async def recover_after_restart() -> int:
    """После падения:
    - sending — неизвестно, ушло ли сообщение: помечаем unknown и не повторяем;
    - pending — до отправки дело не дошло: освобождаем слот, чтобы задача собралась заново,
      если её окно ещё открыто."""
    async with session_scope() as s:
        res = await s.execute(update(Outbox).where(Outbox.status == "sending").values(status="unknown"))
        await s.execute(delete(Outbox).where(Outbox.status == "pending"))
        return res.rowcount or 0


async def slot_state(owner_id: int, d: date, event_type: str, slot: str = "main") -> str | None:
    async with session_scope() as s:
        row = (
            await s.execute(
                select(Outbox.status).where(Outbox.owner_id == owner_id, Outbox.local_date == d,
                                            Outbox.event_type == event_type, Outbox.slot == slot)
            )
        ).scalar_one_or_none()
    return row
