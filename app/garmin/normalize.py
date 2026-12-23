"""Разбор ответов инструментов Geekist в записи метрик и активностей.

Точная форма ответов заранее неизвестна, поэтому разбор терпимый: обходим JSON рекурсивно,
дату узла берём из `calendarDate`/`date` (или наследуем от родителя) и ищем значения по
нескольким вероятным путям в стиле Garmin Connect, а также по плоским snake_case-ключам.

Правила полноты:
- ноль — это значение (complete с 0), отсутствие ключа — записи нет, явный null — missing;
- дневные метрики (шаги, стресс, пульс покоя, максимум Body Battery) за сегодня и будущие даты —
  partial: день не закончился. Ночные метрики (сон, HRV, Body Battery при пробуждении) с сегодняшней
  датой относятся к прошедшей ночи и считаются complete;
- явный признак неполноты в узле или выше (`isPartial`, `status: partial`, `incomplete` ...) — partial.

`stress_avg` — индекс стресса Garmin 0–100, это не рабочий стресс 0–10 из самооценки.
GPS, треки и идентификаторы устройств в записи не попадают.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterator

from app.domain import clock

DATE_KEYS = ("calendarDate", "calendar_date", "date", "metric_date", "summaryDate", "day")
OBSERVED_KEYS = (
    "lastSyncTimestampGMT",
    "observedAt",
    "observed_at",
    "updatedAt",
    "updated_at",
    "lastUpdated",
    "wellnessEndTimeGmt",
)
PARTIAL_FLAGS_TRUE = ("isPartial", "is_partial", "partial", "incomplete", "isIncomplete")
PARTIAL_FLAGS_FALSE = ("complete", "isComplete", "is_complete")
PARTIAL_STATUS_KEYS = ("status", "state", "dataStatus", "data_status", "completeness")
PARTIAL_STATUS_VALUES = frozenset({"partial", "incomplete", "in_progress", "inprogress", "pending"})

# metric -> (unit, пути). Путь — ключи через точку относительно узла.
NUMERIC_METRICS: dict[str, tuple[str, tuple[str, ...]]] = {
    "sleep_seconds": (
        "s",
        (
            "dailySleepDTO.sleepTimeSeconds",
            "sleepTimeSeconds",
            "sleep_seconds",
            "sleepSeconds",
            "sleep_time_seconds",
            "totalSleepSeconds",
        ),
    ),
    "sleep_score": (
        "",
        (
            "dailySleepDTO.sleepScores.overall.value",
            "sleepScores.overall.value",
            "sleep_score",
            "sleepScore",
            "overallSleepScore",
        ),
    ),
    "hrv_last_night": (
        "ms",
        ("hrvSummary.lastNightAvg", "lastNightAvg", "hrv_last_night", "avgOvernightHrv", "hrvLastNightAvg"),
    ),
    "resting_hr": ("bpm", ("heartRate.restingValue", "restingHeartRate", "resting_hr", "restingHr", "resting_heart_rate")),
    "body_battery_morning": ("", ("bodyBatteryAtWakeTime", "body_battery_morning", "bodyBatteryWake")),
    "body_battery_max": ("", ("bodyBattery.maxValue", "bodyBatteryHighestValue", "body_battery_max", "bodyBatteryHighest")),
    "stress_avg": ("", ("stress.avgLevel", "values.overallStressLevel", "overallStressLevel", "averageStressLevel", "stress_avg", "avgStressLevel", "averageStress")),
    "steps": ("steps", ("movement.steps.value", "totalSteps", "steps", "stepCount", "total_steps", "step_count")),
}
SLEEP_START_GMT = ("dailySleepDTO.sleepStartTimestampGMT", "sleepStartTimestampGMT", "sleep_start_gmt", "sleep_start")
SLEEP_START_LOCAL = ("dailySleepDTO.sleepStartTimestampLocal", "sleepStartTimestampLocal", "sleep_start_local")
HRV_STATUS = ("hrvSummary.status", "hrv_status", "hrvStatus")
BB_MOST_RECENT = ("bodyBattery.latestValue", "bodyBatteryMostRecentValue", "body_battery_most_recent")

# Ночные метрики: дата Garmin — день пробуждения, ночь к моменту синхронизации завершена.
NIGHT_METRICS = frozenset({"sleep_seconds", "sleep_score", "sleep_start", "hrv_last_night", "hrv_status", "body_battery_morning"})

# Для формы {"metric": "...", "value": ...}
METRIC_ALIASES = {
    "sleep_seconds": "sleep_seconds",
    "sleeptimeseconds": "sleep_seconds",
    "sleep_duration": "sleep_seconds",
    "sleep_score": "sleep_score",
    "sleepscore": "sleep_score",
    "hrv": "hrv_last_night",
    "hrv_last_night": "hrv_last_night",
    "lastnightavg": "hrv_last_night",
    "resting_hr": "resting_hr",
    "restingheartrate": "resting_hr",
    "rhr": "resting_hr",
    "stress": "stress_avg",
    "stress_avg": "stress_avg",
    "averagestresslevel": "stress_avg",
    "steps": "steps",
    "totalsteps": "steps",
    "body_battery_max": "body_battery_max",
    "bodybatteryhighestvalue": "body_battery_max",
    "body_battery_morning": "body_battery_morning",
    "bodybatteryatwaketime": "body_battery_morning",
}
METRIC_HINT_KEYS = ("metric", "metricName", "metric_name")
SERIES_KEYS = frozenset({"values", "data", "series", "items", "days", "points", "results", "entries"})
ACTIVITY_ID_KEYS = ("activityId", "activity_id")
DATE_CHILDREN = ("dailySleepDTO", "hrvSummary", "summaryDTO")
INTERVAL_KEYS = ("startGMT", "endGMT")

_MISSING = object()


@dataclass
class MetricRecord:
    metric: str
    value: Decimal | None
    unit: str
    metric_date: date
    observed_at: datetime | None = None
    completeness: str = "complete"  # complete | partial | missing
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class ActivityRecord:
    garmin_id: str
    activity_type: str
    name: str
    start_at: datetime | None
    local_date: date | None
    duration_s: int | None
    calories: int | None
    steps: int | None
    details: dict[str, Any] = field(default_factory=dict)  # дистанция, пульс, подходы; без места и устройства


# --- Примитивы ---------------------------------------------------------------------------


def _get_path(node: dict[str, Any], path: str) -> Any:
    cur: Any = node
    for key in path.split("."):
        if not isinstance(cur, dict) or key not in cur:
            return _MISSING
        cur = cur[key]
    return cur


def _first(node: dict[str, Any], paths: tuple[str, ...]) -> Any:
    """Первое найденное значение; null запоминаем, но ищем дальше непустое."""
    found: Any = _MISSING
    for p in paths:
        v = _get_path(node, p)
        if v is _MISSING:
            continue
        if v is not None:
            return v
        found = None
    return found


def to_decimal(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        return v
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, str):
        try:
            return Decimal(v.strip().replace(",", "."))
        except InvalidOperation:
            return None
    if isinstance(v, dict):
        for k in ("value", "avg", "average"):
            if k in v:
                return to_decimal(v[k])
    return None


def parse_date(v: Any) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, str) and len(v) >= 10:
        try:
            return date.fromisoformat(v[:10])
        except ValueError:
            return None
    return None


def parse_ts(v: Any, *, naive_is_utc: bool = True) -> datetime | None:
    """Метка времени Garmin: миллисекунды эпохи, секунды или ISO/'YYYY-MM-DD HH:MM:SS'."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        secs = float(v) / 1000 if float(v) > 1e11 else float(v)
        return datetime.fromtimestamp(secs, tz=timezone.utc)
    if isinstance(v, str):
        s = v.strip().replace("Z", "+00:00")
        if s.isdigit():
            return parse_ts(int(s))
        try:
            dt = datetime.fromisoformat(s.replace(" ", "T", 1) if "T" not in s else s)
        except ValueError:
            return None
        if dt.tzinfo is None and naive_is_utc:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    return None


def _local_wall_clock(v: Any) -> str | None:
    """Garmin пишет «локальные» метки как будто UTC — возвращаем время без пояса."""
    dt = parse_ts(v)
    if dt is None:
        return None
    return dt.replace(tzinfo=None).isoformat()


def _own_date(node: dict[str, Any], *, look_inside: bool = True) -> date | None:
    for k in DATE_KEYS:
        if k in node:
            d = parse_date(node[k])
            if d is not None:
                return d
    if look_inside:
        # ответ сна Garmin: дата внутри dailySleepDTO, а пульс покоя и HRV — уровнем выше
        for k in DATE_CHILDREN:
            child = node.get(k)
            if isinstance(child, dict):
                d = _own_date(child, look_inside=False)
                if d is not None:
                    return d
    return None


def _own_partial(node: dict[str, Any]) -> bool:
    for k in PARTIAL_FLAGS_TRUE:
        if node.get(k) is True:
            return True
    for k in PARTIAL_FLAGS_FALSE:
        if node.get(k) is False:
            return True
    for k in PARTIAL_STATUS_KEYS:
        v = node.get(k)
        if isinstance(v, str) and v.strip().lower() in PARTIAL_STATUS_VALUES:
            return True
    return False


def _own_observed(node: dict[str, Any]) -> datetime | None:
    for k in OBSERVED_KEYS:
        if k in node:
            dt = parse_ts(node[k])
            if dt is not None:
                return dt
    return None


def _is_activity(node: dict[str, Any]) -> bool:
    return any(k in node for k in ACTIVITY_ID_KEYS)


def _is_interval(node: dict[str, Any]) -> bool:
    return all(k in node for k in INTERVAL_KEYS) and _own_date(node) is None


# --- Обход -------------------------------------------------------------------------------


@dataclass
class _Ctx:
    day: date | None = None
    partial: bool = False
    observed: datetime | None = None
    metric_hint: str | None = None


def _walk(obj: Any, ctx: _Ctx, depth: int = 0) -> Iterator[tuple[dict[str, Any], _Ctx]]:
    if depth > 12:
        return
    if isinstance(obj, list):
        for item in obj:
            yield from _walk(item, ctx, depth + 1)
        return
    if not isinstance(obj, dict):
        return
    if _is_activity(obj) or _is_interval(obj):
        return
    hint = ctx.metric_hint
    for k in METRIC_HINT_KEYS:
        v = obj.get(k)
        if isinstance(v, str):
            hint = METRIC_ALIASES.get(v.strip().lower().replace("-", "_"), hint)
    here = _Ctx(
        day=_own_date(obj) or ctx.day,
        partial=ctx.partial or _own_partial(obj),
        observed=_own_observed(obj) or ctx.observed,
        metric_hint=hint,
    )
    yield obj, here
    for k, v in obj.items():
        if isinstance(v, (dict, list)):
            # подсказка «metric» действует на элементы ряда, а не на любые вложенные объекты
            child = here if k in SERIES_KEYS else _Ctx(here.day, here.partial, here.observed, None)
            yield from _walk(v, child, depth + 1)


def _completeness(metric: str, d: date, ctx: _Ctx, today: date, has_value: bool) -> str:
    if not has_value:
        return "missing"
    if ctx.partial:
        return "partial"
    if d >= today and metric not in NIGHT_METRICS:
        return "partial"
    if d > today:
        return "partial"
    return "complete"


def _records_from_node(node: dict[str, Any], ctx: _Ctx, today: date) -> Iterator[MetricRecord]:
    d = ctx.day
    if d is None:
        return
    for metric, (unit, paths) in NUMERIC_METRICS.items():
        raw = _first(node, paths)
        if raw is _MISSING:
            continue
        if isinstance(raw, (dict, list)) and to_decimal(raw) is None:
            continue  # например, список интервалов «steps» — это не дневное значение
        value = to_decimal(raw)
        if raw is not None and value is None:
            continue
        extra: dict[str, Any] = {}
        if metric == "body_battery_max":
            recent = to_decimal(_first(node, BB_MOST_RECENT))
            if recent is not None:
                extra["most_recent"] = str(recent)
        yield MetricRecord(
            metric, value, unit, d, ctx.observed, _completeness(metric, d, ctx, today, value is not None), extra
        )

    # Форма {"metric": "steps", "value": 1234}
    if ctx.metric_hint and "value" in node:
        raw = node["value"]
        value = to_decimal(raw)
        if raw is None or value is not None:
            unit = NUMERIC_METRICS[ctx.metric_hint][0]
            yield MetricRecord(
                ctx.metric_hint,
                value,
                unit,
                d,
                ctx.observed,
                _completeness(ctx.metric_hint, d, ctx, today, value is not None),
            )

    gmt = _first(node, SLEEP_START_GMT)
    local = _first(node, SLEEP_START_LOCAL)
    if (gmt is not _MISSING and gmt is not None) or (local is not _MISSING and local is not None):
        extra = {}
        start = parse_ts(gmt) if gmt not in (_MISSING, None) else None
        if start is not None:
            extra["start_gmt"] = start.isoformat()
        wall = _local_wall_clock(local) if local not in (_MISSING, None) else None
        if wall is not None:
            extra["start_local"] = wall
        if extra:
            yield MetricRecord("sleep_start", None, "", d, ctx.observed, "partial" if ctx.partial else "complete", extra)

    status = _first(node, HRV_STATUS)
    if status is _MISSING and "lastNightAvg" in node:
        status = node.get("status")  # сам узел hrvSummary
    if isinstance(status, dict):
        status = status.get("status")
    if isinstance(status, str) and status.strip():
        yield MetricRecord(
            "hrv_status", None, "", d, ctx.observed, "partial" if ctx.partial else "complete", {"status": status.strip()}
        )


_RANK = {"complete": 3, "partial": 2, "missing": 1}


def normalize_daily(payload: Any, *, today: date | None = None) -> list[MetricRecord]:
    """Все метрики из ответа инструмента; одна запись на (metric, date).

    Если одно значение встретилось несколько раз, побеждает запись со значением; при равенстве
    признак partial сохраняется (лучше недооценить полноту, чем выдать неполный день за полный).
    """
    today = today or clock.local_date()
    best: dict[tuple[str, date], MetricRecord] = {}
    for node, ctx in _walk(payload, _Ctx()):
        for rec in _records_from_node(node, ctx, today):
            key = (rec.metric, rec.metric_date)
            cur = best.get(key)
            if cur is None:
                best[key] = rec
                continue
            cur_has = cur.value is not None or bool(cur.extra)
            new_has = rec.value is not None or bool(rec.extra)
            if new_has and not cur_has:
                best[key] = rec
            elif new_has and cur_has and rec.completeness == "partial" and cur.completeness == "complete":
                cur.completeness = "partial"
            elif new_has and cur_has:
                for k, v in rec.extra.items():
                    cur.extra.setdefault(k, v)
    return sorted(best.values(), key=lambda r: (r.metric_date, r.metric))


# --- Активности --------------------------------------------------------------------------


def _int(v: Any) -> int | None:
    d = to_decimal(v)
    if d is None:
        return None
    try:
        return int(d)
    except (ValueError, OverflowError):
        return None


def _pick(sources: list[dict[str, Any]], *keys: str) -> Any:
    for src in sources:
        for k in keys:
            if k in src and src[k] not in (None, ""):
                return src[k]
    return None


def _activity_details(node: dict[str, Any], sources: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "distance_m": _int(_pick(sources, "distance", "distanceMeters")),
        "avg_hr": _int(_pick(sources, "averageHR", "average_hr")),
        "max_hr": _int(_pick(sources, "maxHR", "max_hr")),
    }
    sets = node.get("summarizedExerciseSets")
    if isinstance(sets, list):
        out["exercises"] = [
            {
                "category": str(x.get("category") or "UNKNOWN")[:40],
                "sets": _int(x.get("sets")) or 0,
                "reps": _int(x.get("reps")) or 0,
                # Garmin отдаёт вес в граммах; 0 значит «не записан»
                "max_kg": round(g / 1000, 1) if (g := _int(x.get("maxWeight"))) and g > 0 else None,
            }
            for x in sets[:30] if isinstance(x, dict)
        ]
    return {k: v for k, v in out.items() if v}


def _activity_from(node: dict[str, Any]) -> ActivityRecord | None:
    gid = _pick([node], *ACTIVITY_ID_KEYS)
    if gid in (None, ""):
        return None
    sources = [node] + [node[k] for k in ("summaryDTO", "summary") if isinstance(node.get(k), dict)]
    atype = _pick([node], "activityType", "activityTypeDTO", "activity_type", "type", "sportType")
    if isinstance(atype, dict):
        atype = atype.get("typeKey") or atype.get("key") or atype.get("name") or ""
    name = _pick(sources, "activityName", "name", "activity_name") or ""

    start_at = parse_ts(_pick(sources, "startTimeGMT", "start_time_gmt", "startTimeUtc", "beginTimestamp", "start_at"))
    local_raw = _pick(sources, "startTimeLocal", "start_time_local", "startLocal")
    local_d = parse_date(local_raw) if isinstance(local_raw, str) else None
    if local_d is None:
        local_d = parse_date(_pick(sources, "local_date", "calendarDate", "date"))
    if local_d is None and start_at is not None:
        local_d = clock.to_local(start_at).date()

    duration = _pick(sources, "duration", "duration_s", "elapsedDuration", "movingDuration", "durationSeconds")
    return ActivityRecord(
        garmin_id=str(gid)[:32],
        activity_type=str(atype or "")[:48],
        name=str(name)[:200],
        start_at=start_at,
        local_date=local_d,
        duration_s=_int(duration),
        calories=_int(_pick(sources, "calories", "activeKilocalories", "kcal")),
        steps=_int(_pick(sources, "steps", "totalSteps")),
        details=_activity_details(node, sources),
    )


def normalize_activities(payload: Any) -> list[ActivityRecord]:
    """Сводки активностей без GPS и устройств; дубли по garmin_id схлопываются."""
    out: dict[str, ActivityRecord] = {}

    def walk(obj: Any, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(obj, list):
            for item in obj:
                walk(item, depth + 1)
            return
        if not isinstance(obj, dict):
            return
        if _is_activity(obj):
            rec = _activity_from(obj)
            if rec is not None and rec.garmin_id not in out:
                out[rec.garmin_id] = rec
            return
        for v in obj.values():
            if isinstance(v, (dict, list)):
                walk(v, depth + 1)

    walk(payload)
    return list(out.values())
