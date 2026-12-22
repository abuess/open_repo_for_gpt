"""Расчёт дневного итога и остатка питания."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True)
class Macros:
    """Известные значения КБЖУ."""

    kcal: Decimal | None = None
    protein_g: Decimal | None = None
    fat_g: Decimal | None = None
    carbs_g: Decimal | None = None


@dataclass(frozen=True)
class SnapshotIn:
    """Дневной итог на момент сообщения."""

    id: int
    as_of: datetime
    macros: Macros


@dataclass(frozen=True)
class EntryIn:
    """Блюдо и сведения о его учёте в итоге."""

    id: int
    eaten_at: datetime
    macros: Macros
    included_in_snapshot: bool | None
    accuracy: str = "exact"
    kcal_low: Decimal | None = None
    kcal_high: Decimal | None = None


@dataclass(frozen=True)
class DayTotal:
    """Итог с основанием расчёта и вопросами для уточнения."""

    eaten: Macros
    basis: str
    unresolved_entry_ids: tuple[int, ...]
    estimated: bool
    kcal_range: tuple[Decimal, Decimal] | None


def latest_snapshot(snapshots: list[SnapshotIn]) -> SnapshotIn | None:
    """Выбирает последний итог, при совпадении времени берёт больший id."""
    return max(snapshots, key=lambda s: (s.as_of, s.id), default=None)


def _sum_known(values: list[Decimal | None]) -> Decimal | None:
    known = [v for v in values if v is not None]
    return sum(known, Decimal(0)) if known else None


def day_total(snapshot: SnapshotIn | None, entries: list[EntryIn]) -> DayTotal:
    """Добавляет к итогу только блюда, не учтённые в нём."""
    added = []
    unresolved = []
    for entry in entries:
        if snapshot is not None:
            if entry.included_in_snapshot is True:
                continue
            if entry.included_in_snapshot is None:
                if entry.eaten_at <= snapshot.as_of:
                    continue
                unresolved.append(entry.id)
        added.append(entry)

    parts = [e.macros for e in added]
    if snapshot is None:
        basis = "entries" if added else "none"
    else:
        basis = "mixed" if added else "snapshot"
        parts.append(snapshot.macros)

    eaten = Macros(
        _sum_known([m.kcal for m in parts]),
        _sum_known([m.protein_g for m in parts]),
        _sum_known([m.fat_g for m in parts]),
        _sum_known([m.carbs_g for m in parts]),
    )
    estimated = any(e.accuracy == "estimate" for e in added)
    kcal_range = None
    if estimated:
        low = high = snapshot.macros.kcal if snapshot else None
        for e in added:
            approximate = e.accuracy == "estimate"
            low = _sum_known([low, e.kcal_low if approximate and e.kcal_low is not None else e.macros.kcal])
            high = _sum_known([high, e.kcal_high if approximate and e.kcal_high is not None else e.macros.kcal])
        if low is not None and high is not None:
            kcal_range = (low, high)
    return DayTotal(eaten, basis, tuple(unresolved), estimated, kcal_range)


def _difference(goal: Decimal | None, actual: Decimal | None) -> Decimal | None:
    return goal - actual if goal is not None and actual is not None else None


def remaining(target: Macros, eaten: Macros) -> Macros:
    """Вычисляет остатки по известным парам значений."""
    return Macros(
        _difference(target.kcal, eaten.kcal),
        _difference(target.protein_g, eaten.protein_g),
        _difference(target.fat_g, eaten.fat_g),
        _difference(target.carbs_g, eaten.carbs_g),
    )


def _number(value: Decimal) -> str:
    result = format(value, "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return result.replace(".", ",")


def describe_remaining(target: Macros, eaten: Macros) -> str:
    """Описывает остатки, достигнутые цели и перебор."""
    rest = remaining(target, eaten)
    if rest.fat_g is None and rest.carbs_g is None and rest.protein_g == 0:
        if rest.kcal is not None and rest.kcal > 0:
            return f"Белок добран, ккал осталось {_number(rest.kcal)}."

    sentences = []
    left = []
    for value, label, unit, done in (
        (rest.kcal, "ккал", "ккал", "Цель по ккал достигнута"),
        (rest.protein_g, "белку", "г белка", "Белок добран"),
        (rest.fat_g, "жирам", "г жиров", "Жиры добраны"),
        (rest.carbs_g, "углеводам", "г углеводов", "Углеводы добраны"),
    ):
        if value is None:
            continue
        if value > 0:
            left.append(f"{_number(value)} {unit}")
        elif value == 0:
            sentences.append(f"{done}.")
        else:
            suffix = "" if label == "ккал" else " г"
            sentences.append(f"Перебор по {label} на {_number(-value)}{suffix}.")
    if left:
        items = ", ".join(left[:-1]) + " и " + left[-1] if len(left) > 1 else left[0]
        sentences.append(f"Осталось {items}.")
    return " ".join(sentences)
