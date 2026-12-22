"""Подключение аккаунтов на ПК владельца (Windows/macOS/Linux, Python 3.13, только stdlib).

    python tools/connect.py openai --host-id urn:uuid:...   # Sign in with ChatGPT
    python tools/connect.py garmin [--write]                # Geekist (Garmin Connect)

Скрипт поднимает локальный слушатель на 127.0.0.1 до открытия браузера, проходит OAuth с PKCE
и пишет файл учётных данных в tools/out/. Файл содержит секреты: копируйте его только на свой
сервер по scp и не пересылайте в чатах и почте.

Хост-ID для openai — это хост-ID сервера: `docker compose exec coach python -m tools.probe host-id`.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

OUT_DIR = Path(__file__).resolve().parent / "out"
SERVER_SECRETS = "/opt/telegram-coach/secrets"
WAIT_SECONDS = 900
# Cloudflare перед Geekist отклоняет стандартный User-Agent Python-urllib (ошибка 1010).
USER_AGENT = "telegram-coach-connect/1.0"

# --- OpenAI (Sign in with ChatGPT) ---
OPENAI_ISSUER = "https://auth.openai.com"
OPENAI_AUTHORIZE = f"{OPENAI_ISSUER}/api/accounts/authorize"
OPENAI_TOKEN = f"{OPENAI_ISSUER}/api/accounts/oauth/token"
OPENAI_PORT = 1455
OPENAI_REDIRECT = f"http://127.0.0.1:{OPENAI_PORT}/auth/callback"
OPENAI_SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
OPENAI_RESOURCE = "https://api.openai.com/v1"
DIRECT_SCOPE = "chatgpt.tokens.use.direct"

# --- Geekist ---
GEEKIST = "https://garmin.geekist.co"
GEEKIST_RESOURCE = f"{GEEKIST}/mcp"
GARMIN_PORT = 1456
GARMIN_REDIRECT = f"http://127.0.0.1:{GARMIN_PORT}/callback"

LOOPBACK_HINT = """
Похоже, сервер авторизации не принял адрес возврата {redirect}.
Что проверить:
  1. Запускайте скрипт на том же ПК, где открывается браузер (не через SSH и не в WSL без проброса порта).
  2. Порт {port} должен быть свободен: закройте другие копии скрипта и программы, которые его заняли
     (Codex CLI тоже использует 1455), затем повторите.
  3. Адрес должен быть именно 127.0.0.1, не localhost — скрипт так и делает; не меняйте его вручную.
  4. Если ошибка повторяется, сервис мог запретить loopback-редирект для этого клиента: сохраните текст
     ошибки из браузера и сообщите разработчику бота.
"""


# --- Общие помощники ---------------------------------------------------------------------


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def pkce_pair() -> tuple[str, str]:
    verifier = b64url(secrets.token_bytes(64))  # 86 символов, допустимо 43–128
    challenge = b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def jwt_payload(token: str) -> dict[str, Any]:
    """Payload JWT без проверки подписи (только чтобы взять sub/email/nonce)."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        data = json.loads(base64.urlsafe_b64decode(part.encode("ascii")))
    except (IndexError, ValueError) as e:
        raise SystemExit("Не удалось прочитать id_token.") from e
    return data if isinstance(data, dict) else {}


def http_post(url: str, *, form: dict[str, str] | None = None, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    if form is not None:
        data = urllib.parse.urlencode(form).encode("ascii")
        ctype = "application/x-www-form-urlencoded"
    else:
        data = json.dumps(body or {}).encode("utf-8")
        ctype = "application/json"
    req = urllib.request.Request(
        url, data=data, method="POST", headers={"Content-Type": ctype, "Accept": "application/json", "User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except urllib.error.URLError as e:
        raise SystemExit(f"Сеть недоступна: {e.reason}") from None
    try:
        return status, json.loads(raw or b"{}")
    except ValueError:
        return status, {"raw": raw[:300].decode("utf-8", "replace")}


def http_get_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def error_text(payload: Any) -> str:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            return f"{err.get('code') or err.get('type')}: {err.get('message', '')}".strip()
        if err:
            return f"{err}: {payload.get('error_description', '')}".strip()
        if payload.get("detail"):
            return str(payload["detail"])
    return str(payload)[:300]


def write_secret(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class Callback:
    """Однократный приём redirect на 127.0.0.1. Слушатель стартует до открытия браузера."""

    def __init__(self, port: int, path: str):
        self.port = port
        self.path = path
        self.params: dict[str, str] | None = None
        self.done = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path != outer.path:
                    self.send_response(404)
                    self.end_headers()
                    return
                q = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                outer.params = {k: v[0] for k, v in q.items()}
                ok = "code" in outer.params and "error" not in outer.params
                msg = (
                    "Готово. Вкладку можно закрыть и вернуться в терминал."
                    if ok
                    else "Вход не завершён. Подробности в терминале."
                )
                body = f"<!doctype html><meta charset=utf-8><title>telegram-coach</title><p>{msg}</p>".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                outer.done.set()

            def log_message(self, *args: Any) -> None:  # без кода в логах консоли
                return

        try:
            self.server = HTTPServer(("127.0.0.1", port), Handler)
        except OSError as e:
            raise SystemExit(
                f"Порт 127.0.0.1:{port} занят ({e}). Закройте программу, которая его использует, и повторите."
            ) from None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def wait(self, redirect: str) -> dict[str, str]:
        try:
            if not self.done.wait(WAIT_SECONDS):
                print(f"Не дождались возврата из браузера за {WAIT_SECONDS} с.")
                print(LOOPBACK_HINT.format(redirect=redirect, port=self.port))
                raise SystemExit(2)
        finally:
            self.server.shutdown()
            self.server.server_close()
        assert self.params is not None
        return self.params


def open_browser(url: str) -> None:
    print("Открываю браузер для входа. Если он не открылся, скопируйте адрес вручную:\n")
    print(url + "\n")
    try:
        webbrowser.open(url)
    except webbrowser.Error:
        pass


def check_callback(params: dict[str, str], state: str, redirect: str, port: int) -> None:
    if "error" in params:
        err = params.get("error", "")
        desc = params.get("error_description", "")
        print(f"Сервер авторизации вернул ошибку: {err} {desc}".strip())
        if "redirect" in (err + desc).lower():
            print(LOOPBACK_HINT.format(redirect=redirect, port=port))
        raise SystemExit(2)
    got = params.get("state", "")
    if not got:
        raise SystemExit("Сервер вернул ответ без параметра state — вход прерван. Ключи ответа: "
                         + ", ".join(sorted(params)))
    if not secrets.compare_digest(got, state):
        raise SystemExit("Параметр state не совпал — похоже, ответ пришёл из старой вкладки входа. "
                         "Закройте прежние вкладки входа и запустите скрипт заново.")
    if not params.get("code"):
        raise SystemExit("В ответе нет кода авторизации.")


def scp_hint(path: Path, target: str, name: str) -> None:
    print("\nФайл с секретами сохранён:", path)
    print("Скопируйте его на сервер (только туда, не пересылайте в чатах и почте):\n")
    print(f'  scp "{path}" {target}:{SERVER_SECRETS}/{name}\n')
    print("На сервере выставьте владельца и права (в контейнере бот работает как uid 10001):\n")
    print(f"  sudo chown 10001:10001 {SERVER_SECRETS}/{name} && sudo chmod 600 {SERVER_SECRETS}/{name}\n")
    print("После копирования удалите локальный файл.")


# --- OpenAI ------------------------------------------------------------------------------


def connect_openai(host_id: str, target: str) -> None:
    if not host_id.startswith("urn:uuid:"):
        raise SystemExit("--host-id должен выглядеть как urn:uuid:<uuid> (хост-ID сервера).")
    try:
        uuid.UUID(host_id.removeprefix("urn:uuid:"))
    except ValueError:
        raise SystemExit("--host-id: после urn:uuid: должен идти UUID.") from None

    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    cb = Callback(OPENAI_PORT, "/auth/callback")  # слушатель до браузера
    query = {
        "client_id": "dynamic_agent_client",
        "agent_name_hint": "telegram-coach",
        "ext_agent_host_id": host_id,
        "response_type": "code",
        "redirect_uri": OPENAI_REDIRECT,
        "scope": OPENAI_SCOPE,
        "resource": OPENAI_RESOURCE,
        "state": state,
        "nonce": nonce,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
    }
    open_browser(f"{OPENAI_AUTHORIZE}?{urllib.parse.urlencode(query)}")
    params = cb.wait(OPENAI_REDIRECT)
    check_callback(params, state, OPENAI_REDIRECT, OPENAI_PORT)

    client_id = params.get("client_id", "")
    if not client_id or client_id == "dynamic_agent_client":
        raise SystemExit("В ответе нет выданного client_id — вход не завершён.")
    granted = params.get("scope", "").split()
    if granted and DIRECT_SCOPE not in granted:
        raise SystemExit(
            "Доступ выдан без chatgpt.tokens.use.direct: план ChatGPT этого аккаунта не поддерживает "
            "работу через агента. Бот останется на правилах без модели."
        )

    status, tok = http_post(
        OPENAI_TOKEN,
        form={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": params["code"],
            "code_verifier": verifier,
            "redirect_uri": OPENAI_REDIRECT,
            "resource": OPENAI_RESOURCE,
        },
    )
    if status != 200 or not isinstance(tok, dict) or not tok.get("access_token"):
        print(f"Обмен кода на токены не удался (HTTP {status}): {error_text(tok)}")
        if "redirect" in error_text(tok).lower():
            print(LOOPBACK_HINT.format(redirect=OPENAI_REDIRECT, port=OPENAI_PORT))
        raise SystemExit(2)

    scopes = str(tok.get("scope") or params.get("scope") or "").split()
    if DIRECT_SCOPE not in scopes:
        raise SystemExit("В выданных токенах нет chatgpt.tokens.use.direct — подключение невозможно.")
    claims = jwt_payload(str(tok.get("id_token", "")))
    if claims.get("nonce") != nonce:
        raise SystemExit("nonce в id_token не совпал — вход прерван.")
    if claims.get("iss") and claims["iss"].rstrip("/") != OPENAI_ISSUER:
        print("Предупреждение: неожиданный issuer в id_token:", claims["iss"])

    creds = {
        "email": claims.get("email", ""),
        "issuer": OPENAI_ISSUER,
        "subject": claims.get("sub", ""),
        "client_id": client_id,
        "ext_agent_host_id": host_id,
        "id_token": tok.get("id_token", ""),
        "access_token": tok["access_token"],
        "refresh_token": tok.get("refresh_token", ""),
        "token_type": tok.get("token_type", "Bearer"),
        "expires_in": int(tok.get("expires_in") or 3600),
        "scopes": scopes,
        "saved_at": datetime.now(timezone.utc).isoformat(),
    }
    if not creds["refresh_token"]:
        raise SystemExit("Сервер не выдал refresh_token (нужен offline_access) — повторите вход.")
    path = OUT_DIR / "openai-credentials.json"
    write_secret(path, creds)
    print(f"Вход выполнен: {creds['email'] or creds['subject']}")
    scp_hint(path, target, "openai-credentials.json")


# --- Geekist -----------------------------------------------------------------------------


def geekist_metadata() -> dict[str, Any]:
    try:
        meta = http_get_json(f"{GEEKIST}/.well-known/oauth-authorization-server")
    except (urllib.error.URLError, ValueError):
        meta = {}
    return {
        "issuer": meta.get("issuer") or GEEKIST,
        "authorization_endpoint": meta.get("authorization_endpoint") or f"{GEEKIST}/authorize",
        "token_endpoint": meta.get("token_endpoint") or f"{GEEKIST}/oauth/token",
        "registration_endpoint": meta.get("registration_endpoint") or f"{GEEKIST}/register",
    }


def connect_garmin(write: bool, target: str) -> None:
    meta = geekist_metadata()
    scope = "garmin:read offline_access" + (" garmin:write" if write else "")
    status, reg = http_post(
        meta["registration_endpoint"],
        body={
            "client_name": "telegram-coach",
            "redirect_uris": [GARMIN_REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": scope,
        },
    )
    if status not in (200, 201) or not isinstance(reg, dict) or not reg.get("client_id"):
        print(f"Регистрация клиента не удалась (HTTP {status}): {error_text(reg)}")
        if "redirect" in error_text(reg).lower():
            print(LOOPBACK_HINT.format(redirect=GARMIN_REDIRECT, port=GARMIN_PORT))
        raise SystemExit(2)
    client_id = reg["client_id"]

    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(32)
    cb = Callback(GARMIN_PORT, "/callback")
    query = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": GARMIN_REDIRECT,
        "scope": scope,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": GEEKIST_RESOURCE,
    }
    open_browser(f"{meta['authorization_endpoint']}?{urllib.parse.urlencode(query)}")
    params = cb.wait(GARMIN_REDIRECT)
    check_callback(params, state, GARMIN_REDIRECT, GARMIN_PORT)
    if params.get("iss") and params["iss"].rstrip("/") != meta["issuer"].rstrip("/"):
        raise SystemExit("Параметр iss в ответе не совпал с Geekist — вход прерван.")

    status, tok = http_post(
        meta["token_endpoint"],
        form={
            "grant_type": "authorization_code",
            "code": params["code"],
            "redirect_uri": GARMIN_REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": GEEKIST_RESOURCE,
        },
    )
    if status != 200 or not isinstance(tok, dict) or not tok.get("access_token"):
        print(f"Обмен кода на токены не удался (HTTP {status}): {error_text(tok)}")
        raise SystemExit(2)
    if not tok.get("refresh_token"):
        print("Предупреждение: сервис не выдал refresh_token — через час придётся войти заново.")
    expires = datetime.now(timezone.utc) + timedelta(seconds=int(tok.get("expires_in") or 3600))
    creds = {
        "client_id": client_id,
        "access_token": tok["access_token"],
        "refresh_token": tok.get("refresh_token", ""),
        "expires_at": expires.isoformat(),
        "scope": tok.get("scope") or scope,
        "token_endpoint": meta["token_endpoint"],
        "resource": GEEKIST_RESOURCE,
        "issuer": meta["issuer"],
        "saved_at": datetime.now(timezone.utc).isoformat(),
    }
    path = OUT_DIR / "geekist-credentials.json"
    write_secret(path, creds)
    print("Garmin (Geekist) подключён. Права:", creds["scope"])
    scp_hint(path, target, "geekist-credentials.json")


def main(argv: list[str] | None = None) -> None:
    global WAIT_SECONDS
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--scp-target", default="user@your-server", help="куда копировать: user@host")
    common.add_argument("--wait", type=int, default=900, help="сколько секунд ждать возврата из браузера")
    ap = argparse.ArgumentParser(description="Подключение аккаунтов для telegram-coach")
    sub = ap.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("openai", parents=[common], help="Sign in with ChatGPT")
    o.add_argument("--host-id", required=True, help="хост-ID сервера (urn:uuid:...)")
    g = sub.add_parser("garmin", parents=[common], help="Geekist (Garmin Connect)")
    g.add_argument("--write", action="store_true", help="запросить ещё и garmin:write")
    args = ap.parse_args(argv)
    WAIT_SECONDS = max(30, args.wait)
    if args.cmd == "openai":
        connect_openai(args.host_id, args.scp_target)
    else:
        connect_garmin(args.write, args.scp_target)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
