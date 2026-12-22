"""Клиент Sign in with ChatGPT: refresh, SSE, коды ошибок, запрещённые поля. Без сети."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from app.ai import siwc
from app.ai.siwc import (
    SiwcClient,
    SiwcConfigError,
    SiwcError,
    SiwcIncomplete,
    SiwcNotEligible,
    SiwcReauthRequired,
    SiwcUnavailable,
    SiwcUnsupported,
    SiwcUsageLimit,
    import_credentials,
)

ACCESS = "acc-SECRET-0"
REFRESH = "ref-SECRET-0"


def creds(fresh: bool = True, **over) -> dict:
    saved = datetime.now(timezone.utc) - (timedelta(minutes=1) if fresh else timedelta(hours=2))
    data = {
        "email": "owner@example.com",
        "issuer": "https://auth.openai.com",
        "subject": "user-123",
        "client_id": "issued-client-1",
        "ext_agent_host_id": "urn:uuid:00000000-0000-4000-8000-000000000001",
        "id_token": "x.y.z",
        "access_token": ACCESS,
        "refresh_token": REFRESH,
        "token_type": "Bearer",
        "expires_in": 3600,
        "scopes": ["openid", "offline_access", "chatgpt.tokens.use.direct"],
        "saved_at": saved.isoformat(),
    }
    data.update(over)
    return data


def sse(*events: tuple[str, dict]) -> bytes:
    out = []
    for name, data in events:
        out.append(f"event: {name}\ndata: {json.dumps(data)}\n\n")
    return "".join(out).encode()


def completed(model: str = "gpt-test") -> tuple[str, dict]:
    return ("response.completed", {"type": "response.completed", "response": {"model": model, "status": "completed"}})


OK_STREAM = sse(
    ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "При"}),
    ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "вет"}),
    completed(),
)


class Server:
    """Фейковый auth.openai.com + api.openai.com на httpx.MockTransport."""

    def __init__(self):
        self.token_calls: list[dict] = []
        self.responses_calls: list[dict] = []
        self.response_queue: list[httpx.Response] = []
        self.token_queue: list[httpx.Response] = []
        self.models: dict = {"models": []}
        self.counter = 0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/accounts/oauth/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_calls.append(form)
            await asyncio.sleep(0.02)  # окно для гонки
            if self.token_queue:
                return self.token_queue.pop(0)
            self.counter += 1
            return httpx.Response(
                200,
                json={
                    "access_token": f"acc-SECRET-{self.counter}",
                    "refresh_token": f"ref-SECRET-{self.counter}",
                    "id_token": "a.b.c",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "openid offline_access chatgpt.tokens.use.direct",
                    "earliest_refresh_at": None,
                },
            )
        if request.url.path == "/v1/responses":
            self.responses_calls.append(
                {"auth": request.headers.get("authorization"), "body": json.loads(request.content)}
            )
            if self.response_queue:
                return self.response_queue.pop(0)
            return httpx.Response(200, content=OK_STREAM, headers={"content-type": "text/event-stream"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json=self.models)
        return httpx.Response(404)


@pytest.fixture
def server():
    return Server()


def make_client(tmp_path: Path, server: Server, data: dict | None = None) -> SiwcClient:
    path = tmp_path / "openai-credentials.json"
    path.write_text(json.dumps(data or creds()), encoding="utf-8")
    http = httpx.AsyncClient(transport=httpx.MockTransport(server.handler))
    client = SiwcClient(path, tmp_path / "openai-host-id", http=http)
    client.sleeps = []

    async def fake_sleep(s: float) -> None:
        client.sleeps.append(s)

    client._sleep = fake_sleep
    return client


async def ask(client: SiwcClient, **kw):
    return await client.respond(
        model="gpt-test", instructions="Коротко.", input=[{"role": "user", "content": "привет"}], **kw
    )


# --- refresh ----------------------------------------------------------------------------


async def test_refresh_rotates_and_saves(tmp_path, server):
    client = make_client(tmp_path, server, creds(fresh=False))
    await client.ensure_fresh()
    assert len(server.token_calls) == 1
    form = server.token_calls[0]
    assert form == {
        "grant_type": "refresh_token",
        "client_id": "issued-client-1",
        "refresh_token": REFRESH,
        "resource": "https://api.openai.com/v1",
    }
    saved = json.loads(client.credentials_path.read_text(encoding="utf-8"))
    assert saved["refresh_token"] == "ref-SECRET-1"
    assert saved["access_token"] == "acc-SECRET-1"
    assert "chatgpt.tokens.use.direct" in saved["scopes"]
    if sys.platform != "win32":
        assert (os.stat(client.credentials_path).st_mode & 0o777) == 0o600


async def test_fresh_token_not_refreshed(tmp_path, server):
    client = make_client(tmp_path, server)
    await client.ensure_fresh()
    assert server.token_calls == []


async def test_refresh_ahead_of_expiry(tmp_path, server):
    near = (datetime.now(timezone.utc) - timedelta(seconds=3600 - 120)).isoformat()  # осталось 2 минуты
    client = make_client(tmp_path, server, creds(saved_at=near))
    await client.ensure_fresh()
    assert len(server.token_calls) == 1


async def test_parallel_requests_refresh_once(tmp_path, server):
    client = make_client(tmp_path, server, creds(fresh=False))
    results = await asyncio.gather(*(ask(client) for _ in range(5)))
    assert all(r.text == "Привет" for r in results)
    assert len(server.token_calls) == 1
    assert {c["auth"] for c in server.responses_calls} == {"Bearer acc-SECRET-1"}


@pytest.mark.parametrize(
    "code",
    [
        "invalid_grant",
        "invalid_refresh_token",
        "token_expired",
        "refresh_token_expired",
        "refresh_token_invalidated",
        "refresh_token_reused",
    ],
)
async def test_refresh_reauth_codes(tmp_path, server, code):
    client = make_client(tmp_path, server, creds(fresh=False))
    server.token_queue.append(httpx.Response(400, json={"error": code, "error_description": "x"}))
    with pytest.raises(SiwcReauthRequired) as ei:
        await client.ensure_fresh()
    assert ei.value.code == code
    saved = json.loads(client.credentials_path.read_text(encoding="utf-8"))
    assert saved["refresh_token"] == REFRESH  # токены не удалены
    assert client.reauth_required
    with pytest.raises(SiwcReauthRequired):  # повторно в сеть не ходим
        await client.ensure_fresh()
    assert len(server.token_calls) == 1


async def test_refresh_invalid_client(tmp_path, server):
    client = make_client(tmp_path, server, creds(fresh=False))
    server.token_queue.append(httpx.Response(401, json={"error": "invalid_client"}))
    with pytest.raises(SiwcConfigError):
        await client.ensure_fresh()


async def test_missing_scope_not_eligible(tmp_path, server):
    client = make_client(tmp_path, server, creds(scopes=["openid"]))
    assert not client.available()
    with pytest.raises(SiwcNotEligible):
        await ask(client)


async def test_available(tmp_path, server):
    client = make_client(tmp_path, server)
    assert client.available()
    client.credentials_path.unlink()
    assert not client.available()


# --- SSE --------------------------------------------------------------------------------


async def test_sse_text_and_request_shape(tmp_path, server):
    client = make_client(tmp_path, server)
    res = await ask(client)
    assert res.text == "Привет"
    assert res.model == "gpt-test"
    body = server.responses_calls[0]["body"]
    assert body["store"] is False and body["stream"] is True
    assert body["instructions"] == "Коротко."
    assert body["input"] == [{"role": "user", "content": "привет"}]
    assert server.responses_calls[0]["auth"] == f"Bearer {ACCESS}"


async def test_sse_function_call(tmp_path, server):
    client = make_client(tmp_path, server)
    server.response_queue.append(
        httpx.Response(
            200,
            content=sse(
                (
                    "response.output_item.done",
                    {
                        "type": "response.output_item.done",
                        "item": {
                            "type": "function_call",
                            "name": "record_checkin",
                            "arguments": '{"mood": 7}',
                            "call_id": "call_1",
                        },
                    },
                ),
                ("response.output_item.done", {"item": {"type": "message", "content": []}}),
                completed(),
            ),
        )
    )
    tool = {"type": "function", "name": "record_checkin", "parameters": {"type": "object"}}
    res = await ask(client, tools=[tool], text_format={"type": "text"})
    assert res.function_calls == [{"name": "record_checkin", "arguments": '{"mood": 7}', "call_id": "call_1"}]
    body = server.responses_calls[0]["body"]
    assert body["tools"] == [tool]
    assert body["text"] == {"format": {"type": "text"}}


async def test_sse_text_fallback_from_completed(tmp_path, server):
    client = make_client(tmp_path, server)
    resp = {
        "model": "gpt-x",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "ок"}]}],
    }
    server.response_queue.append(httpx.Response(200, content=sse(("response.completed", {"response": resp}))))
    res = await ask(client)
    assert res.text == "ок" and res.model == "gpt-x"


async def test_sse_without_event_lines_uses_type(tmp_path, server):
    client = make_client(tmp_path, server)
    body = (
        'data: {"type":"response.output_text.delta","delta":"да"}\n\n'
        'data: {"type":"response.completed","response":{"model":"m"}}\n\n'
        "data: [DONE]\n\n"
    )
    server.response_queue.append(httpx.Response(200, content=body.encode()))
    assert (await ask(client)).text == "да"


async def test_stream_without_completed_is_incomplete(tmp_path, server):
    client = make_client(tmp_path, server)
    server.response_queue.append(
        httpx.Response(200, content=sse(("response.output_text.delta", {"delta": "обры"})))
    )
    with pytest.raises(SiwcIncomplete):
        await ask(client)


async def test_response_incomplete(tmp_path, server):
    client = make_client(tmp_path, server)
    server.response_queue.append(
        httpx.Response(
            200,
            content=sse(("response.incomplete", {"response": {"incomplete_details": {"reason": "max_output_tokens"}}})),
        )
    )
    with pytest.raises(SiwcIncomplete) as ei:
        await ask(client)
    assert ei.value.code == "max_output_tokens"


# --- Коды ошибок ------------------------------------------------------------------------


def err(status: int, code: str, param: str | None = None) -> httpx.Response:
    e = {"code": code, "message": "m"}
    if param:
        e["param"] = param
    return httpx.Response(status, json={"error": e})


def failed(code: str) -> httpx.Response:
    return httpx.Response(200, content=sse(("response.failed", {"response": {"error": {"code": code}}})))


@pytest.mark.parametrize("via_stream", [False, True])
async def test_usage_limit(tmp_path, server, via_stream):
    client = make_client(tmp_path, server)
    code = "subscription_sharing_usage_limit_exceeded"
    server.response_queue.append(failed(code) if via_stream else err(429, code))
    with pytest.raises(SiwcUsageLimit) as ei:
        await ask(client)
    assert ei.value.code == code
    assert len(server.responses_calls) == 1


@pytest.mark.parametrize("code", ["subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable"])
async def test_unavailable_bounded_backoff(tmp_path, server, code):
    client = make_client(tmp_path, server)
    server.response_queue.extend([err(503, code), err(503, code), failed(code)])
    with pytest.raises(SiwcUnavailable):
        await ask(client)
    assert len(server.responses_calls) == 3
    assert client.sleeps == [2.0, 6.0]


async def test_unavailable_then_success(tmp_path, server):
    client = make_client(tmp_path, server)
    server.response_queue.append(httpx.Response(503, json={"detail": "busy"}))
    res = await ask(client)
    assert res.text == "Привет"
    assert client.sleeps == [2.0]


@pytest.mark.parametrize("via_stream", [False, True])
async def test_not_eligible(tmp_path, server, via_stream):
    client = make_client(tmp_path, server)
    code = "subscription_sharing_user_not_eligible"
    server.response_queue.append(failed(code) if via_stream else err(403, code))
    with pytest.raises(SiwcNotEligible):
        await ask(client)


async def test_403_detail_only(tmp_path, server):
    client = make_client(tmp_path, server)
    server.response_queue.append(httpx.Response(403, json={"detail": "Forbidden"}))
    with pytest.raises(SiwcNotEligible):
        await ask(client)


async def test_unsupported_capability_no_retry(tmp_path, server):
    client = make_client(tmp_path, server)
    server.response_queue.append(err(400, "subscription_sharing_unsupported_capability", param="reasoning"))
    with pytest.raises(SiwcUnsupported) as ei:
        await ask(client)
    assert ei.value.param == "reasoning"
    assert len(server.responses_calls) == 1


async def test_route_not_supported(tmp_path, server):
    client = make_client(tmp_path, server)
    server.response_queue.append(err(404, "subscription_sharing_route_not_supported"))
    with pytest.raises(SiwcUnsupported):
        await ask(client)


async def test_invalid_user_refresh_once_then_ok(tmp_path, server):
    client = make_client(tmp_path, server)
    server.response_queue.append(err(401, "subscription_sharing_invalid_user"))
    res = await ask(client)
    assert res.text == "Привет"
    assert len(server.token_calls) == 1
    assert [c["auth"] for c in server.responses_calls] == [f"Bearer {ACCESS}", "Bearer acc-SECRET-1"]


async def test_invalid_user_twice_reauth(tmp_path, server):
    client = make_client(tmp_path, server)
    server.response_queue.extend(
        [httpx.Response(401, json={"detail": "Unauthorized"}), err(401, "subscription_sharing_invalid_user")]
    )
    with pytest.raises(SiwcReauthRequired):
        await ask(client)
    assert len(server.token_calls) == 1
    assert len(server.responses_calls) == 2


async def test_error_event_in_stream(tmp_path, server):
    client = make_client(tmp_path, server)
    server.response_queue.append(
        httpx.Response(
            200, content=sse(("error", {"type": "error", "code": "subscription_sharing_usage_limit_exceeded"}))
        )
    )
    with pytest.raises(SiwcUsageLimit):
        await ask(client)


async def test_all_errors_have_code(tmp_path, server):
    client = make_client(tmp_path, server)
    server.response_queue.append(httpx.Response(500, json={}))
    with pytest.raises(SiwcError) as ei:
        await ask(client)
    assert ei.value.code == "http_500"
    for cls in (SiwcReauthRequired, SiwcConfigError, SiwcNotEligible, SiwcUsageLimit, SiwcUnavailable, SiwcUnsupported, SiwcIncomplete):
        assert issubclass(cls, SiwcError)
        assert cls().code


async def test_tokens_never_logged(tmp_path, server, caplog):
    caplog.set_level(logging.DEBUG)
    client = make_client(tmp_path, server, creds(fresh=False))
    server.response_queue.extend([err(401, "subscription_sharing_invalid_user")] * 2)
    with pytest.raises(SiwcReauthRequired) as ei:
        await ask(client)
    text = caplog.text + str(ei.value)
    assert "SECRET" not in text


# --- Запрещённые поля -------------------------------------------------------------------


@pytest.mark.parametrize("field", sorted(siwc.FORBIDDEN_FIELDS))
async def test_forbidden_fields(tmp_path, server, field):
    client = make_client(tmp_path, server)
    with pytest.raises(ValueError):
        await ask(client, **{field: 1})
    assert server.responses_calls == []


async def test_system_role_forbidden(tmp_path, server):
    client = make_client(tmp_path, server)
    with pytest.raises(ValueError):
        await client.respond(model="m", instructions="", input=[{"role": "system", "content": "x"}])


def test_validate_body_requires_store_false():
    with pytest.raises(ValueError):
        siwc.validate_body({"model": "m", "instructions": "", "input": [], "store": True, "stream": True})


# --- Модели -----------------------------------------------------------------------------


async def test_list_models_only_listed(tmp_path, server):
    client = make_client(tmp_path, server)
    server.models = {
        "models": [
            {"slug": "gpt-a", "display_name": "A", "visibility": "list"},
            {"slug": "gpt-hidden", "display_name": "H", "visibility": "hide"},
            {"slug": "gpt-b", "display_name": "B", "visibility": "list"},
        ]
    }
    assert [m["slug"] for m in await client.list_models()] == ["gpt-a", "gpt-b"]


# --- Импорт -----------------------------------------------------------------------------


def test_import_keeps_vm_host_id(tmp_path):
    host = tmp_path / "secrets" / "openai-host-id"
    host.parent.mkdir()
    host.write_text("urn:uuid:11111111-1111-4111-8111-111111111111\n", encoding="utf-8")
    src = tmp_path / "in.json"
    src.write_text(json.dumps(creds(ext_agent_host_id="urn:uuid:22222222-2222-4222-8222-222222222222")))
    dst = tmp_path / "secrets" / "openai-credentials.json"
    (dst.parent / "openai-credentials.json.reauth").write_text("{}")
    import_credentials(src, dst, host)
    assert host.read_text(encoding="utf-8").strip() == "urn:uuid:11111111-1111-4111-8111-111111111111"
    assert json.loads(dst.read_text(encoding="utf-8"))["refresh_token"] == REFRESH
    assert not (dst.parent / "openai-credentials.json.reauth").exists()
    if sys.platform != "win32":
        assert (os.stat(dst).st_mode & 0o777) == 0o600


def test_import_creates_host_id(tmp_path):
    src = tmp_path / "in.json"
    src.write_text(json.dumps(creds()))
    host = tmp_path / "host"
    import_credentials(src, tmp_path / "out.json", host)
    assert host.read_text(encoding="utf-8").startswith("urn:uuid:")


@pytest.mark.parametrize(
    "over, exc",
    [
        ({"scopes": ["openid"]}, SiwcNotEligible),
        ({"client_id": "dynamic_agent_client"}, SiwcConfigError),
        ({"refresh_token": ""}, SiwcConfigError),
        ({"issuer": "https://evil.example"}, SiwcConfigError),
    ],
)
def test_import_rejects(tmp_path, over, exc):
    src = tmp_path / "in.json"
    src.write_text(json.dumps(creds(**over)))
    with pytest.raises(exc):
        import_credentials(src, tmp_path / "out.json", tmp_path / "host")
    assert not (tmp_path / "out.json").exists()
