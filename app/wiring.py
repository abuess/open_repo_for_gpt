"""Сборка тренера из настроек. Модель и Garmin подключаются, только если включены в .env
и есть файлы учётных данных; иначе тренер работает по правилам и ручному дневнику."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx

from app.coach.service import Coach
from app.config import Settings
from app.domain import clock
from app.storage.db import session_scope

log = logging.getLogger(__name__)


@dataclass
class Parts:
    coach: Coach
    closers: list[Callable[[], Awaitable[Any]]] = field(default_factory=list)
    status: dict[str, str] = field(default_factory=dict)

    async def aclose(self) -> None:
        for close in self.closers:
            try:
                await close()
            except Exception:  # noqa: BLE001
                pass


class GarminWriter:
    """Адаптер app.garmin.write к интерфейсу тренера: preview(spec) и create(payload).

    Каждое действие открывает свою MCP-сессию: запись редкая, держать соединение незачем."""

    def __init__(self, client_factory: Callable[[], Any]) -> None:
        self.client_factory = client_factory

    async def preview(self, spec: dict[str, Any]) -> Any:
        from app.garmin.write import preview_workout

        async with self.client_factory() as client:
            return await preview_workout(client, spec)

    async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        from app.garmin.write import Preview, create_workout

        exp = payload.get("expires_at")
        prev = Preview(
            spec=payload["spec"], token=payload["token"], summary_text="",
            expires_at=datetime.fromisoformat(exp) if exp else None,
            spec_param=payload.get("spec_param") or "workout",
            token_param=payload.get("token_param") or "confirmationToken",
        )
        async with self.client_factory() as client:
            res = await create_workout(client, prev, confirmed=True)
        status = res.status
        if status == "created" or (status == "uncertain" and res.workout_id):
            status = "saved"  # при неясном ответе нашли ровно одну новую тренировку — она и есть
        return {"status": status, "workout_id": res.workout_id, "message": res.message[:300],
                "candidates": res.candidates}


def build(settings: Settings) -> Parts:
    status: dict[str, str] = {}
    closers: list[Callable[[], Awaitable[Any]]] = []
    provider_factory = None
    garmin_sync = None
    garmin_writer = None

    # ---- модель
    if settings.model_enabled and settings.openai_credentials_path.exists():
        from app.ai.provider import DbModelBudget, SiwcProvider
        from app.ai.siwc import SiwcClient

        http = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0))
        closers.append(http.aclose)
        client = SiwcClient(settings.openai_credentials_path, settings.openai_host_id_path, http)
        budget = DbModelBudget(session_scope, settings.model_daily_budget)
        provider = SiwcProvider(client, settings.model_slug or None, budget)

        def provider_factory(prefs: dict[str, Any]) -> Any:  # noqa: ARG001
            return provider

        status["model"] = "siwc"
    elif settings.model_enabled:
        status["model"] = "нет файла учётных данных — работаю по правилам"
    else:
        status["model"] = "выключена в .env"
    if settings.paid_api_enabled:
        log.warning("PAID_API_ENABLED=1, но платный API не подключён: решение владельца не оформлено")

    # ---- Garmin
    if settings.garmin_enabled and settings.garmin_credentials_path.exists():
        from app.garmin.client import GarminMCP
        from app.garmin.oauth import GarminTokenStore
        from app.garmin.sync import GarminSync

        ghttp = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))
        closers.append(ghttp.aclose)
        store = GarminTokenStore(settings.garmin_credentials_path, ghttp)

        def client_factory() -> Any:
            return GarminMCP(store, settings.garmin_mcp_url)

        garmin_sync = GarminSync(client_factory, session_scope, today_fn=lambda: clock.local_date(),
                                 now_fn=lambda: datetime.now(timezone.utc))
        status["garmin"] = "подключён"
        if settings.garmin_write_enabled:
            garmin_writer = GarminWriter(client_factory)
            status["garmin_write"] = "разрешена"
    elif settings.garmin_enabled:
        status["garmin"] = "нет файла учётных данных"
    else:
        status["garmin"] = "выключен в .env"

    coach = Coach(provider_factory=provider_factory, garmin_sync=garmin_sync, garmin_writer=garmin_writer,
                  delivery_ceiling=settings.delivery_mode)
    log.info("сборка: %s", status)
    return Parts(coach, closers, status)
