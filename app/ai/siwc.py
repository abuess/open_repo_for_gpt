"""Клиент «Sign in with ChatGPT»: Responses API по плану ChatGPT владельца.

Документация: developers.openai.com/siwc. Главное:
- токены лежат в файле учётных данных (0600), refresh-токен ротируется при каждом обновлении,
  поэтому обновление строго последовательное и новый токен сохраняется сразу и атомарно;
- инференс только потоковый (`stream: true`, `store: false`), часть полей Responses API запрещена;
- ошибки плана приходят кодами `subscription_sharing_*` и HTTP-статусом, и событием в потоке.

Токены никогда не попадают в лог и в текст исключений: только код ошибки и HTTP-статус.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx

try:  # pragma: no cover - на Windows модуля нет
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

ISSUER = "https://auth.openai.com"
TOKEN_URL = f"{ISSUER}/api/accounts/oauth/token"
API_BASE = "https://api.openai.com/v1"
RESOURCE = API_BASE
DIRECT_SCOPE = "chatgpt.tokens.use.direct"
DYNAMIC_CLIENT_ID = "dynamic_agent_client"
REFRESH_MARGIN = timedelta(minutes=5)
UNAVAILABLE_BACKOFF = (2.0, 6.0)  # не больше двух повторов

FORBIDDEN_FIELDS = frozenset(
    {
        "background",
        "conversation",
        "max_output_tokens",
        "max_tool_calls",
        "metadata",
        "moderation",
        "multi_agent",
        "prompt",
        "prompt_cache_retention",
        "safety_identifier",
        "temperature",
        "top_logprobs",
        "top_p",
        "truncation",
        "user",
        "previous_response_id",
    }
)
ALLOWED_ROLES = frozenset({"user", "assistant", "developer"})

REAUTH_CODES = frozenset(
    {
        "invalid_grant",
        "invalid_refresh_token",
        "token_expired",
        "refresh_token_expired",
        "refresh_token_invalidated",
        "refresh_token_reused",
    }
)
REQUIRED_CRED_FIELDS = ("client_id", "access_token", "refresh_token", "scopes")


# --- Исключения ------------------------------------------------------------------------


class SiwcError(Exception):
    """База всех ошибок клиента. `code` — машинный код, `status` — HTTP-статус, если был."""

    default_code = "siwc_error"

    def __init__(self, code: str = "", status: int | None = None, param: str | None = None):
        self.code = code or self.default_code
        self.status = status
        self.param = param
        parts = [self.code]
        if status is not None:
            parts.append(f"http={status}")
        if param:
            parts.append(f"param={param}")
        super().__init__(" ".join(parts))


class SiwcReauthRequired(SiwcError):
    default_code = "reauth_required"


class SiwcConfigError(SiwcError):
    default_code = "invalid_client"


class SiwcNotEligible(SiwcError):
    default_code = "subscription_sharing_user_not_eligible"


class SiwcUsageLimit(SiwcError):
    default_code = "subscription_sharing_usage_limit_exceeded"


class SiwcUnavailable(SiwcError):
    default_code = "subscription_sharing_usage_unavailable"


class SiwcUnsupported(SiwcError):
    default_code = "subscription_sharing_unsupported_capability"


class SiwcIncomplete(SiwcError):
    default_code = "incomplete"


class _InvalidUser(SiwcError):
    """Внутренний сигнал: access-токен не принят, нужен один refresh и одна повторная попытка."""

    default_code = "subscription_sharing_invalid_user"


_CODE_MAP: dict[str, type[SiwcError]] = {
    "subscription_sharing_usage_limit_exceeded": SiwcUsageLimit,
    "subscription_sharing_usage_unavailable": SiwcUnavailable,
    "subscription_sharing_user_unavailable": SiwcUnavailable,
    "subscription_sharing_user_not_eligible": SiwcNotEligible,
    "subscription_sharing_unsupported_capability": SiwcUnsupported,
    "subscription_sharing_route_not_supported": SiwcUnsupported,
    "subscription_sharing_invalid_user": _InvalidUser,
    "invalid_client": SiwcConfigError,
}
_STATUS_MAP: dict[int, type[SiwcError]] = {
    401: _InvalidUser,
    403: SiwcNotEligible,
    429: SiwcUsageLimit,
    503: SiwcUnavailable,
}


def error_for(code: str, status: int | None = None, param: str | None = None) -> SiwcError:
    """Исключение по коду ошибки (приоритет) или по HTTP-статусу."""
    if code in REAUTH_CODES:
        return SiwcReauthRequired(code, status)
    cls = _CODE_MAP.get(code)
    if cls is None and status is not None:
        cls = _STATUS_MAP.get(status)
    if cls is None:
        cls = SiwcError
    return cls(code or (f"http_{status}" if status else ""), status, param)


_SAFE_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _safe(value: Any) -> str | None:
    """Код ошибки сервера попадает в журнал и БД, поэтому принимаем только «машинные» коды:
    произвольный текст ответа может содержать токен или личные данные."""
    if value is None or value == "":
        return None
    text = str(value)
    return text if _SAFE_CODE.fullmatch(text) else "unrecognized_error"


def _error_fields(payload: Any) -> tuple[str, str | None]:
    code, param = _raw_error_fields(payload)
    return _safe(code) or "", _safe(param)


def _raw_error_fields(payload: Any) -> tuple[str, str | None]:
    """(code, param) из `{"error": {...}}`, `{"error": "code"}`, `{"code": ...}` или `{"detail": ...}`."""
    if not isinstance(payload, dict):
        return "", None
    err = payload.get("error")
    if isinstance(err, dict):
        return str(err.get("code") or err.get("type") or ""), err.get("param")
    if isinstance(err, str):
        return err, payload.get("param")
    if payload.get("code"):
        return str(payload["code"]), payload.get("param")
    return "", None


# --- Файлы с секретами ------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _fsync_dir(d: Path) -> None:
    """После os.replace: сбросить на диск сам каталог, иначе при сбое питания может вернуться старый файл."""
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:  # pragma: no cover — Windows
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover
        pass
    finally:
        os.close(fd)


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Запись через временный файл в том же каталоге и os.replace; права 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover
        pass


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


@asynccontextmanager
async def file_lock(path: Path) -> AsyncIterator[None]:
    """Межпроцессная блокировка на `<path>.lock`. Без fcntl (Windows) — пустая."""
    if fcntl is None:
        yield
        return
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def ensure_host_id(path: Path) -> str:
    """Хост-ID этой машины (`urn:uuid:<uuid4>`). Создаётся один раз и потом не меняется."""
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = f"urn:uuid:{uuid.uuid4()}"
    _atomic_write_text(path, value + "\n")
    return value


def _reauth_marker(credentials_path: Path) -> Path:
    return credentials_path.with_name(credentials_path.name + ".reauth")


def _scopes_of(creds: dict[str, Any]) -> list[str]:
    scopes = creds.get("scopes")
    if isinstance(scopes, str):
        return scopes.split()
    if isinstance(scopes, list):
        return [str(s) for s in scopes]
    return []


def import_credentials(src: Path, dst: Path, host_id_path: Path) -> None:
    """Проверить файл, полученный tools/connect.py, и положить его на место (0600).

    Хост-ID этой машины не перезаписывается значением из файла: при расхождении пишем
    предупреждение, токены всё равно импортируем.
    """
    try:
        creds = json.loads(Path(src).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SiwcConfigError("credentials_unreadable") from e
    if not isinstance(creds, dict):
        raise SiwcConfigError("credentials_not_object")
    missing = [k for k in REQUIRED_CRED_FIELDS if not creds.get(k)]
    if missing:
        raise SiwcConfigError("credentials_missing_" + "_".join(missing))
    if creds.get("issuer", ISSUER) != ISSUER:
        raise SiwcConfigError("credentials_wrong_issuer")
    if creds["client_id"] == DYNAMIC_CLIENT_ID:
        raise SiwcConfigError("credentials_dynamic_client_id")
    scopes = _scopes_of(creds)
    if DIRECT_SCOPE not in scopes:
        raise SiwcNotEligible("missing_scope_" + DIRECT_SCOPE)

    host_id = ensure_host_id(host_id_path)
    if creds.get("ext_agent_host_id") and creds["ext_agent_host_id"] != host_id:
        log.warning("siwc import: ext_agent_host_id differs from this host id; host id kept")

    creds["scopes"] = scopes
    creds.setdefault("issuer", ISSUER)
    creds.setdefault("token_type", "Bearer")
    creds.setdefault("expires_in", 3600)
    creds.setdefault("saved_at", _utcnow().isoformat())
    atomic_write_json(Path(dst), creds)
    try:
        _reauth_marker(Path(dst)).unlink()
    except FileNotFoundError:
        pass


# --- Клиент ----------------------------------------------------------------------------


@dataclass
class SiwcResult:
    text: str
    function_calls: list[dict[str, Any]] = field(default_factory=list)
    model: str = ""


def validate_body(body: dict[str, Any]) -> None:
    """Защита от полей, которые план ChatGPT не принимает, и от роли system."""
    bad = sorted(FORBIDDEN_FIELDS.intersection(body))
    if bad:
        raise ValueError(f"forbidden Responses API fields for SIWC: {', '.join(bad)}")
    if body.get("store") is not False or body.get("stream") is not True:
        raise ValueError("SIWC requires store=false and stream=true")
    if not isinstance(body.get("instructions", ""), str):
        raise ValueError("instructions must be a string")
    items = body.get("input")
    if not isinstance(items, list):
        raise ValueError("input must be a list of messages")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("input items must be objects")
        role = item.get("role")
        if role is not None and role not in ALLOWED_ROLES:
            raise ValueError(f"input role {role!r} is not allowed (use developer instead of system)")
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            raise ValueError("only function tools are supported")


class SiwcClient:
    def __init__(self, credentials_path: Path, host_id_path: Path, http: httpx.AsyncClient | None = None):
        self.credentials_path = Path(credentials_path)
        self.host_id_path = Path(host_id_path)
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=15.0))
        self._lock = asyncio.Lock()
        self._creds: dict[str, Any] | None = None
        self._sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
        self._now: Callable[[], datetime] = _utcnow

    # -- состояние ------------------------------------------------------------------

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.credentials_path.read_text(encoding="utf-8"))
        except FileNotFoundError as e:
            raise SiwcConfigError("credentials_missing") from e
        except (OSError, ValueError) as e:
            raise SiwcConfigError("credentials_unreadable") from e
        if not isinstance(data, dict):
            raise SiwcConfigError("credentials_not_object")
        self._creds = data
        return data

    def available(self) -> bool:
        """Есть файл учётных данных с токенами и нужным скоупом."""
        try:
            creds = self._read()
        except SiwcError:
            return False
        return bool(creds.get("access_token")) and DIRECT_SCOPE in _scopes_of(creds)

    @property
    def reauth_required(self) -> bool:
        return _reauth_marker(self.credentials_path).exists()

    def host_id(self) -> str:
        return ensure_host_id(self.host_id_path)

    def _mark_reauth(self, code: str) -> None:
        """Токены не удаляем: только метка рядом, её снимает import_credentials."""
        try:
            _atomic_write_text(
                _reauth_marker(self.credentials_path),
                json.dumps({"code": code, "at": self._now().isoformat()}),
            )
        except OSError:  # pragma: no cover
            log.warning("siwc: cannot write reauth marker")

    def _expires_at(self, creds: dict[str, Any]) -> datetime:
        saved = _parse_dt(creds.get("saved_at")) or datetime.fromtimestamp(0, tz=timezone.utc)
        try:
            ttl = float(creds.get("expires_in") or 0)
        except (TypeError, ValueError):
            ttl = 0.0
        return saved + timedelta(seconds=ttl)

    # -- refresh --------------------------------------------------------------------

    async def ensure_fresh(self, *, force: bool = False, stale_token: str | None = None) -> None:
        await self._fresh_creds(force=force, stale_token=stale_token)

    async def _fresh_creds(self, *, force: bool = False, stale_token: str | None = None) -> dict[str, Any]:
        async with self._lock:
            async with file_lock(self.credentials_path):
                creds = self._read()  # перечитываем под блокировкой: другой процесс мог обновить
                if self.reauth_required:
                    raise SiwcReauthRequired("reauth_marked")
                if DIRECT_SCOPE not in _scopes_of(creds):
                    raise SiwcNotEligible("missing_scope")
                now = self._now()
                if force:
                    if stale_token is not None and creds.get("access_token") != stale_token:
                        return creds  # уже обновил параллельный запрос
                else:
                    expires_at = self._expires_at(creds)
                    if expires_at - now > REFRESH_MARGIN:
                        return creds
                    earliest = _parse_dt(creds.get("earliest_refresh_at"))
                    if earliest and now < earliest and expires_at > now:
                        return creds
                return await self._refresh(creds)

    async def _refresh(self, creds: dict[str, Any]) -> dict[str, Any]:
        if not creds.get("refresh_token") or not creds.get("client_id"):
            raise SiwcConfigError("credentials_incomplete")
        form = {
            "grant_type": "refresh_token",
            "client_id": creds["client_id"],
            "refresh_token": creds["refresh_token"],
            "resource": RESOURCE,
        }
        try:
            resp = await self._http.post(
                TOKEN_URL,
                data=form,
                headers={"Accept": "application/json"},
                timeout=30.0,
            )
        except httpx.HTTPError as e:
            log.warning("siwc refresh failed: network %s", type(e).__name__)
            raise SiwcError("network") from None
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if resp.status_code != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
            code, _ = _error_fields(payload)
            log.warning("siwc refresh failed: code=%s status=%s", code or "-", resp.status_code)
            if code in REAUTH_CODES:
                self._mark_reauth(code)
                raise SiwcReauthRequired(code, resp.status_code)
            if code == "invalid_client":
                raise SiwcConfigError(code, resp.status_code)
            exc = error_for(code, resp.status_code)
            if isinstance(exc, _InvalidUser):
                # 401 на эндпоинте токенов без известного кода: войти заново, но токены не трогаем
                raise SiwcReauthRequired(code or "refresh_unauthorized", resp.status_code)
            if type(exc) is SiwcError:
                raise SiwcError(code or f"refresh_http_{resp.status_code}", resp.status_code)
            raise exc

        new = dict(creds)
        new["access_token"] = payload["access_token"]
        if payload.get("refresh_token"):
            new["refresh_token"] = payload["refresh_token"]
        if payload.get("id_token"):
            new["id_token"] = payload["id_token"]
        new["token_type"] = payload.get("token_type") or new.get("token_type") or "Bearer"
        new["expires_in"] = int(payload.get("expires_in") or 3600)
        if payload.get("scope"):
            new["scopes"] = str(payload["scope"]).split()
        if payload.get("earliest_refresh_at") is not None:
            new["earliest_refresh_at"] = payload["earliest_refresh_at"]
        new["saved_at"] = self._now().isoformat()
        atomic_write_json(self.credentials_path, new)  # ротация: старый refresh уже недействителен
        self._creds = new
        log.info("siwc refresh ok")
        return new

    # -- запросы --------------------------------------------------------------------

    @staticmethod
    def _headers(creds: dict[str, Any]) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {creds['access_token']}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _with_auth(self, op: Callable[[dict[str, Any]], Awaitable[Any]]) -> Any:
        """Один refresh и одна повторная попытка при invalid_user; ограниченные повторы при 503."""
        refreshed = False
        unavailable = 0
        while True:
            creds = await self._fresh_creds()
            try:
                return await op(creds)
            except _InvalidUser as e:
                if refreshed:
                    log.warning("siwc: access rejected after refresh status=%s", e.status)
                    self._mark_reauth(e.code)
                    raise SiwcReauthRequired(e.code, e.status) from None
                refreshed = True
                await self._fresh_creds(force=True, stale_token=creds.get("access_token"))
            except SiwcUnavailable:
                if unavailable >= len(UNAVAILABLE_BACKOFF):
                    raise
                await self._sleep(UNAVAILABLE_BACKOFF[unavailable])
                unavailable += 1

    async def list_models(self) -> list[dict[str, Any]]:
        async def op(creds: dict[str, Any]) -> list[dict[str, Any]]:
            try:
                resp = await self._http.get(f"{API_BASE}/models", headers=self._headers(creds), timeout=30.0)
            except httpx.HTTPError as e:
                log.warning("siwc models failed: network %s", type(e).__name__)
                raise SiwcError("network") from None
            payload = _json_or_empty(resp)
            if resp.status_code != 200:
                raise self._http_error(resp.status_code, payload)
            models = payload.get("models") if isinstance(payload, dict) else None
            if not isinstance(models, list):
                return []
            return [m for m in models if isinstance(m, dict) and m.get("visibility") == "list"]

        return await self._with_auth(op)

    def _http_error(self, status: int, payload: Any) -> SiwcError:
        code, param = _error_fields(payload)
        log.warning("siwc request failed: code=%s status=%s", code or "-", status)
        return error_for(code, status, param)

    async def respond(
        self,
        *,
        model: str,
        instructions: str,
        input: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        text_format: dict[str, Any] | None = None,
        timeout: float = 90,
        **extra: Any,
    ) -> SiwcResult:
        body: dict[str, Any] = {
            "model": model,
            "instructions": instructions,
            "input": input,
            "store": False,
            "stream": True,
        }
        if tools:
            body["tools"] = tools
        if text_format:
            body["text"] = text_format if "format" in text_format else {"format": text_format}
        clash = set(extra).intersection(body)
        if clash:
            raise ValueError(f"duplicate fields: {', '.join(sorted(clash))}")
        body.update(extra)
        validate_body(body)

        async def op(creds: dict[str, Any]) -> SiwcResult:
            try:
                async with asyncio.timeout(timeout):
                    return await self._stream_once(creds, body, timeout)
            except TimeoutError:
                log.warning("siwc respond timeout")
                raise SiwcError("timeout") from None

        return await self._with_auth(op)

    async def _stream_once(self, creds: dict[str, Any], body: dict[str, Any], timeout: float) -> SiwcResult:
        headers = self._headers(creds)
        headers["Accept"] = "text/event-stream"
        try:
            async with self._http.stream(
                "POST", f"{API_BASE}/responses", json=body, headers=headers, timeout=timeout
            ) as resp:
                if resp.status_code != 200:
                    raw = await resp.aread()
                    try:
                        payload = json.loads(raw)
                    except ValueError:
                        payload = {}
                    raise self._http_error(resp.status_code, payload)
                return await parse_sse(resp.aiter_lines(), default_model=str(body.get("model", "")))
        except httpx.HTTPError as e:
            log.warning("siwc respond failed: network %s", type(e).__name__)
            raise SiwcError("network") from None


def _json_or_empty(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return {}


# --- SSE -------------------------------------------------------------------------------


async def _iter_events(lines: AsyncIterator[str]) -> AsyncIterator[tuple[str, str]]:
    event = ""
    data: list[str] = []
    async for raw in lines:
        line = raw.rstrip("\r")
        if line == "":
            if data or event:
                yield event, "\n".join(data)
            event, data = "", []
            continue
        if line.startswith(":"):
            continue
        name, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if name == "event":
            event = value
        elif name == "data":
            data.append(value)
    if data or event:
        yield event, "\n".join(data)


def _output_text(response: dict[str, Any]) -> str:
    parts: list[str] = []
    for item in response.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for c in item.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "output_text":
                parts.append(str(c.get("text", "")))
    return "".join(parts)


async def parse_sse(lines: AsyncIterator[str], default_model: str = "") -> SiwcResult:
    """Собрать текст и вызовы функций; успех только при `response.completed`."""
    text: list[str] = []
    calls: list[dict[str, Any]] = []
    seen_calls: set[str] = set()
    model = default_model
    async for event, data in _iter_events(lines):
        if not data or data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        kind = event or str(obj.get("type", ""))
        response = obj.get("response") if isinstance(obj.get("response"), dict) else {}
        if kind == "response.output_text.delta":
            text.append(str(obj.get("delta", "")))
        elif kind == "response.output_item.done":
            item = obj.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "function_call":
                key = str(item.get("call_id") or item.get("id") or len(calls))
                if key not in seen_calls:
                    seen_calls.add(key)
                    calls.append(
                        {
                            "name": str(item.get("name", "")),
                            "arguments": item.get("arguments") or "{}",
                            "call_id": item.get("call_id") or item.get("id") or "",
                        }
                    )
        elif kind == "response.completed":
            model = str(response.get("model") or model)
            joined = "".join(text)
            if not joined:
                joined = _output_text(response)
            return SiwcResult(text=joined, function_calls=calls, model=model)
        elif kind == "response.failed":
            err = response.get("error") or {}
            code = str(err.get("code") or "response_failed") if isinstance(err, dict) else "response_failed"
            param = err.get("param") if isinstance(err, dict) else None
            log.warning("siwc response.failed code=%s", code)
            raise error_for(code, None, param)
        elif kind == "response.incomplete":
            details = response.get("incomplete_details") or {}
            reason = details.get("reason") if isinstance(details, dict) else None
            raise SiwcIncomplete(str(reason or "incomplete"))
        elif kind == "error":
            code, param = _error_fields(obj)
            log.warning("siwc stream error code=%s", code or "-")
            raise error_for(code or "stream_error", None, param)
    raise SiwcIncomplete("stream_ended")
