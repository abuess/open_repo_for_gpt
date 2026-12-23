"""Синхронизация Garmin: выбор инструментов и аргументов (без БД) и запись в PostgreSQL (@db)."""

from __future__ import annotations

import copy
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.garmin.client import Notice, ToolInfo, ToolResult, parse_tool_result
from app.garmin.sync import GarminSync, SyncReport, build_range_calls, find_category_tool

FIX = Path(__file__).parent / "fixtures" / "garmin"
TODAY = date(2026, 12, 22)


def load(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def tool(name: str, props: dict | None = None, required: list[str] | None = None) -> ToolInfo:
    return ToolInfo(name, "", {"type": "object", "properties": props or {}, "required": required or []})


RANGE = {"startDate": {"type": "string", "format": "date"}, "endDate": {"type": "string"}}
TOOLS = [
    tool(
        "garmin_get_daily_summaries",
        {**RANGE, "metrics": {"type": "array", "items": {"enum": ["steps", "stress", "bodyBattery"]}}},
        ["startDate", "endDate"],
    ),
    tool("garmin_get_daily_health", {"date": {"type": "string"}, "metric": {"type": "string"}}, ["date", "metric"]),
    tool("garmin_get_sleep_details", {"date": {"type": "string"}}, ["date"]),
    tool("garmin_get_sleep_history", RANGE, ["startDate", "endDate"]),
    tool("garmin_get_hrv_history", RANGE),
    tool(
        "garmin_list_activities",
        {**RANGE, "limit": {"type": "integer", "maximum": 2}, "start": {"type": "integer"}},
    ),
    tool("garmin_create_workout", {"workout": {"type": "object"}}),
]


def ok(payload) -> ToolResult:
    """Успешный ответ, разобранный так же, как настоящий (с конвертом уведомлений)."""
    return parse_tool_result({"structuredContent": payload, "content": []})


class FakeClient:
    def __init__(self, handlers: dict, tools=TOOLS):
        self.handlers = handlers
        self.tools = tools
        self.calls: list[tuple[str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def list_tools(self):
        return self.tools

    async def call(self, name, args):
        self.calls.append((name, args))
        h = self.handlers.get(name)
        if h is None:
            return ToolResult(None, f"unexpected tool {name}", True)
        res = h(args)
        if isinstance(res, Exception):
            raise res
        return res


# --- без БД ------------------------------------------------------------------------------


def test_range_calls_chunked_with_metrics():
    calls = build_range_calls(TOOLS[0], date(2026, 11, 25), TODAY)
    assert [c["startDate"] for c in calls] == ["2026-11-25", "2026-12-09"]
    assert calls[-1]["endDate"] == "2026-12-22"
    assert calls[0]["metrics"] == ["steps", "stress", "bodyBattery"]


def test_single_date_calls_and_unfillable_schema():
    calls = build_range_calls(TOOLS[2], date(2026, 12, 20), TODAY)
    assert calls == [{"date": "2026-12-20"}, {"date": "2026-12-21"}, {"date": "2026-12-22"}]
    assert build_range_calls(TOOLS[1], TODAY, TODAY) is None  # metric не умеем заполнить
    assert build_range_calls(tool("garmin_get_x", {"days": {"type": "integer"}}), date(2026, 12, 20), TODAY) == [
        {"days": 3}
    ]


def test_tool_choice_by_name():
    assert find_category_tool(TOOLS, "summary").name == "garmin_get_daily_summaries"
    assert find_category_tool(TOOLS, "sleep").name == "garmin_get_sleep_history"
    assert find_category_tool(TOOLS, "hrv").name == "garmin_get_hrv_history"
    assert find_category_tool(TOOLS, "stress") is None
    assert find_category_tool(TOOLS, "activities").name == "garmin_list_activities"


async def test_activities_pagination_by_offset():
    acts = load("activities.json")["activities"]
    extra = copy.deepcopy(acts[0])
    extra.update(activityId=1234567892, startTimeLocal="2026-12-20 08:00:00", startTimeGMT="2026-12-20 05:00:00")
    pages = {0: acts, 2: [extra], 3: []}

    def handler(args):
        return ok({"activities": pages[args["start"]]})

    client = FakeClient({"garmin_list_activities": handler})
    sync = GarminSync(lambda: client, None, lambda: TODAY)
    out = await sync._activities(client, TOOLS[5], date(2026, 12, 20), TODAY, SyncReport())
    assert sorted(a.garmin_id for a in out) == ["1234567890", "1234567891", "1234567892"]
    assert [c[1]["start"] for c in client.calls] == [0, 2]  # неполная страница — конец
    assert client.calls[0][1]["limit"] == 2 and client.calls[0][1]["startDate"] == "2026-12-20"


async def test_old_activities_are_loaded_when_window_is_empty():
    """Живой случай 23.12: последняя тренировка была в сентябре, и бот не видел ничего."""
    old = copy.deepcopy(load("activities.json")["activities"][0])
    old.update(activityId=5, startTimeLocal="2026-09-15 20:21:55", startTimeGMT="2026-09-15 17:21:55")

    def handler(args):
        return ok({"activities": [] if "startDate" in args else [old]})

    client = FakeClient({"garmin_list_activities": handler})
    out = await GarminSync(lambda: client, None, lambda: TODAY)._activities(
        client, TOOLS[5], date(2026, 12, 20), TODAY, SyncReport())
    assert [a.garmin_id for a in out] == ["5"]
    assert client.calls[-1][1] == {"limit": 2}


# --- с БД --------------------------------------------------------------------------------


def handlers(steps_today: int = 3120, sleep_error: bool = False):
    summaries = load("daily_summaries.json")
    summaries["days"][2]["totalSteps"] = steps_today
    summaries["geekistMessageDelivery"] = {
        "serviceAnnouncements": [{"id": "svc-1", "text": "Новая версия сервиса.", "actionRequired": True}]
    }

    def sleep(args):
        if sleep_error:
            return ToolResult(None, "internal error", True)
        return ok({"date": args["endDate"], "data": load("sleep.json")})

    return {
        "garmin_get_daily_summaries": lambda a: ok(summaries),
        "garmin_get_sleep_history": sleep,
        "garmin_get_hrv_history": lambda a: ok(load("hrv.json")),
        "garmin_list_activities": lambda a: ok(load("activities.json") if a.get("start", 0) == 0 else {"activities": []}),
    }


def make_sync(client, now):
    from app.storage.db import session_scope

    return GarminSync(lambda: client, session_scope, lambda: TODAY, now_fn=lambda: now[0])


async def rows(model):
    from sqlalchemy import select

    from app.storage.db import session_scope

    async with session_scope() as s:
        return list((await s.execute(select(model))).scalars())


@pytest.mark.db
async def test_upsert_without_duplicates(clean_db):
    from app.storage.models import GarminActivity, MetricSample, ServiceNotice

    now = [datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)]
    report = await make_sync(FakeClient(handlers()), now).refresh_recent(days=3)
    assert report.errors == {}
    assert report.updated["summary"] > 0 and report.updated["activities"] == 2
    first = await rows(MetricSample)

    now[0] += timedelta(minutes=30)
    report2 = await make_sync(FakeClient(handlers(steps_today=5000)), now).refresh_recent(days=3)
    assert report2.errors == {}
    second = await rows(MetricSample)
    assert len(second) == len(first)
    keys = [(r.source, r.metric, r.metric_date) for r in second]
    assert len(keys) == len(set(keys))
    steps = {r.metric_date: r for r in second if r.metric == "steps"}
    assert steps[TODAY].value == 5000 and steps[TODAY].completeness == "partial"
    assert steps[date(2026, 12, 20)].value == 0 and steps[date(2026, 12, 20)].completeness == "complete"
    assert steps[TODAY].received_at == now[0]
    assert len(await rows(GarminActivity)) == 2
    notices = await rows(ServiceNotice)
    assert [(n.notice_id, n.action_required) for n in notices] == [("svc-1", True)]


@pytest.mark.db
async def test_linked_is_kept(clean_db):
    from app.storage.db import session_scope
    from app.storage.models import GarminActivity

    async with session_scope() as s:
        s.add(GarminActivity(garmin_id="1234567890", name="старое", linked=True))
    now = [datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)]
    await make_sync(FakeClient(handlers()), now).refresh_recent(days=3)
    acts = {a.garmin_id: a for a in await rows(GarminActivity)}
    assert acts["1234567890"].linked is True
    assert acts["1234567890"].name == "Силовая"
    assert acts["1234567891"].linked is False


@pytest.mark.db
async def test_one_category_error_does_not_break_others(clean_db):
    from app.storage.models import GarminSync as SyncRow
    from app.storage.models import MetricSample

    now = [datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)]
    report = await make_sync(FakeClient(handlers(sleep_error=True)), now).refresh_recent(days=3)
    assert "sleep" in report.errors
    assert report.updated["summary"] > 0 and report.updated["hrv"] > 0 and report.updated["activities"] == 2
    sync_rows = {r.category: r for r in await rows(SyncRow)}
    assert sync_rows["sleep"].last_error and sync_rows["sleep"].last_success_at is None
    assert sync_rows["summary"].last_error == "" and sync_rows["summary"].last_success_at == now[0]
    assert sync_rows["summary"].last_complete_date == date(2026, 12, 22)  # утро сегодня — complete
    assert not [r for r in await rows(MetricSample) if r.metric == "sleep_seconds"]


@pytest.mark.db
async def test_crash_in_category_is_isolated(clean_db):
    h = handlers()
    h["garmin_get_hrv_history"] = lambda a: ValueError("bad payload")
    now = [datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)]
    report = await make_sync(FakeClient(h), now).refresh_recent(days=3)
    assert report.errors == {"hrv": "ValueError"}
    assert report.updated["activities"] == 2


@pytest.mark.db
async def test_throttle_and_retry_after(clean_db):
    from app.storage.models import GarminSync as SyncRow

    now = [datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)]
    h = handlers()
    h["garmin_get_sleep_history"] = lambda a: ToolResult(None, "Too many requests. Retry after 600 seconds", True, retry_after=600.0)
    client = FakeClient(h)
    report = await make_sync(client, now).refresh_recent(days=3)
    assert report.errors["sleep"] == "rate_limited"
    assert "hrv" in report.skipped and "activities" in report.skipped  # после лимита дальше не идём
    sync_rows = {r.category: r for r in await rows(SyncRow)}
    assert sync_rows["sleep"].retry_after == now[0] + timedelta(seconds=600)

    now[0] += timedelta(minutes=5)
    client2 = FakeClient(handlers())
    report2 = await make_sync(client2, now).refresh_recent(days=3)
    assert "summary" in report2.skipped and "sleep" in report2.skipped  # 10 минут и retry_after
    assert "garmin_get_daily_summaries" not in [c[0] for c in client2.calls]

    client3 = FakeClient(handlers())
    report3 = await make_sync(client3, now).refresh_recent(days=3, force=True)
    assert "summary" in report3.updated
    assert "sleep" in report3.skipped  # retry_after уважаем даже при force


@pytest.mark.db
async def test_missing_does_not_erase_value(clean_db):
    from app.storage.models import MetricSample

    now = [datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)]
    await make_sync(FakeClient(handlers()), now).refresh_recent(days=3)
    h = handlers()
    hrv = load("hrv.json")
    hrv["hrvSummaries"][0]["lastNightAvg"] = None
    h["garmin_get_hrv_history"] = lambda a: ok(hrv)
    now[0] += timedelta(minutes=20)
    await make_sync(FakeClient(h), now).refresh_recent(days=3)
    rec = [r for r in await rows(MetricSample) if r.metric == "hrv_last_night" and r.metric_date == date(2026, 12, 20)]
    assert rec[0].value == 45 and rec[0].completeness == "complete"


@pytest.mark.db
async def test_reauth_stops_sync(clean_db):
    from app.garmin.oauth import GarminReauthRequired

    h = handlers()
    h["garmin_get_daily_summaries"] = lambda a: GarminReauthRequired("invalid_grant")
    now = [datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)]
    report = await make_sync(FakeClient(h), now).refresh_recent(days=3)
    assert report.errors == {"auth": "invalid_grant"}


def test_notice_type_is_shared():
    assert Notice("a", "h", "t").action_required is False


@pytest.mark.db
async def test_first_refresh_loads_history(clean_db):
    now = [datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)]
    client = FakeClient(handlers())
    await make_sync(client, now).refresh_recent(days=3)
    starts = {a.get("startDate") for _, a in client.calls if a.get("startDate")}
    assert str(TODAY - timedelta(days=27)) in starts

    now[0] += timedelta(hours=2)
    client2 = FakeClient(handlers())
    await make_sync(client2, now).refresh_recent(days=3)
    starts2 = {a.get("startDate") for _, a in client2.calls if a.get("startDate")}
    assert str(TODAY - timedelta(days=27)) not in starts2
