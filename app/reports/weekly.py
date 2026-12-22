"""Факты за последние семь завершённых дней."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP


MIN_COMPARABLE = 4
_MONTHS = ("янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")


@dataclass(frozen=True)
class MetricSummary:
    """Покрытие и средние за два периода."""

    metric: str
    coverage: int
    mean: Decimal | None
    prev_coverage: int
    prev_mean: Decimal | None
    delta: Decimal | None
    missing_days: tuple[date, ...]
    values: tuple[tuple[date, Decimal], ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class BodySummary:
    """Средний вес и два последних замера талии."""

    weight_mean: Decimal | None
    weight_days: int
    weight_prev_mean: Decimal | None
    weight_prev_days: int
    waist_last: Decimal | None
    waist_last_date: date | None
    waist_change: Decimal | None


@dataclass(frozen=True)
class TrainingSummary:
    """План и результаты тренировок в зале."""

    planned: int
    done: int
    partial: int
    moved: int
    cancelled: int
    no_report: int


@dataclass(frozen=True)
class WeeklyReport:
    """Сводка с границами двух недель."""

    period: tuple[date, date]
    prev_period: tuple[date, date]
    metrics: tuple[MetricSummary, ...]
    body: BodySummary
    training: TrainingSummary


def week_bounds(today: date) -> tuple[tuple[date, date], tuple[date, date]]:
    """Возвращает включительные границы текущего и предыдущего периодов."""
    return (
        (today - timedelta(days=7), today - timedelta(days=1)),
        (today - timedelta(days=14), today - timedelta(days=8)),
    )


def _mean(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    return (sum(values, Decimal(0)) / len(values)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def _metric(
    name: str, values: dict[date, Decimal | None], days: tuple[date, ...]
) -> MetricSummary:
    missing = tuple(d for d in days if values.get(d) is None)
    current = [v for d in days if (v := values.get(d)) is not None]
    previous = [v for d in days if (v := values.get(d - timedelta(days=7))) is not None]
    mean, prev_mean = _mean(current), _mean(previous)
    delta = None
    if min(len(current), len(previous)) >= MIN_COMPARABLE:
        assert mean is not None and prev_mean is not None
        delta = mean - prev_mean
    vals = tuple((d, v) for d in days if (v := values.get(d)) is not None)
    return MetricSummary(name, len(current), mean, len(previous), prev_mean, delta, missing, vals)


def _body(
    today: date, weights: list[tuple[date, Decimal]], waists: list[tuple[date, Decimal]]
) -> BodySummary:
    period, prev_period = week_bounds(today)
    by_day: dict[date, list[Decimal]] = defaultdict(list)
    for day, value in weights:
        if prev_period[0] <= day <= period[1]:
            by_day[day].append(value)
    current = []
    previous = []
    for day, values in by_day.items():
        # Не округляем дневное среднее до расчёта недельного.
        group = current if day >= period[0] else previous
        group.append(sum(values, Decimal(0)) / len(values))

    history = sorted(((d, v) for d, v in waists if d < today), key=lambda item: item[0])
    last_day, last = history[-1] if history else (None, None)
    change = last - history[-2][1] if last is not None and len(history) >= 2 else None
    return BodySummary(
        _mean(current), len(current), _mean(previous), len(previous), last, last_day, change
    )


def build_weekly(
    today: date,
    daily: dict[str, dict[date, Decimal | None]],
    weights: list[tuple[date, Decimal]],
    waists: list[tuple[date, Decimal]],
    commitments: list[tuple[date, str, str]],
) -> WeeklyReport:
    """Собирает показатели, замеры и тренировки без данных за сегодня."""
    period, prev_period = week_bounds(today)
    days = tuple(period[0] + timedelta(days=i) for i in range(7))
    metrics = tuple(_metric(name, values, days) for name, values in daily.items())
    counts = Counter(
        status for day, kind, status in commitments
        if kind == "gym" and period[0] <= day <= period[1]
    )
    training = TrainingSummary(
        counts.total(), counts["done"], counts["partial"], counts["moved"],
        counts["cancelled"], counts["no_report"],
    )
    return WeeklyReport(period, prev_period, metrics, _body(today, weights, waists), training)


def _dates(days: tuple[date, ...]) -> str:
    months: dict[int, list[str]] = defaultdict(list)
    for day in days:
        months[day.month].append(str(day.day))
    return ", ".join(f"{', '.join(nums)} {_MONTHS[m - 1]}" for m, nums in months.items())


def _number(value: Decimal, signed: bool = False) -> str:
    sign = "+" if signed and value > 0 else ""
    return sign + format(value, "f").replace(".", ",")


def render_weekly(r: WeeklyReport, labels: dict[str, str]) -> str:
    """Форматирует факты отчёта без рекомендаций."""
    start, end = r.period
    lines = [f"Неделя {start:%d.%m.%Y} — {end:%d.%m.%Y}"]
    empty = [labels.get(m.metric, m.metric) for m in r.metrics if m.coverage == 0]
    for m in r.metrics:
        if m.coverage == 0:
            continue
        label = labels.get(m.metric, m.metric)
        unit = " ч" if m.metric in ("sleep", "sleep_hours", "sleep_h") else ""
        if m.coverage <= 2 and m.values:
            # По одному-двум дням среднее вводит в заблуждение — показываем сами дни.
            days = "; ".join(f"{d.day} {_MONTHS[d.month - 1]} — {_number(v)}{unit}" for d, v in m.values)
            lines.append(f"{label}: только {days}. Других данных за неделю нет.")
            continue
        average = "нет данных" if m.mean is None else f"{_number(m.mean)}{unit} в среднем"
        line = f"{label}: {average}, покрытие {m.coverage}/7"
        if m.missing_days:
            line += f" (нет данных: {_dates(m.missing_days)})"
        if m.delta is None:
            line += ", сравнения нет: мало данных."
        else:
            line += f", к прошлой неделе {_number(m.delta, True)}{unit}."
        lines.append(line)

    body = r.body
    if body.weight_mean is not None:
        weight = f"Вес: {_number(body.weight_mean)} кг в среднем, покрытие {body.weight_days}/7"
        if (body.weight_prev_mean is not None
                and min(body.weight_days, body.weight_prev_days) >= MIN_COMPARABLE):
            weight += f", к прошлой неделе {_number(body.weight_mean - body.weight_prev_mean, True)} кг"
        lines.append(weight + ".")
    if body.waist_last is not None and body.waist_last_date is not None:
        waist = f"Талия: {_number(body.waist_last)} см ({body.waist_last_date:%d.%m.%Y})"
        if body.waist_change is not None:
            waist += f", с прошлого замера {_number(body.waist_change, True)} см"
        lines.append(waist + ".")
    if empty:
        lines.append("Нет данных за неделю: " + ", ".join(empty) + ".")
    if all(m.delta is None for m in r.metrics if m.coverage) and any(m.coverage for m in r.metrics):
        lines.append("Для сравнения с прошлой неделей пока мало данных.")
    t = r.training
    if t.planned == 0:
        lines.append("Зал: на неделе не было запланированных тренировок.")
    else:
        parts = [f"выполнено {t.done}"] + [
            f"{name} {n}" for name, n in (("частично", t.partial), ("перенесено", t.moved),
                                          ("отменено", t.cancelled), ("без отчёта", t.no_report)) if n
        ]
        lines.append(f"Зал: из {t.planned} запланированных " + ", ".join(parts) + ".")
    return "\n".join(lines)
