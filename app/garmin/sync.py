"""Чтение данных Garmin через Geekist в PostgreSQL. Только чтение: запись в Garmin — в write.py.

Инструменты выбираются по фактическому list_tools: имя по префиксу и ключевому слову, аргументы —
по входной схеме (диапазон дат, одна дата, число дней, пагинация). Каждая категория живёт
отдельно: ошибка одной не ломает другие, отметки — в garmin_sync.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.garmin.client import GarminCallError, Notice, ToolInfo, ToolResult
from app.garmin.normalize import ActivityRecord, MetricRecord, normalize_activities, normalize_daily
from app.garmin.oauth import GarminAuthError, GarminReauthRequired

log = logging.getLogger(__name__)

MIN_INTERVAL = timedelta(minutes=10)
LATEST_ACTIVITIES = 20
RANGE_CHUNK_DAYS = 14
PAGE_SIZE = 50
MAX_PAGES = 20

START_KEYS = ("startDate", "start_date", "fromDate", "from_date", "dateFrom", "date_from", "from", "since", "start", "begin")
END_KEYS = ("endDate", "end_date", "toDate", "to_date", "dateTo", "date_to", "to", "until", "end")
DATE_KEYS = ("date", "calendarDate", "calendar_date", "day")
DAYS_KEYS = ("days", "numDays", "num_days", "lookbackDays", "lookback_days")
LIMIT_KEYS = ("limit", "pageSize", "page_size", "maxResults", "max_results", "count")
OFFSET_KEYS = ("start", "offset", "skip")
CURSOR_KEYS = ("cursor", "pageToken", "page_token", "nextCursor", "next_cursor")
PAGE_KEYS = ("page", "pageNumber", "page_number")
METRICS_KEYS = ("metrics", "metricTypes", "metric_types", "types")
DEFAULT_METRICS = ["sleep", "hrv", "body_battery", "stress", "steps", "resting_heart_rate"]

HISTORY_WORDS: dict[str, tuple[str, ...]] = {
    "sleep": ("sleep",),
    "hrv": ("hrv",),
    "body_battery": ("body_battery", "bodybattery"),
    "stress": ("stress",),
    "steps": ("steps", "step"),
}
SUMMARY_TOOL = "garmin_get_daily_summaries"
ACTIVITIES_TOOL = "garmin_list_activities"
CATEGORIES = ("summary", *HISTORY_WORDS, "activities")


@dataclass
class SyncReport:
    updated: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    notices: list[Notice] = field(default_factory=list)
    privacy_notice: str | None = None
    skipped: list[str] = field(default_factory=list)
    notices_unavailable: bool = False


# --- Выбор инструментов и аргументов ------------------------------------------------------


def _props(tool: ToolInfo) -> dict[str, dict[str, Any]]:
    props = (tool.input_schema or {}).get("properties") or {}
    return {k: (v if isinstance(v, dict) else {}) for k, v in props.items()}


def _types(spec: dict[str, Any]) -> set[str]:
    t = spec.get("type")
    if isinstance(t, str):
        return {t}
    if isinstance(t, list):
        return set(t)
    return set()


def _is_num(spec: dict[str, Any]) -> bool:
    return bool(_types(spec) & {"integer", "number"})


def _is_str(spec: dict[str, Any]) -> bool:
    t = _types(spec)
    return not t or "string" in t


def _key(props: dict[str, dict[str, Any]], names: tuple[str, ...], pred: Callable[[dict[str, Any]], bool]) -> str | None:
    for n in names:
        if n in props and pred(props[n]):
            return n
    return None


def _fmt_date(d: date, spec: dict[str, Any]) -> str:
    return f"{d.isoformat()}T00:00:00Z" if spec.get("format") == "date-time" else d.isoformat()


def _fill_metrics(props: dict[str, dict[str, Any]], args: dict[str, Any]) -> None:
    key = _key(props, METRICS_KEYS, lambda s: "array" in _types(s) or not _types(s))
    if key is None:
        return
    items = props[key].get("items") or {}
    enum = items.get("enum") if isinstance(items, dict) else None
    args[key] = list(enum) if enum else list(DEFAULT_METRICS)


def build_range_calls(tool: ToolInfo, start: date, end: date) -> list[dict[str, Any]] | None:
    """Аргументы вызовов, покрывающих [start, end]; None — схему заполнить не можем."""
    props = _props(tool)
    required = set((tool.input_schema or {}).get("required") or [])
    calls: list[dict[str, Any]] = []
    s_key = _key(props, START_KEYS, _is_str)
    e_key = _key(props, END_KEYS, _is_str)
    d_key = _key(props, DATE_KEYS, _is_str)
    n_key = _key(props, DAYS_KEYS, _is_num)
    if s_key and e_key:
        cur = start
        while cur <= end:
            chunk_end = min(end, cur + timedelta(days=RANGE_CHUNK_DAYS - 1))
            calls.append({s_key: _fmt_date(cur, props[s_key]), e_key: _fmt_date(chunk_end, props[e_key])})
            cur = chunk_end + timedelta(days=1)
    elif d_key:
        cur = start
        while cur <= end:
            calls.append({d_key: _fmt_date(cur, props[d_key])})
            cur += timedelta(days=1)
    elif n_key:
        calls.append({n_key: (end - start).days + 1})
    else:
        calls.append({})
    for args in calls:
        _fill_metrics(props, args)
    missing = required - set(calls[0])
    if missing:
        return None
    return calls


def find_history_tool(tools: list[ToolInfo], category: str) -> ToolInfo | None:
    words = HISTORY_WORDS[category]
    cands = [
        t
        for t in tools
        if t.name.startswith("garmin_get_")
        and any(w in t.name for w in words)
        and "summar" not in t.name
        and "daily_health" not in t.name
        and not (category == "steps" and "stress" in t.name)
    ]
    if not cands:
        return None
    for marker in ("history", "range", "trend", "series"):
        for t in cands:
            if marker in t.name:
                return t
    return min(cands, key=lambda t: len(t.name))


def find_category_tool(tools: list[ToolInfo], category: str) -> ToolInfo | None:
    by_name = {t.name: t for t in tools}
    if category == "summary":
        if SUMMARY_TOOL in by_name:
            return by_name[SUMMARY_TOOL]
        return next((t for t in tools if t.name.startswith("garmin_get_") and "daily_summar" in t.name), None)
    if category == "activities":
        return by_name.get(ACTIVITIES_TOOL)
    return find_history_tool(tools, category)


def _next_cursor(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    for src in (payload, payload.get("pagination"), payload.get("page"), payload.get("meta")):
        if isinstance(src, dict):
            for k in ("nextCursor", "next_cursor", "cursor", "nextPageToken", "next_page_token"):
                v = src.get(k)
                if isinstance(v, str) and v:
                    return v
    return None


def _has_more(payload: Any) -> bool | None:
    if not isinstance(payload, dict):
        return None
    for src in (payload, payload.get("pagination"), payload.get("page")):
        if isinstance(src, dict):
            for k in ("hasMore", "has_more", "more"):
                if isinstance(src.get(k), bool):
                    return src[k]
    return None


# --- Синхронизация -----------------------------------------------------------------------

ClientFactory = Callable[[], AbstractAsyncContextManager[Any]]
SessionFactory = Callable[[], AbstractAsyncContextManager[Any]]


class _RateLimited(Exception):
    def __init__(self, retry_after: float):
        self.retry_after = retry_after


class _CategoryError(Exception):
    pass


BACKFILL_DAYS = 28


class GarminSync:
    def __init__(
        self,
        client_factory: ClientFactory,
        session_factory: SessionFactory,
        today_fn: Callable[[], date],
        now_fn: Callable[[], datetime] | None = None,
    ):
        self.client_factory = client_factory
        self.session_factory = session_factory
        self.today_fn = today_fn
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    async def refresh_recent(self, days: int = 3, *, force: bool = False) -> SyncReport:
        """Обновить последние дни. При первом подключении (данных Garmin в базе нет) —
        сразу загрузить историю за BACKFILL_DAYS, чтобы сравнения и недельный разбор работали."""
        today = self.today_fn()
        if not await self._has_data():
            log.info("garmin: данных ещё нет — загружаю историю за %d дней", BACKFILL_DAYS)
            return await self._run(today - timedelta(days=BACKFILL_DAYS - 1), today, force=True)
        return await self._run(today - timedelta(days=days - 1), today, force=force)

    async def _has_data(self) -> bool:
        from sqlalchemy import select

        from app.storage.models import GarminActivity, MetricSample

        async with self.session_factory() as s:
            m = (await s.execute(select(MetricSample.id).where(MetricSample.source == "garmin").limit(1))).first()
            if m is not None:
                return True
            return (await s.execute(select(GarminActivity.garmin_id).limit(1))).first() is not None

    async def backfill(self, days: int = 28, *, force: bool = True) -> SyncReport:
        today = self.today_fn()
        return await self._run(today - timedelta(days=days - 1), today, force=force)

    async def _due(self, now: datetime, force: bool) -> tuple[list[str], list[str]]:
        from sqlalchemy import select

        from app.storage.models import GarminSync as SyncRow

        async with self.session_factory() as s:
            rows = {r.category: r for r in (await s.execute(select(SyncRow))).scalars()}
        due, skipped = [], []
        for cat in CATEGORIES:
            row = rows.get(cat)
            if row is not None and row.retry_after is not None and row.retry_after > now:
                skipped.append(cat)
            elif not force and row is not None and row.last_attempt_at and now - row.last_attempt_at < MIN_INTERVAL:
                skipped.append(cat)
            else:
                due.append(cat)
        return due, skipped

    async def _run(self, start: date, end: date, *, force: bool) -> SyncReport:
        report = SyncReport()
        now = self.now_fn()
        due, report.skipped = await self._due(now, force)
        if not due:
            return report
        today = self.today_fn()
        try:
            async with self.client_factory() as client:
                tools = await client.list_tools()
                for i, cat in enumerate(due):
                    tool = find_category_tool(tools, cat)
                    if tool is None:
                        report.skipped.append(cat)
                        continue
                    try:
                        await self._category(client, cat, tool, start, end, today, report)
                    except _RateLimited as e:
                        until = self.now_fn() + timedelta(seconds=max(1.0, e.retry_after))
                        report.errors[cat] = "rate_limited"
                        await self._mark(cat, error="rate_limited", retry_after=until)
                        report.skipped.extend(due[i + 1 :])  # лимит общий — остальное позже
                        break
                    except GarminReauthRequired:
                        raise
                    except (_CategoryError, GarminCallError, GarminAuthError) as e:
                        msg = str(e)[:300] or type(e).__name__
                        report.errors[cat] = msg
                        await self._mark(cat, error=msg)
                    except Exception as e:  # noqa: BLE001 - одна категория не должна ронять остальные
                        log.exception("garmin sync %s failed", cat)
                        report.errors[cat] = type(e).__name__
                        await self._mark(cat, error=type(e).__name__)
        except GarminReauthRequired as e:
            report.errors["auth"] = e.code
        except (GarminCallError, GarminAuthError) as e:
            report.errors["connect"] = str(e)[:300]
        await self._save_notices(report.notices)
        return report

    def _absorb(self, res: ToolResult, report: SyncReport) -> None:
        known = {n.id for n in report.notices}
        report.notices.extend(n for n in res.notices if n.id not in known)
        if res.privacy_notice and not report.privacy_notice:
            report.privacy_notice = res.privacy_notice
        report.notices_unavailable = report.notices_unavailable or res.notices_unavailable

    async def _call(self, client: Any, tool: ToolInfo, args: dict[str, Any], report: SyncReport) -> ToolResult:
        res = await client.call(tool.name, args)
        self._absorb(res, report)
        if res.is_error:
            if res.retry_after is not None:
                raise _RateLimited(res.retry_after)
            raise _CategoryError(f"{tool.name}: {res.text[:200] or 'error'}")
        return res

    async def _category(
        self, client: Any, cat: str, tool: ToolInfo, start: date, end: date, today: date, report: SyncReport
    ) -> None:
        if cat == "activities":
            acts = await self._activities(client, tool, start, end, report)
            n = await self._store_activities(acts)
            await self._mark(cat, success=True, complete_date=min(end, today - timedelta(days=1)))
            report.updated[cat] = n
            return
        calls = build_range_calls(tool, start, end)
        if calls is None:
            raise _CategoryError(f"{tool.name}: unsupported input schema")
        merged: dict[tuple[str, date], MetricRecord] = {}
        for args in calls:
            res = await self._call(client, tool, args, report)
            for rec in normalize_daily(res.payload(), today=today):
                if not (start <= rec.metric_date <= end):
                    continue
                cur = merged.get((rec.metric, rec.metric_date))
                if cur is None or (cur.value is None and not cur.extra):
                    merged[(rec.metric, rec.metric_date)] = rec
        records = list(merged.values())
        n = await self._store_metrics(records)
        complete = [r.metric_date for r in records if r.completeness == "complete"]
        await self._mark(cat, success=True, complete_date=max(complete) if complete else None)
        report.updated[cat] = n

    async def _activities(
        self, client: Any, tool: ToolInfo, start: date, end: date, report: SyncReport
    ) -> list[ActivityRecord]:
        props = _props(tool)
        base: dict[str, Any] = {}
        s_key = _key(props, START_KEYS, _is_str)
        e_key = _key(props, END_KEYS, _is_str)
        if s_key:
            base[s_key] = _fmt_date(start, props[s_key])
        if e_key:
            base[e_key] = _fmt_date(end, props[e_key])
        limit_key = _key(props, LIMIT_KEYS, _is_num)
        page_size = PAGE_SIZE
        if limit_key:
            maximum = props[limit_key].get("maximum")
            if isinstance(maximum, int) and maximum > 0:
                page_size = min(page_size, maximum)
            base[limit_key] = page_size
        offset_key = _key(props, OFFSET_KEYS, _is_num)
        cursor_key = _key(props, CURSOR_KEYS, _is_str)
        page_key = _key(props, PAGE_KEYS, _is_num)
        required = set((tool.input_schema or {}).get("required") or [])
        if required - set(base) - {offset_key, cursor_key, page_key}:
            raise _CategoryError(f"{tool.name}: unsupported input schema")

        out: dict[str, ActivityRecord] = {}
        offset, page, cursor = 0, int(props.get(page_key, {}).get("minimum", 1)) if page_key else 1, None
        for _ in range(MAX_PAGES):
            args = dict(base)
            if cursor and cursor_key:
                args[cursor_key] = cursor
            elif offset_key:
                args[offset_key] = offset
            elif page_key:
                args[page_key] = page
            res = await self._call(client, tool, args, report)
            payload = res.payload()
            batch = normalize_activities(payload)
            new = 0
            for a in batch:
                if a.garmin_id not in out:
                    out[a.garmin_id] = a
                    new += 1
            more = _has_more(payload)
            cursor = _next_cursor(payload)
            if new == 0 or more is False:
                break
            if cursor and cursor_key:
                continue
            if more is None and len(batch) < page_size:
                break
            if offset_key:
                offset += len(batch)
            elif page_key:
                page += 1
            else:
                break
            # границы по датам: если страница целиком старше начала — дальше не листаем
            if all(a.local_date is not None and a.local_date < start for a in batch):
                break
        found = [a for a in out.values() if a.local_date is None or start <= a.local_date <= end]
        if found or required:
            return found
        # Давно не тренировался: в окне пусто, но последние тренировки тренеру всё равно нужны
        res = await self._call(client, tool, {limit_key: min(LATEST_ACTIVITIES, page_size)} if limit_key else {}, report)
        return [a for a in normalize_activities(res.payload()) if a.local_date is not None and a.local_date <= end]

    # --- запись в БД ---------------------------------------------------------------------

    async def _store_metrics(self, records: list[MetricRecord]) -> int:
        if not records:
            return 0
        from sqlalchemy import or_
        from sqlalchemy.dialects.postgresql import insert

        from app.storage.models import MetricSample

        now = self.now_fn()
        rows = [
            {
                "source": "garmin",
                "metric": r.metric,
                "metric_date": r.metric_date,
                "value": r.value,
                "unit": r.unit,
                "observed_at": r.observed_at,
                "received_at": now,
                "completeness": r.completeness,
                "extra": r.extra,
            }
            for r in records
        ]
        stmt = insert(MetricSample).values(rows)
        stmt = stmt.on_conflict_do_update(
            constraint="uq_metric_day",
            set_={
                "value": stmt.excluded.value,
                "unit": stmt.excluded.unit,
                "observed_at": stmt.excluded.observed_at,
                "received_at": stmt.excluded.received_at,
                "completeness": stmt.excluded.completeness,
                "extra": stmt.excluded.extra,
            },
            # явный пропуск не затирает уже полученное значение
            where=or_(stmt.excluded.completeness != "missing", MetricSample.value.is_(None)),
        )
        async with self.session_factory() as s:
            await s.execute(stmt)
        return len(rows)

    async def _store_activities(self, acts: list[ActivityRecord]) -> int:
        if not acts:
            return 0
        from sqlalchemy.dialects.postgresql import insert

        from app.storage.models import GarminActivity

        now = self.now_fn()
        rows = [
            {
                "garmin_id": a.garmin_id,
                "activity_type": a.activity_type,
                "name": a.name,
                "start_at": a.start_at,
                "local_date": a.local_date,
                "duration_s": a.duration_s,
                "calories": a.calories,
                "steps": a.steps,
                "details": a.details,
                "received_at": now,
            }
            for a in acts
        ]
        stmt = insert(GarminActivity).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=[GarminActivity.garmin_id],
            set_={k: stmt.excluded[k] for k in rows[0] if k != "garmin_id"},  # linked не трогаем
        )
        async with self.session_factory() as s:
            await s.execute(stmt)
        return len(rows)

    async def _mark(
        self,
        cat: str,
        *,
        success: bool = False,
        error: str = "",
        complete_date: date | None = None,
        retry_after: datetime | None = None,
    ) -> None:
        from sqlalchemy import func
        from sqlalchemy.dialects.postgresql import insert

        from app.storage.models import GarminSync as SyncRow

        now = self.now_fn()
        values: dict[str, Any] = {
            "category": cat,
            "last_attempt_at": now,
            "last_error": error,
            "retry_after": retry_after,
        }
        if success:
            values["last_success_at"] = now
        if complete_date is not None:
            values["last_complete_date"] = complete_date
        stmt = insert(SyncRow).values(**values)
        update: dict[str, Any] = {
            "last_attempt_at": stmt.excluded.last_attempt_at,
            "last_error": stmt.excluded.last_error,
            "retry_after": stmt.excluded.retry_after,
        }
        if success:
            update["last_success_at"] = stmt.excluded.last_success_at
        if complete_date is not None:
            update["last_complete_date"] = func.greatest(SyncRow.last_complete_date, stmt.excluded.last_complete_date)
        stmt = stmt.on_conflict_do_update(index_elements=[SyncRow.category], set_=update)
        async with self.session_factory() as s:
            await s.execute(stmt)

    async def _save_notices(self, notices: list[Notice]) -> None:
        if not notices:
            return
        from sqlalchemy.dialects.postgresql import insert

        from app.storage.models import ServiceNotice

        rows = [
            {"notice_id": n.id, "heading": n.heading[:80], "text": n.text, "action_required": n.action_required}
            for n in notices
        ]
        stmt = insert(ServiceNotice).values(rows).on_conflict_do_nothing(index_elements=[ServiceNotice.notice_id])
        async with self.session_factory() as s:
            await s.execute(stmt)
