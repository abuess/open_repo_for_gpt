"""Сохранение тренировки в Garmin через Geekist: предпросмотр → подтверждение владельца → создание.

`garmin_create_workout` вызывается не больше одного раза на предпросмотр. При таймауте или
обрыве исход неизвестен: ищем тренировку через `garmin_list_workouts` и возвращаем `uncertain`,
повторную запись не делаем.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.garmin.client import GarminCallError, Notice, ToolInfo, ToolResult
from app.garmin.normalize import parse_ts

log = logging.getLogger(__name__)

WRITE_SCOPE = "garmin:write"
REQUIRE_WRITE_TOOL = "garmin_require_write_access"
PREVIEW_TOOL = "garmin_preview_workout"
CREATE_TOOL = "garmin_create_workout"
LIST_WORKOUTS_TOOL = "garmin_list_workouts"

SPEC_KEYS = ("workout", "spec", "specification", "workoutSpec", "workout_spec", "normalizedWorkout")
TOKEN_KEYS = ("confirmation", "confirmationToken", "confirmation_token", "token", "previewToken", "preview_token")
EXPIRES_KEYS = ("expiresAt", "expires_at", "tokenExpiresAt", "confirmationExpiresAt")
SUMMARY_KEYS = ("summary", "summaryText", "summary_text", "preview", "description", "humanReadable")
ID_KEYS = ("workoutId", "workout_id", "id")
NAME_KEYS = ("workoutName", "workout_name", "name", "title")


class GarminWriteAccessRequired(Exception):
    """Права на запись нет; `text` — что сказал сервис (показать владельцу как данные)."""

    def __init__(self, text: str, notices: list[Notice] | None = None):
        self.text = text
        self.notices = notices or []
        super().__init__("write_access_required")


class GarminWriteError(Exception):
    def __init__(self, text: str, retry_after: float | None = None):
        self.text = text
        self.retry_after = retry_after
        super().__init__(text[:200])


@dataclass
class Preview:
    spec: dict[str, Any]
    token: str
    summary_text: str
    expires_at: datetime | None
    notices: list[Notice] = field(default_factory=list)
    privacy_notice: str | None = None
    spec_param: str = "workout"
    token_param: str = "confirmation"


@dataclass
class CreateResult:
    status: str  # created | uncertain | failed | not_confirmed
    workout_id: str | None = None
    message: str = ""
    candidates: list[dict[str, Any]] = field(default_factory=list)
    notices: list[Notice] = field(default_factory=list)
    retry_after: float | None = None


def _pick(d: Any, keys: tuple[str, ...]) -> Any:
    if not isinstance(d, dict):
        return None
    for k in keys:
        if d.get(k) not in (None, ""):
            return d[k]
    for wrap in ("result", "data", "preview", "workout", "created"):
        inner = d.get(wrap)
        if isinstance(inner, dict):
            v = _pick(inner, keys)
            if v is not None:
                return v
    return None


async def _tool(client: Any, name: str) -> ToolInfo | None:
    return await client.find_tool(lambda t: t.name == name)


def _spec_param(tool: ToolInfo | None) -> str | None:
    """Имя параметра со спецификацией, если инструмент принимает её одним объектом."""
    if tool is None:
        return "workout"
    props = (tool.input_schema or {}).get("properties") or {}
    for k in SPEC_KEYS:
        if k in props:
            return k
    obj = [k for k, v in props.items() if isinstance(v, dict) and v.get("type") == "object"]
    return obj[0] if len(obj) == 1 else None


def _token_param(tool: ToolInfo | None) -> str:
    if tool is None:
        return "confirmation"
    props = (tool.input_schema or {}).get("properties") or {}
    for k in TOKEN_KEYS:
        if k in props:
            return k
    return next((k for k in props if "token" in k.lower()), "confirmation")


def _granted(res: ToolResult) -> bool:
    p = res.payload()
    if not isinstance(p, dict):
        return False
    for k in ("granted", "hasWriteAccess", "has_write_access", "writeAccess", "write_access", "allowed"):
        if isinstance(p.get(k), bool):
            return p[k]
    status = str(p.get("status", "")).lower()
    return status in ("granted", "ok", "allowed", "active")


async def ensure_write_access(client: Any) -> None:
    """Проверить право записи. Без `garmin:write` в токене спрашиваем сервис (он ничего не меняет)."""
    if WRITE_SCOPE in getattr(client, "scopes", set()):
        return
    res = await client.call(REQUIRE_WRITE_TOOL, {})
    if res.is_error or not _granted(res):
        raise GarminWriteAccessRequired(res.text or "write access required", res.notices)


async def preview_workout(client: Any, spec: dict[str, Any]) -> Preview:
    await ensure_write_access(client)
    tool = await _tool(client, PREVIEW_TOOL)
    param = _spec_param(tool)
    args = {param: spec} if param else dict(spec)
    res = await client.call(PREVIEW_TOOL, args)
    if res.is_error:
        raise GarminWriteError(res.text or "preview failed", res.retry_after)
    payload = res.payload()
    token = _pick(payload, TOKEN_KEYS)
    if not isinstance(token, str) or not token:
        raise GarminWriteError("preview returned no confirmation token")
    normalized = _pick(payload, SPEC_KEYS)
    summary = _pick(payload, SUMMARY_KEYS)
    create_tool = await _tool(client, CREATE_TOOL)
    return Preview(
        spec=normalized if isinstance(normalized, dict) else spec,
        token=token,
        summary_text=summary if isinstance(summary, str) else res.text,
        expires_at=parse_ts(_pick(payload, EXPIRES_KEYS)),
        notices=res.notices,
        privacy_notice=res.privacy_notice,
        spec_param=_spec_param(create_tool) or param or "workout",
        token_param=_token_param(create_tool),
    )


def _workouts(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [w for w in payload if isinstance(w, dict)]
    if isinstance(payload, dict):
        for k in ("workouts", "items", "results", "data", "result"):
            v = payload.get(k)
            if isinstance(v, list):
                return [w for w in v if isinstance(w, dict)]
    return []


async def _lookup(client: Any, spec: dict[str, Any], since: datetime) -> list[dict[str, Any]]:
    """Тренировки с тем же именем, созданные не раньше чем за 2 минуты до попытки."""
    name = _pick(spec, NAME_KEYS)
    try:
        res = await client.call(LIST_WORKOUTS_TOOL, {})
    except GarminCallError:
        return []
    if res.is_error:
        return []
    found = []
    for w in _workouts(res.payload()):
        if name and _pick(w, NAME_KEYS) != name:
            continue
        created = parse_ts(_pick(w, ("createdDate", "created_at", "createdAt", "updatedDate", "updateDate")))
        if created is not None and created < since - timedelta(minutes=2):
            continue
        found.append({"id": str(_pick(w, ID_KEYS) or ""), "name": _pick(w, NAME_KEYS) or ""})
    return found


async def create_workout(client: Any, preview: Preview, confirmed: bool) -> CreateResult:
    if not confirmed:
        return CreateResult(status="not_confirmed", message="owner did not confirm")
    if preview.expires_at is not None and preview.expires_at <= datetime.now(timezone.utc):
        return CreateResult(status="failed", message="confirmation token expired")
    await ensure_write_access(client)
    args = {preview.spec_param: preview.spec, preview.token_param: preview.token, "confirmed": True}
    started = datetime.now(timezone.utc)
    try:
        res = await client.call(CREATE_TOOL, args)
    except GarminCallError as e:
        if not e.uncertain:
            return CreateResult(status="failed", message=e.code)
        log.warning("garmin create_workout outcome unknown: %s", e.code)
        found = await _lookup(client, preview.spec, started)
        return CreateResult(
            status="uncertain",
            workout_id=found[0]["id"] if len(found) == 1 else None,
            message=e.code,
            candidates=found,
        )
    if res.is_error:
        return CreateResult(
            status="failed", message=res.text[:500], notices=res.notices, retry_after=res.retry_after
        )
    wid = _pick(res.payload(), ID_KEYS)
    if wid in (None, ""):
        # успех без идентификатора — проверяем, не повторяя запись
        found = await _lookup(client, preview.spec, started)
        return CreateResult(
            status="uncertain",
            workout_id=found[0]["id"] if len(found) == 1 else None,
            message="no workout id in response",
            candidates=found,
            notices=res.notices,
        )
    return CreateResult(status="created", workout_id=str(wid), message=res.text[:500], notices=res.notices)
