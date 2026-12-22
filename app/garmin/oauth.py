"""Токены Geekist (OAuth 2.1, публичный клиент с PKCE) и их обновление.

Файл создаёт tools/connect.py на ПК владельца; на сервере он лежит в secrets (0600).
Refresh-токен ротируется: новый сохраняется сразу и атомарно, обновление строго последовательное.
Токены не логируются.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable

import httpx

try:  # pragma: no cover
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

DEFAULT_TOKEN_ENDPOINT = "https://garmin.geekist.co/oauth/token"
REFRESH_MARGIN = timedelta(minutes=5)
REAUTH_CODES = frozenset({"invalid_grant", "invalid_client", "unauthorized_client", "invalid_token"})


class GarminAuthError(Exception):
    def __init__(self, code: str, status: int | None = None):
        self.code = code
        self.status = status
        super().__init__(f"{code}" + (f" http={status}" if status is not None else ""))


class GarminReauthRequired(GarminAuthError):
    """Нужно заново пройти `python tools/connect.py garmin` на ПК владельца."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(value: Any) -> datetime | None:
    if value in (None, ""):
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


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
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


@asynccontextmanager
async def _file_lock(path: Path) -> AsyncIterator[None]:
    if fcntl is None:
        yield
        return
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class GarminTokenStore:
    """JSON: client_id, access_token, refresh_token, expires_at (ISO UTC), scope, token_endpoint."""

    def __init__(self, path: Path, http: httpx.AsyncClient | None = None):
        self.path = Path(path)
        self._http = http
        self._lock = asyncio.Lock()
        self._now: Callable[[], datetime] = _utcnow

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError as e:
            raise GarminReauthRequired("credentials_missing") from e
        except (OSError, ValueError) as e:
            raise GarminReauthRequired("credentials_unreadable") from e
        if not isinstance(data, dict) or not data.get("access_token"):
            raise GarminReauthRequired("credentials_incomplete")
        return data

    def available(self) -> bool:
        try:
            self.load()
        except GarminAuthError:
            return False
        return True

    @property
    def scopes(self) -> set[str]:
        try:
            scope = self.load().get("scope") or ""
        except GarminAuthError:
            return set()
        return set(scope.split() if isinstance(scope, str) else scope)

    async def access_token(self) -> str:
        """Действующий access-токен; обновляет заранее, если до истечения меньше 5 минут."""
        async with self._lock:
            async with _file_lock(self.path):
                data = self.load()
                exp = _parse_dt(data.get("expires_at"))
                if exp is None or exp - self._now() > REFRESH_MARGIN or not data.get("refresh_token"):
                    return str(data["access_token"])
                return str((await self._refresh(data))["access_token"])

    async def refresh(self, stale_token: str | None = None) -> str:
        """Принудительное обновление (после 401). Если токен уже сменили — вернуть новый."""
        async with self._lock:
            async with _file_lock(self.path):
                data = self.load()
                if stale_token is not None and data.get("access_token") != stale_token:
                    return str(data["access_token"])
                return str((await self._refresh(data))["access_token"])

    async def _refresh(self, data: dict[str, Any]) -> dict[str, Any]:
        if not data.get("refresh_token") or not data.get("client_id"):
            raise GarminReauthRequired("no_refresh_token")
        form = {
            "grant_type": "refresh_token",
            "client_id": data["client_id"],
            "refresh_token": data["refresh_token"],
        }
        if data.get("resource"):
            form["resource"] = data["resource"]
        endpoint = str(data.get("token_endpoint") or DEFAULT_TOKEN_ENDPOINT)
        if not endpoint.startswith("https://"):
            raise GarminAuthError("token_endpoint_not_https")
        own = self._http is None
        http = self._http or httpx.AsyncClient(timeout=30.0)
        try:
            return await self._refresh_with(http, endpoint, form, data)
        finally:
            # Закрываем клиент только после записи нового refresh-токена: отмена или ошибка
            # при закрытии не должны потерять уже выданный (и ротированный) токен.
            if own:
                try:
                    await http.aclose()
                except Exception:  # pragma: no cover
                    pass

    async def _refresh_with(self, http: httpx.AsyncClient, endpoint: str, form: dict[str, Any],
                            data: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = await http.post(endpoint, data=form, headers={"Accept": "application/json"}, timeout=30.0)
        except httpx.HTTPError as e:
            log.warning("garmin refresh failed: network %s", type(e).__name__)
            raise GarminAuthError("network") from None
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if resp.status_code != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
            code = ""
            if isinstance(payload, dict):
                err = payload.get("error")
                code = str(err.get("code", "") if isinstance(err, dict) else err or "")
                if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", code):
                    code = "unrecognized_error" if code else ""
            log.warning("garmin refresh failed: code=%s status=%s", code or "-", resp.status_code)
            if code in REAUTH_CODES or resp.status_code == 401:
                raise GarminReauthRequired(code or "unauthorized", resp.status_code)
            raise GarminAuthError(code or f"refresh_http_{resp.status_code}", resp.status_code)

        new = dict(data)
        new["access_token"] = payload["access_token"]
        if payload.get("refresh_token"):
            new["refresh_token"] = payload["refresh_token"]
        if payload.get("scope"):
            new["scope"] = payload["scope"]
        try:
            ttl = int(payload.get("expires_in") or 3600)
        except (TypeError, ValueError):
            ttl = 3600
        new["expires_at"] = (self._now() + timedelta(seconds=ttl)).isoformat()
        new["token_endpoint"] = endpoint
        _atomic_write_json(self.path, new)
        log.info("garmin refresh ok")
        return new
