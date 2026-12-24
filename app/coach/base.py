"""Общие типы тренера: ответ, контекст дня, мелкие помощники для текста и кнопок."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.storage.models import DailyPlan


@dataclass
class Reply:
    text: str
    buttons: list[list[tuple[str, str]]] = field(default_factory=list)
    link: tuple[str, int | None, date] | None = None  # (entity, id, date) для привязки ответа
    use_model: bool = False
    facts: dict[str, Any] = field(default_factory=dict)
    document: tuple[str, bytes] | None = None
    extra: list["Reply"] = field(default_factory=list)
    remembered: bool = False  # текст уже в истории диалога


@dataclass
class Ctx:
    s: AsyncSession
    now: datetime
    today: date
    prefs: dict[str, Any]
    profile: dict[str, Any]
    model_down: bool = False  # модель на это сообщение уже не ответила, второй раз не ждём
    limit_reached: bool = False  # не ответила, потому что кончился дневной лимит


@dataclass
class Replan:
    """Итог пересчёта дня: при go в text лежит тренировка или объяснение, почему её нет."""

    plan: DailyPlan
    prev: DailyPlan | None
    note: str = ""
    load: str = ""
    text: str = ""
    buttons: list[list[tuple[str, str]]] = field(default_factory=list)


def btn(label: str, data: str) -> tuple[str, str]:
    return (label, data[:64])


def glue(parts: list[str]) -> str:
    """Короткие фразы — в строку, список — отдельным абзацем."""
    out = ""
    for x in parts:
        if x:
            out += (("\n\n" if "\n" in x or "\n" in out else " ") if out else "") + x
    return out
