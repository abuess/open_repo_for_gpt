"""Слой модели: проверка чисел, бюджет, паузы по ошибкам, правила без модели."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.ai import provider as prov
from app.ai.provider import (
    MemoryBudget,
    PaidApiProvider,
    RulesOnly,
    SiwcProvider,
    build_provider,
    check_against_schema,
    check_phrase,
)
from app.ai.siwc import (
    SiwcConfigError,
    SiwcError,
    SiwcNotEligible,
    SiwcReauthRequired,
    SiwcResult,
    SiwcUnavailable,
    SiwcUsageLimit,
)

DRAFT = "Сегодня лёгкий день: прогулка 30 минут до 19:00. Сон был 6,5 ч."
FACTS = {"sleep_hours": 6.5, "steps": 10000, "plan": {"walk_min": 30}, "next_at": "19:00"}


class FakeClient:
    def __init__(self, *, text: str = "", calls: list[dict] | None = None, exc: Exception | None = None):
        self.text = text
        self.calls = calls or []
        self.exc = exc
        self.requests: list[dict] = []
        self.models_calls = 0

    async def list_models(self):
        self.models_calls += 1
        return [{"slug": "gpt-first", "visibility": "list"}, {"slug": "gpt-second", "visibility": "list"}]

    async def respond(self, **kw):
        self.requests.append(kw)
        if self.exc:
            raise self.exc
        return SiwcResult(text=self.text, function_calls=self.calls, model=kw["model"])


async def phrase(p, draft=DRAFT, facts=FACTS, history=None):
    return await p.phrase(instructions="Ты спокойный тренер.", facts=facts, draft=draft, history=history or [])


# --- проверка чисел ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer, ok",
    [
        ("Сегодня только прогулка 30 минут, начни до 19:00.", True),
        ("Сон 6.5 ч — значит, день лёгкий.", True),  # точка вместо запятой
        ("Цель — 10 000 шагов.", True),  # группировка разрядов
        ("Готовность 72%, иди гулять 30 минут.", False),  # придуманный балл
        ("Прогулка 35 минут.", False),
        ("Сон 6,4 ч.", False),
        ("Без чисел, просто погуляй.", True),
        ("Цель — 0 шагов.", False),  # часть «10 000» не считается отдельным числом
        ("Начни до 19:30.", False),  # время сверяется целиком
        ("Начни до 19:00.", True),
    ],
)
def test_check_phrase_numbers(answer, ok):
    assert (check_phrase(answer, DRAFT, FACTS) is not None) is ok


def test_check_phrase_length_and_empty():
    assert check_phrase("а" * 1501, DRAFT, FACTS) is None
    assert check_phrase("   ", DRAFT, FACTS) is None
    assert check_phrase("а" * 1500, DRAFT, FACTS) is not None


def test_numbers_from_nested_facts():
    facts = {"a": [{"b": 2.25}], "c": "вес 81,4 кг", "flag": True}
    assert check_phrase("2,25 и 81.4", "", facts)
    assert check_phrase("1", "", facts) is None  # True не превращается в 1


async def test_phrase_ok_and_request_shape():
    client = FakeClient(text="Сегодня прогулка 30 минут до 19:00.")
    p = SiwcProvider(client, "gpt-x", MemoryBudget(daily_limit=5))
    out = await phrase(p, history=[("user", "как я?"), ("coach", "нормально")])
    assert out == "Сегодня прогулка 30 минут до 19:00."
    req = client.requests[0]
    assert req["model"] == "gpt-x"
    assert "Ты спокойный тренер." in req["instructions"]
    assert "Не придумывай числа" in req["instructions"]
    items = req["input"]
    assert items[0]["role"] == "developer"
    payload = json.loads(items[0]["content"].split("\n", 1)[1])
    assert payload["draft"] == DRAFT and payload["facts"]["steps"] == 10000
    assert [i["role"] for i in items[1:]] == ["user", "assistant"]
    assert all(i["role"] != "system" for i in items)


async def test_phrase_rejects_invented_number():
    client = FakeClient(text="Готовность 85 из 100, гуляй 30 минут.")
    assert await phrase(SiwcProvider(client, "m", MemoryBudget())) is None


async def test_model_slug_from_list_cached():
    client = FakeClient(text="ок")
    p = SiwcProvider(client, None, MemoryBudget())
    await phrase(p, draft="ок")
    await phrase(p, draft="ок")
    assert client.models_calls == 1
    assert client.requests[0]["model"] == "gpt-first"


# --- extract ----------------------------------------------------------------------------

SCHEMA = {
    "type": "object",
    "properties": {"mood": {"type": "integer"}, "note": {"type": ["string", "null"]}, "sleep": {"type": "number"}},
    "required": ["mood"],
}


async def test_extract_ok():
    client = FakeClient(calls=[{"name": "record_checkin", "arguments": '{"mood": 7, "note": null}'}])
    p = SiwcProvider(client, "m", MemoryBudget())
    out = await p.extract(text="настроение 7", context={"date": "2026-12-22"}, schema=SCHEMA, schema_name="checkin")
    assert out == {"mood": 7, "note": None}
    tool = client.requests[0]["tools"][0]
    assert tool["type"] == "function" and tool["name"] == "record_checkin" and tool["parameters"] == SCHEMA


@pytest.mark.parametrize(
    "calls",
    [
        [],
        [{"name": "record_checkin", "arguments": "{bad json"}],
        [{"name": "record_checkin", "arguments": '{"note": "x"}'}],  # нет обязательного
        [{"name": "record_checkin", "arguments": '{"mood": "семь"}'}],  # тип
        [{"name": "record_checkin", "arguments": '{"mood": true}'}],  # bool не integer
        [{"name": "record_other", "arguments": '{"mood": 7}'}],
        [{"name": "record_checkin", "arguments": '{"mood": 7}'}] * 2,  # не ровно один вызов
    ],
)
async def test_extract_rejects(calls):
    p = SiwcProvider(FakeClient(calls=calls), "m", MemoryBudget())
    assert await p.extract(text="x", context={}, schema=SCHEMA, schema_name="checkin") is None


def test_schema_check_number_accepts_int():
    assert check_against_schema({"mood": 1, "sleep": 7}, SCHEMA) == {"mood": 1, "sleep": 7}
    assert check_against_schema([1], SCHEMA) is None


# --- бюджет -----------------------------------------------------------------------------


async def test_memory_budget_daily_limit():
    day = [date(2026, 12, 22)]
    b = MemoryBudget(daily_limit=2, today_fn=lambda: day[0])
    client = FakeClient(text="ок")
    p = SiwcProvider(client, "m", b)
    assert await phrase(p, draft="ок") == "ок"
    assert await phrase(p, draft="ок") == "ок"
    assert await phrase(p, draft="ок") is None  # лимит исчерпан
    assert len(client.requests) == 2
    day[0] = date(2026, 12, 23)
    assert await phrase(p, draft="ок") == "ок"


async def test_usage_limit_pauses_three_hours():
    b = MemoryBudget()
    client = FakeClient(exc=SiwcUsageLimit())
    p = SiwcProvider(client, "m", b)
    before = datetime.now(timezone.utc)
    assert await phrase(p) is None
    assert b.paused_until - before >= timedelta(hours=3) - timedelta(seconds=5)
    assert b.paused_until - before < timedelta(hours=3, minutes=1)
    assert p.last_problem is None  # не требует действий владельца
    assert await phrase(p) is None
    assert len(client.requests) == 1  # во время паузы не звоним


@pytest.mark.parametrize(
    "exc, problem",
    [
        (SiwcNotEligible(), "not_eligible"),
        (SiwcReauthRequired("invalid_grant"), "reauth_required"),
        (SiwcConfigError(), "config_error"),
    ],
)
async def test_problem_pauses_thirty_days(exc, problem):
    b = MemoryBudget()
    client = FakeClient(exc=exc)
    p = SiwcProvider(client, "m", b)
    assert await phrase(p) is None
    assert b.paused_until - datetime.now(timezone.utc) > timedelta(days=29)
    assert p.last_problem == problem
    assert b.failures


@pytest.mark.parametrize("exc", [SiwcUnavailable(), SiwcError("timeout"), RuntimeError("boom")])
async def test_transient_errors_no_pause(exc):
    b = MemoryBudget()
    client = FakeClient(exc=exc)
    p = SiwcProvider(client, "m", b)
    assert await phrase(p) is None
    assert b.paused_until is None
    assert sum(b.failures.values()) == 1


# --- правила и сборка -------------------------------------------------------------------


async def test_rules_only_and_paid_api_return_none():
    for p in (RulesOnly(), PaidApiProvider()):
        assert await phrase(p) is None
        assert await p.extract(text="x", context={}, schema=SCHEMA, schema_name="c") is None


def _settings(tmp_path, scopes=("chatgpt.tokens.use.direct",)):
    cred = tmp_path / "openai-credentials.json"
    cred.write_text(json.dumps({"access_token": "a", "refresh_token": "r", "client_id": "c", "scopes": list(scopes)}))
    return SimpleNamespace(
        openai_credentials_path=cred,
        openai_host_id_path=tmp_path / "host",
        model_slug="",
        model_daily_budget=30,
        paid_api_enabled=False,
    )


def test_build_provider(tmp_path, monkeypatch):
    monkeypatch.setattr(prov, "_CLIENTS", {})
    monkeypatch.setattr(prov, "_PROVIDERS", {})
    s = _settings(tmp_path)
    assert isinstance(build_provider(s, None, {"model_enabled": False}), RulesOnly)
    p = build_provider(s, None, {"model_enabled": True})
    assert isinstance(p, SiwcProvider)
    assert build_provider(s, None, {"model_enabled": True}) is p  # один клиент и один замок на процесс


def test_build_provider_without_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(prov, "_CLIENTS", {})
    monkeypatch.setattr(prov, "_PROVIDERS", {})
    s = _settings(tmp_path, scopes=("openid",))
    assert isinstance(build_provider(s, None, {"model_enabled": True}), RulesOnly)


# --- бюджет в БД (на сервере) -----------------------------------------------------------


@pytest.mark.db
async def test_db_budget(clean_db):
    from app.storage.db import session_scope

    b = prov.DbModelBudget(session_scope, daily_limit=2)
    assert await b.allow()  # allow() резервирует вызов
    await b.record(True)
    assert await b.allow()
    await b.record(False, "timeout")
    assert not await b.allow()  # два вызова за сутки — лимит


@pytest.mark.db
async def test_db_budget_parallel_reservations_do_not_exceed_limit(clean_db):
    import asyncio

    from app.storage.db import session_scope

    b = prov.DbModelBudget(session_scope, daily_limit=3)
    results = await asyncio.gather(*(b.allow() for _ in range(8)))
    assert sum(results) == 3


@pytest.mark.db
async def test_db_budget_pause_survives_day_change(clean_db):
    from sqlalchemy import update

    from app.storage.db import session_scope
    from app.storage.models import ModelUsage

    b = prov.DbModelBudget(session_scope, daily_limit=10)
    await b.pause(datetime.now(timezone.utc) + timedelta(days=30), "reauth_required:invalid_grant")
    # пауза записана «вчера» — всё равно действует сегодня
    async with session_scope() as s:
        await s.execute(update(ModelUsage).values(local_date=date(2000, 1, 1)))
    fresh = prov.DbModelBudget(session_scope, daily_limit=10)
    assert not await fresh.allow()
    assert fresh.last_problem == "reauth_required"


async def test_describe_photo_sends_image_and_allows_estimates():
    client = FakeClient(text="Лосось с овощами, примерно 450–600 ккал и 35–45 г белка.")
    p = SiwcProvider(client, "m", MemoryBudget())
    out = await p.describe_photo(instructions="Ты тренер.", image=b"\xff\xd8jpeg", mime="image/jpeg",
                                 caption="Не записывай, просто скажи что увидел", facts={"target": {"kcal": 2600}})
    assert out and "450" in out
    content = client.requests[0]["input"][1]["content"]
    assert content[0] == {"type": "input_text", "text": "Не записывай, просто скажи что увидел"}
    assert content[1]["type"] == "input_image" and content[1]["image_url"].startswith("data:image/jpeg;base64,")
    assert "примерно" in client.requests[0]["instructions"]


async def test_describe_photo_rejects_oversized_image():
    client = FakeClient(text="x")
    p = SiwcProvider(client, "m", MemoryBudget())
    big = b"0" * (prov.MAX_IMAGE_BYTES + 1)
    assert await p.describe_photo(instructions="", image=big, mime="image/jpeg", caption="", facts={}) is None
    assert client.requests == []


def chat_args(**kw):
    return {"instructions": "Ты тренер.", "facts": {"еда_сегодня": "нет"}, "action_schema": {"type": "object"},
            "history": [("note", "Переписка за вчера:"), ("coach", "Сколько съел?"), ("user", "50 г сушек")], **kw}


async def test_chat_returns_text_and_actions():
    args = {"reply": "Сушки — **почти** одни углеводы.", "actions": [{"type": "food_add", "kcal": 190}, "мусор"]}
    client = FakeClient(calls=[{"name": "answer", "arguments": json.dumps(args, ensure_ascii=False)}])
    r = await SiwcProvider(client, "m", MemoryBudget(10)).chat(**chat_args())
    assert r.text == "Сушки — почти одни углеводы." and r.actions == [{"type": "food_add", "kcal": 190}]
    req = client.requests[-1]
    assert [i["role"] for i in req["input"]] == ["developer", "developer", "assistant", "user"]
    assert req["tools"][0]["name"] == "answer" and "Не жалей" in req["instructions"]


async def test_chat_survives_plain_text_and_broken_arguments():
    p = SiwcProvider(FakeClient(text="Просто ответ."), "m", MemoryBudget(10))
    r = await p.chat(**chat_args())
    assert r.text == "Просто ответ." and r.actions == []
    p = SiwcProvider(FakeClient(calls=[{"name": "answer", "arguments": "{oops"}]), "m", MemoryBudget(10))
    assert await p.chat(**chat_args()) is None
    for rules in (RulesOnly(), PaidApiProvider()):
        assert await rules.chat(**chat_args()) is None


def test_markdown_bold_is_removed():
    assert prov.check_phrase("Итог — **15 сентября**.", "15 сентября", {}) == "Итог — 15 сентября."
