"""Симулятор переписки: настоящий диспетчер aiogram и тренер, поддельный Bot API и часы.

Нужен для тестов контрольных сценариев и для расшифровок, которые уходят на UX-проверку.
В Telegram ничего не отправляет.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, AsyncGenerator

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import TelegramMethod
from aiogram.types import CallbackQuery, Chat, InlineKeyboardMarkup, Message, Update, User

from app.coach.service import Coach, Reply
from app.domain import clock
from app.jobs.scheduler import Jobs
from app.storage import bootstrap
from app.storage.db import session_scope
from app.telegram.bot import build_dispatcher, inline, send_reply

OWNER_ID = 424242
STRANGER_ID = 777


@dataclass
class Out:
    message_id: int
    text: str
    buttons: list[list[tuple[str, str]]] = field(default_factory=list)
    at: datetime | None = None
    alert: bool = False


class FakeSession(BaseSession):
    def __init__(self, sim: "Sim") -> None:
        super().__init__()
        self.sim = sim

    async def close(self) -> None:
        return None

    async def stream_content(self, url: str, headers: dict[str, Any] | None = None, timeout: int = 30,
                             chunk_size: int = 65536, raise_for_status: bool = True) -> AsyncGenerator[bytes, None]:
        yield b""

    async def make_request(self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None) -> Any:
        name = type(method).__name__
        if name in ("SendMessage", "SendDocument"):
            mid = next(self.sim.ids)
            if name == "SendMessage":
                text = method.text  # type: ignore[attr-defined]
            else:
                doc = method.document  # type: ignore[attr-defined]
                text = f"[файл {getattr(doc, 'filename', 'document')}]"
                self.sim.documents.append(getattr(doc, "data", b""))
            markup = getattr(method, "reply_markup", None)
            buttons: list[list[tuple[str, str]]] = []
            if isinstance(markup, InlineKeyboardMarkup):
                buttons = [[(b.text, b.callback_data or "") for b in row] for row in markup.inline_keyboard]
            out = Out(mid, text, buttons, self.sim.now)
            self.sim.outbox_log.append(out)
            self.sim.transcript.append(("bot", out))
            if self.sim.fail_next_send:
                exc, self.sim.fail_next_send = self.sim.fail_next_send, None
                raise exc
            return Message(message_id=mid, date=self.sim.now,
                           chat=Chat(id=method.chat_id, type="private"), text=text)  # type: ignore[attr-defined]
        if name == "AnswerCallbackQuery":
            text = getattr(method, "text", None)
            if text:
                self.sim.transcript.append(("bot", Out(0, text, [], self.sim.now, alert=True)))
            return True
        return True


class Sim:
    """sim.at("09:15"); await sim.say("4 5 7 8 9"); await sim.press("Иду в зал")."""

    def __init__(self, start: datetime, coach: Coach | None = None, owner_id: int = OWNER_ID) -> None:
        self.now = clock.to_local(start)
        self.owner_id = owner_id
        self.coach = coach or Coach()
        self.ids = itertools.count(5000)
        self.update_ids = itertools.count(1)
        self.transcript: list[tuple[str, Any]] = []
        self.outbox_log: list[Out] = []
        self.documents: list[bytes] = []
        self.fail_next_send: Exception | None = None
        self.bot = Bot("123456:" + "A" * 35, session=FakeSession(self))
        self.dp = build_dispatcher(self.coach, owner_id)
        self.jobs = Jobs(self.coach, owner_id, self._send, now_fn=lambda: self.now)
        self._orig_now = clock.now

    # ------------------------------------------------------------------ время

    def __enter__(self) -> "Sim":
        clock.now = lambda: self.now  # type: ignore[assignment]
        return self

    def __exit__(self, *exc: Any) -> None:
        clock.now = self._orig_now  # type: ignore[assignment]

    def at(self, when: str | datetime, days: int = 0) -> None:
        """Перевести часы: «09:15» — сегодня (или через days дней), либо точное время."""
        if isinstance(when, datetime):
            self.now = clock.to_local(when)
            return
        h, m = map(int, when.split(":"))
        d = self.now.date() + timedelta(days=days)
        self.now = clock.at(d, clock.parse_hhmm(f"{h:02d}:{m:02d}"))

    def wait(self, minutes: int) -> None:
        self.now = self.now + timedelta(minutes=minutes)

    # ------------------------------------------------------------------ данные

    async def load_bootstrap(self, path: Path) -> str:
        data, sha = bootstrap.load(path)
        async with session_scope() as s:
            return await bootstrap.apply(s, data, sha, self.now.date())

    # ------------------------------------------------------------------ действия

    def _user(self, uid: int) -> User:
        return User(id=uid, is_bot=False, first_name="Владелец" if uid == self.owner_id else "Чужой")

    async def say(self, text: str, *, user_id: int | None = None, reply_to: Out | None = None,
                  update_id: int | None = None, sent_at: datetime | None = None) -> list[Out]:
        """Сообщение владельца (или чужого). sent_at — время отправки, если оно раньше получения."""
        uid = user_id or self.owner_id
        start = len(self.outbox_log)
        self.transcript.append(("user", text if not sent_at else f"{text}   (отправлено {clock.to_local(sent_at):%d.%m %H:%M})"))
        reply_msg = None
        if reply_to is not None:
            reply_msg = Message(message_id=reply_to.message_id, date=reply_to.at or self.now,
                                chat=Chat(id=uid, type="private"), text=reply_to.text)
        msg = Message(message_id=next(self.ids), date=sent_at or self.now, chat=Chat(id=uid, type="private"),
                      from_user=self._user(uid), text=text, reply_to_message=reply_msg)
        upd = Update(update_id=update_id if update_id is not None else next(self.update_ids), message=msg)
        await self.dp.feed_update(self.bot, upd)
        return self.outbox_log[start:]

    def last(self) -> Out:
        return self.outbox_log[-1]

    def find_button(self, label: str) -> tuple[Out, str]:
        for out in reversed(self.outbox_log):
            for row in out.buttons:
                for text, data in row:
                    if text == label or text.startswith(label) or data == label:
                        return out, data
        raise LookupError(f"кнопка «{label}» не найдена")

    async def press(self, label: str, *, user_id: int | None = None, update_id: int | None = None) -> list[Out]:
        out, data = self.find_button(label)
        self.transcript.append(("user", f"[кнопка: {label}]"))
        return await self.callback(data, out=out, user_id=user_id, update_id=update_id)

    async def callback(self, data: str, *, out: Out | None = None, user_id: int | None = None,
                       update_id: int | None = None) -> list[Out]:
        """Нажатие с произвольными данными (в том числе устаревшей или подделанной кнопкой)."""
        uid = user_id or self.owner_id
        out = out or (self.outbox_log[-1] if self.outbox_log else Out(1, "", [], self.now))
        start = len(self.outbox_log)
        cb = CallbackQuery(id=str(next(self.ids)), from_user=self._user(uid), chat_instance="sim", data=data,
                           message=Message(message_id=out.message_id, date=out.at or self.now,
                                           chat=Chat(id=uid, type="private"), text=out.text, reply_markup=inline(out.buttons)))
        upd = Update(update_id=update_id if update_id is not None else next(self.update_ids), callback_query=cb)
        await self.dp.feed_update(self.bot, upd)
        return self.outbox_log[start:]

    async def _send(self, chat_id: int, reply: Reply) -> int | None:
        return await send_reply(self.bot, chat_id, reply)

    async def job(self, kind: str) -> str:
        """Запустить задачу расписания «сейчас» (как это сделал бы APScheduler)."""
        self.transcript.append(("clock", f"[{self.now:%a %d.%m %H:%M}] задача {kind}"))
        res = await self.jobs.run(kind, self.now)
        self.transcript.append(("clock", f"   → {res}"))
        return res

    # ------------------------------------------------------------------ расшифровка

    def render(self) -> str:
        lines: list[str] = []
        for who, item in self.transcript:
            if who == "user":
                lines.append(f"Владелец: {item}")
            elif who == "clock":
                lines.append(item)
            else:
                prefix = "Бот (всплывашка)" if item.alert else f"Бот [{item.at:%H:%M}]"
                lines.append(f"{prefix}: {item.text}")
                for row in item.buttons:
                    lines.append("    " + "  ".join(f"[{t}]" for t, _ in row))
            lines.append("")
        return "\n".join(lines)
