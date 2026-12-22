"""Сборка тренера из настроек: модель и Garmin подключаются только при включённых флагах."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.coach.service import Coach
from app.config import Settings


@dataclass
class Parts:
    coach: Coach
    closers: list[Callable[[], Awaitable[Any]]] = field(default_factory=list)

    async def aclose(self) -> None:
        for close in self.closers:
            try:
                await close()
            except Exception:  # noqa: BLE001
                pass


def build(settings: Settings) -> Parts:
    # Модель и Garmin подключаются отдельным модулем (app/ai, app/garmin).
    return Parts(Coach())
