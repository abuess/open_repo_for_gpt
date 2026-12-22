"""Небольшие общие запросы к БД, которые нужны многим модулям."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.storage.models import ChatTurn, DialogState, MessageLink, Preference, ProfileVersion

DEFAULT_PREFS: dict[str, Any] = {
    "delivery_mode": "off",  # off | log | on
    "model_enabled": False,
    "garmin_enabled": False,
    "garmin_write_enabled": False,
    "pause_until": None,  # ISO-дата, до которой бот молчит по своей инициативе
    "reminders": {
        "sync": {"enabled": True, "time": "09:15"},
        "briefing": {"enabled": True, "time": "11:00"},
        "charge": {"enabled": True, "time": "19:00"},
        "nudge": {"enabled": False, "time": "12:30"},
        "pregym": {"enabled": False, "time": "18:30"},
        "sleep": {"enabled": False, "time": "23:00"},
    },
    "onboarded": False,
    "privacy_shown": False,
    "garmin_privacy_shown": False,
}


async def get_pref(s: AsyncSession, key: str) -> Any:
    row = await s.get(Preference, key)
    if row is None:
        return DEFAULT_PREFS.get(key)
    return row.value.get("v")


async def set_pref(s: AsyncSession, key: str, value: Any) -> None:
    stmt = insert(Preference).values(key=key, value={"v": value})
    stmt = stmt.on_conflict_do_update(index_elements=[Preference.key], set_={"value": {"v": value}})
    await s.execute(stmt)


async def all_prefs(s: AsyncSession) -> dict[str, Any]:
    out = dict(DEFAULT_PREFS)
    for row in (await s.execute(select(Preference))).scalars():
        out[row.key] = row.value.get("v")
    return out


async def current_profile(s: AsyncSession, on: date) -> dict[str, Any]:
    row = (
        await s.execute(
            select(ProfileVersion)
            .where(ProfileVersion.valid_from <= on)
            .order_by(desc(ProfileVersion.valid_from), desc(ProfileVersion.id))
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        row = (
            await s.execute(select(ProfileVersion).order_by(ProfileVersion.valid_from).limit(1))
        ).scalar_one_or_none()
    return dict(row.data) if row else {}


async def new_profile_version(s: AsyncSession, valid_from: date, changes: dict[str, Any], reason: str) -> None:
    base = await current_profile(s, valid_from)
    base.update(changes)
    s.add(ProfileVersion(valid_from=valid_from, data=base, reason=reason))


async def get_state(s: AsyncSession, key: str, now: datetime | None = None) -> dict[str, Any] | None:
    row = await s.get(DialogState, key)
    if row is None:
        return None
    if row.expires_at is not None and now is not None and row.expires_at <= now:
        await s.delete(row)
        return None
    return dict(row.state)


async def set_state(s: AsyncSession, key: str, state: dict[str, Any], expires_at: datetime | None = None) -> None:
    stmt = insert(DialogState).values(key=key, state=state, expires_at=expires_at)
    stmt = stmt.on_conflict_do_update(
        index_elements=[DialogState.key], set_={"state": state, "expires_at": expires_at}
    )
    await s.execute(stmt)


async def clear_state(s: AsyncSession, key: str) -> None:
    row = await s.get(DialogState, key)
    if row is not None:
        await s.delete(row)


async def link_message(s: AsyncSession, message_id: int, entity: str, entity_id: int | None, d: date) -> None:
    stmt = insert(MessageLink).values(message_id=message_id, entity=entity, entity_id=entity_id, local_date=d)
    await s.execute(stmt.on_conflict_do_nothing())


async def get_link(s: AsyncSession, message_id: int) -> MessageLink | None:
    return await s.get(MessageLink, message_id)


CHAT_WINDOW = 40


async def remember_turn(s: AsyncSession, role: str, text: str, d: date) -> None:
    s.add(ChatTurn(role=role, text=text[:2000], local_date=d))


async def recent_turns(s: AsyncSession, limit: int = 8) -> list[ChatTurn]:
    rows = (await s.execute(select(ChatTurn).order_by(desc(ChatTurn.id)).limit(limit))).scalars().all()
    return list(reversed(rows))
