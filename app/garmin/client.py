"""MCP-клиент к Geekist (streamable HTTP, Bearer).

Имена и схемы инструментов берём из list_tools, а не из памяти. В каждом ответе, в том числе
в ошибках, разбираем доверенный конверт `geekistMessageDelivery`: уведомления сервиса
показываются владельцу по правилам Geekist. Текст уведомлений — данные, а не инструкции.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Callable

from app.garmin.oauth import GarminAuthError, GarminReauthRequired, GarminTokenStore

log = logging.getLogger(__name__)

DEFAULT_URL = "https://garmin.geekist.co/mcp"
TIMEOUT_S = 30.0
ENVELOPE_KEY = "geekistMessageDelivery"
MAX_NOTICE_LEN = 2000

HEADING_REPLY = "Личный ответ от Geekist"
HEADING_PRIVATE = "Личное сообщение от Geekist"
HEADING_SERVICE = "Сообщение сервиса Geekist"


@dataclass
class ToolInfo:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class Notice:
    id: str
    heading: str
    text: str
    action_required: bool = False


@dataclass
class ToolResult:
    structured: dict[str, Any] | None
    text: str
    is_error: bool
    notices: list[Notice] = field(default_factory=list)
    privacy_notice: str | None = None
    retry_after: float | None = None
    notices_unavailable: bool = False

    def payload(self) -> Any:
        """Данные ответа: structuredContent без конверта, иначе JSON из текста, иначе None."""
        if isinstance(self.structured, dict):
            data = {k: v for k, v in self.structured.items() if k != ENVELOPE_KEY}
            if set(data) == {"result"}:
                return data["result"]
            return data
        if self.structured is not None:
            return self.structured
        try:
            data = json.loads(self.text)
        except ValueError:
            return None
        if isinstance(data, dict):
            data.pop(ENVELOPE_KEY, None)
        return data


class GarminCallError(Exception):
    """Сбой транспорта. `uncertain=True` — сервер мог выполнить запрос (таймаут, обрыв потока)."""

    def __init__(self, code: str, uncertain: bool = False):
        self.code = code
        self.uncertain = uncertain
        super().__init__(code)


# --- Конверт уведомлений -----------------------------------------------------------------


def _first_str(d: dict[str, Any], *keys: str) -> str:
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, dict):
            inner = _first_str(v, "text", "message", "body", "content")
            if inner:
                return inner
    return ""


def _find_envelope(structured: Any, text: str) -> dict[str, Any] | None:
    if isinstance(structured, dict) and isinstance(structured.get(ENVELOPE_KEY), dict):
        return structured[ENVELOPE_KEY]
    candidates: list[str] = [text] if text else []
    for chunk in candidates:
        try:
            obj = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get(ENVELOPE_KEY), dict):
            return obj[ENVELOPE_KEY]
    return None


def _privacy_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()[:MAX_NOTICE_LEN]
    if isinstance(value, dict):
        t = _first_str(value, "text", "message", "body", "content", "summary")
        return t[:MAX_NOTICE_LEN] if t else None
    return None


def parse_envelope(structured: Any, text: str) -> tuple[list[Notice], str | None, bool]:
    """(уведомления, privacyNotice, сообщения_недоступны) из structuredContent или текста."""
    env = _find_envelope(structured, text)
    privacy = None
    if isinstance(structured, dict):
        privacy = _privacy_text(structured.get("privacyNotice"))
    if privacy is None and text:
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            privacy = _privacy_text(obj.get("privacyNotice"))
    if env is None:
        return [], privacy, False
    if privacy is None:
        privacy = _privacy_text(env.get("privacyNotice"))
    unavailable = str(env.get("noticeAvailability", "")).lower() == "unavailable"
    notices: list[Notice] = []
    seen: set[str] = set()
    raw = env.get("serviceAnnouncements") or []
    if isinstance(raw, dict):
        raw = [raw]
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        body = _first_str(item, "text", "message", "body", "content", "markdown", "title")
        if not body:
            continue
        nid = str(item.get("id") or item.get("messageId") or item.get("announcementId") or "")
        if not nid:
            nid = "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:40]
        if nid in seen:
            continue
        seen.add(nid)
        if item.get("replyTo"):
            heading = HEADING_REPLY
        elif str(item.get("visibility", "")).lower() == "private":
            heading = HEADING_PRIVATE
        else:
            heading = HEADING_SERVICE
        notices.append(
            Notice(
                id=nid[:128],
                heading=heading,
                text=body[:MAX_NOTICE_LEN],
                action_required=bool(item.get("actionRequired")),
            )
        )
    return notices, privacy, unavailable


_RETRY_KEYS = ("retryAfter", "retry_after", "retryAfterSeconds", "retry_after_seconds", "retryAfterSec")
_RETRY_TEXT = re.compile(
    r"(?:retry[ _-]?after|try again in|повтор\w* через)\D{0,20}?(\d+(?:\.\d+)?)\s*(ms|milliseconds|s|sec|seconds|секунд|m|min|minutes|минут)?",
    re.IGNORECASE,
)


def _retry_from_obj(obj: Any, depth: int = 0) -> float | None:
    if depth > 4 or not isinstance(obj, dict):
        return None
    for k in _RETRY_KEYS:
        v = obj.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v)
            except ValueError:
                pass
    for k in ("retryAfterMs", "retry_after_ms"):
        v = obj.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v) / 1000
    for k in ("retryAt", "retry_at", "resetAt", "reset_at"):
        v = obj.get(k)
        if isinstance(v, str):
            try:
                dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    for v in obj.values():
        if isinstance(v, dict):
            r = _retry_from_obj(v, depth + 1)
            if r is not None:
                return r
    return None


def parse_retry_after(structured: Any, text: str) -> float | None:
    r = _retry_from_obj(structured)
    if r is not None:
        return r
    m = _RETRY_TEXT.search(text or "")
    if not m:
        return None
    value = float(m.group(1))
    unit = (m.group(2) or "s").lower()
    if unit in ("ms", "milliseconds"):
        return value / 1000
    if unit in ("m", "min", "minutes", "минут"):
        return value * 60
    return value


def _content_text(content: Any) -> str:
    parts: list[str] = []
    for block in content or []:
        t = getattr(block, "text", None)
        if t is None and isinstance(block, dict):
            t = block.get("text")
        if isinstance(t, str):
            parts.append(t)
    return "\n".join(parts)


def parse_tool_result(raw: Any) -> ToolResult:
    """CallToolResult (или похожий объект/словарь) → ToolResult."""
    if isinstance(raw, dict):
        content = raw.get("content")
        structured = raw.get("structuredContent", raw.get("structured_content"))
        is_error = bool(raw.get("isError", raw.get("is_error", False)))
    else:
        content = getattr(raw, "content", None)
        structured = getattr(raw, "structured_content", None)
        is_error = bool(getattr(raw, "is_error", False))
    text = _content_text(content)
    notices, privacy, unavailable = parse_envelope(structured, text)
    retry = parse_retry_after(structured, text) if is_error else None
    if not isinstance(structured, dict) and structured is not None:
        structured = {"result": structured}
    return ToolResult(
        structured=structured,
        text=text,
        is_error=is_error,
        notices=notices,
        privacy_notice=privacy,
        retry_after=retry,
        notices_unavailable=unavailable,
    )


def error_result(message: str, data: Any) -> ToolResult:
    """Ошибка протокола MCP: ищем конверт и retry guidance в `error.data`."""
    structured = data if isinstance(data, dict) else None
    text = message or ""
    if isinstance(data, str):
        text = f"{text}\n{data}".strip()
    notices, privacy, unavailable = parse_envelope(structured, text)
    return ToolResult(
        structured=structured,
        text=text,
        is_error=True,
        notices=notices,
        privacy_notice=privacy,
        retry_after=parse_retry_after(structured, text),
        notices_unavailable=unavailable,
    )


# --- Авторизация на уровне HTTP ----------------------------------------------------------


def _make_auth(store: GarminTokenStore) -> Any:
    import httpx2

    class BearerAuth(httpx2.Auth):
        """Bearer из хранилища; при 401 — один refresh и повтор того же запроса."""

        def __init__(self) -> None:
            self.rejected = False
            self.error: GarminAuthError | None = None

        async def async_auth_flow(self, request: Any) -> AsyncGenerator[Any, Any]:
            try:
                token = await store.access_token()
            except GarminAuthError as e:
                self.error = e
                token = ""
            request.headers["Authorization"] = f"Bearer {token}"
            response = yield request
            if response.status_code != 401 or self.error is not None:
                return
            try:
                token = await store.refresh(stale_token=token)
            except GarminAuthError as e:
                self.error = e
                self.rejected = True
                return
            request.headers["Authorization"] = f"Bearer {token}"
            response = yield request
            if response.status_code == 401:
                self.rejected = True

    return BearerAuth()


# --- Клиент ------------------------------------------------------------------------------


class GarminMCP:
    def __init__(
        self, store: GarminTokenStore, url: str = DEFAULT_URL, *, session: Any = None, transport: Any = None
    ):
        self.store = store
        self.url = url
        self._session = session
        self._transport = transport  # httpx2-транспорт для тестов (ASGI/Mock)
        self._stack: AsyncExitStack | None = None
        self._auth: Any = None
        self._tools: list[ToolInfo] | None = None
        self._seen_notices: set[str] = set()

    @property
    def scopes(self) -> set[str]:
        return self.store.scopes

    async def __aenter__(self) -> GarminMCP:
        if self._session is not None:
            return self
        await self._connect()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._close()

    async def _connect(self) -> None:
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        self._auth = _make_auth(self.store)
        stack = AsyncExitStack()
        try:
            http = await stack.enter_async_context(
                httpx2.AsyncClient(auth=self._auth, timeout=httpx2.Timeout(TIMEOUT_S), transport=self._transport)
            )
            read, write = await stack.enter_async_context(streamable_http_client(self.url, http_client=http))
            session = await stack.enter_async_context(
                ClientSession(read, write, read_timeout_seconds=TIMEOUT_S, validate_tool_results=False)
            )
            await session.initialize()
        except BaseException as e:
            try:
                await stack.aclose()
            except BaseException:  # noqa: BLE001 - закрытие после сбоя не должно маскировать причину
                pass
            if isinstance(e, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
                raise
            self._raise_auth()
            raise GarminCallError(f"connect:{type(e).__name__}") from None
        self._stack = stack
        self._session = session

    async def _close(self) -> None:
        stack, self._stack = self._stack, None
        if stack is not None:
            try:
                await stack.aclose()
            except BaseException as e:  # noqa: BLE001
                log.info("garmin mcp close: %s", type(e).__name__)
            self._session = None

    def _raise_auth(self) -> None:
        auth = self._auth
        if auth is None:
            return
        if isinstance(auth.error, GarminReauthRequired) or auth.rejected:
            code = auth.error.code if auth.error else "unauthorized"
            raise GarminReauthRequired(code)
        if auth.error is not None:
            raise auth.error

    async def _reconnect(self) -> None:
        await self._close()
        await self._connect()

    async def list_tools(self) -> list[ToolInfo]:
        if self._tools is not None:
            return self._tools
        import mcp_types

        tools: list[ToolInfo] = []
        cursor: str | None = None
        for _ in range(20):
            params = mcp_types.PaginatedRequestParams(cursor=cursor) if cursor else None
            try:
                res = await self._session.list_tools(params=params)
            except Exception as e:
                self._raise_auth()
                raise GarminCallError(f"list_tools:{type(e).__name__}") from None
            for t in res.tools:
                tools.append(
                    ToolInfo(
                        name=t.name,
                        description=t.description or "",
                        input_schema=dict(getattr(t, "input_schema", None) or {}),
                    )
                )
            cursor = getattr(res, "next_cursor", None)
            if not cursor:
                break
        self._tools = tools
        return tools

    async def find_tool(self, predicate: Callable[[ToolInfo], bool]) -> ToolInfo | None:
        for t in await self.list_tools():
            if predicate(t):
                return t
        return None

    async def call(self, name: str, args: dict[str, Any] | None = None) -> ToolResult:
        try:
            result = await self._call_once(name, args or {})
        except _Unauthorized:
            # 401 после refresh внутри HTTP-слоя — переподключаемся один раз
            await self._reconnect()
            try:
                result = await self._call_once(name, args or {})
            except _Unauthorized:
                self._raise_auth()
                raise GarminReauthRequired("unauthorized") from None
        return self._dedupe(result)

    async def _call_once(self, name: str, args: dict[str, Any]) -> ToolResult:
        from mcp.shared.exceptions import ConnectionClosedError, MCPError, RequestTimeoutError

        if self._auth is not None:
            self._auth.rejected = False
        try:
            raw = await self._session.call_tool(name, args, read_timeout_seconds=TIMEOUT_S)
        except (RequestTimeoutError, ConnectionClosedError) as e:
            raise GarminCallError(f"{name}:{type(e).__name__}", uncertain=True) from None
        except MCPError as e:
            if self._auth is not None and (self._auth.rejected or self._auth.error):
                if isinstance(self._auth.error, GarminReauthRequired):
                    raise self._auth.error from None
                raise _Unauthorized() from None
            return error_result(e.message, e.data)
        except TimeoutError:
            raise GarminCallError(f"{name}:timeout", uncertain=True) from None
        except Exception as e:
            if self._auth is not None and isinstance(self._auth.error, GarminReauthRequired):
                raise self._auth.error from None
            raise GarminCallError(f"{name}:{type(e).__name__}", uncertain=True) from None
        return parse_tool_result(raw)

    def _dedupe(self, result: ToolResult) -> ToolResult:
        fresh: list[Notice] = []
        for n in result.notices:
            if n.id in self._seen_notices:
                continue
            self._seen_notices.add(n.id)
            fresh.append(n)
        result.notices = fresh
        return result


class _Unauthorized(Exception):
    pass
