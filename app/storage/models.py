"""Схема PostgreSQL. Источник чисел для бота — эти таблицы, а не пересказ модели."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.domain import clock


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSONB, list[Any]: JSONB}


def _now_col() -> Mapped[datetime]:
    # Время ставит приложение (по часам тренера, их подменяет симулятор); server_default — запасной.
    return mapped_column(DateTime(timezone=True), default=lambda: clock.now(), server_default=func.now(), nullable=False)


# --- Профиль и настройки ---------------------------------------------------------------


class ProfileVersion(Base):
    """Версии целей и параметров. Новая версия действует с valid_from и не переписывает прошлое."""

    __tablename__ = "profile_versions"
    id: Mapped[int] = mapped_column(primary_key=True)
    valid_from: Mapped[date] = mapped_column(Date, nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(nullable=False)
    reason: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = _now_col()


class Preference(Base):
    __tablename__ = "preferences"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class BootstrapImport(Base):
    __tablename__ = "bootstrap_imports"
    version: Mapped[str] = mapped_column(String(64), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    imported_at: Mapped[datetime] = _now_col()


# --- Метрики Garmin --------------------------------------------------------------------


class MetricSample(Base):
    """Одно значение метрики за календарную дату Garmin.

    completeness: complete | partial | missing | error. Пропуск, ноль и ошибка различаются:
    при missing/error value = NULL.
    """

    __tablename__ = "metric_samples"
    __table_args__ = (UniqueConstraint("source", "metric", "metric_date", name="uq_metric_day"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    metric: Mapped[str] = mapped_column(String(48), nullable=False)
    value: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    unit: Mapped[str] = mapped_column(String(16), default="")
    metric_date: Mapped[date] = mapped_column(Date, nullable=False)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = _now_col()
    source: Mapped[str] = mapped_column(String(24), nullable=False)  # garmin | manual
    completeness: Mapped[str] = mapped_column(String(12), nullable=False, default="complete")
    extra: Mapped[dict[str, Any]] = mapped_column(default=dict)


Index("ix_metric_by_date", MetricSample.metric, MetricSample.metric_date)


class GarminSync(Base):
    """Отметка чтения по каждой категории данных."""

    __tablename__ = "garmin_sync"
    category: Mapped[str] = mapped_column(String(32), primary_key=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_complete_date: Mapped[date | None] = mapped_column(Date)
    last_error: Mapped[str] = mapped_column(Text, default="")
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GarminActivity(Base):
    """Сводка активности Garmin без GPS-треков и идентификаторов устройств."""

    __tablename__ = "garmin_activities"
    garmin_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    activity_type: Mapped[str] = mapped_column(String(48), default="")
    name: Mapped[str] = mapped_column(String(200), default="")
    start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    local_date: Mapped[date | None] = mapped_column(Date)
    duration_s: Mapped[int | None] = mapped_column(Integer)
    calories: Mapped[int | None] = mapped_column(Integer)
    steps: Mapped[int | None] = mapped_column(Integer)
    linked: Mapped[bool] = mapped_column(Boolean, default=False)  # уже связана с отчётом
    details: Mapped[dict[str, Any]] = mapped_column(default=dict, server_default="{}")  # дистанция, пульс, подходы
    received_at: Mapped[datetime] = _now_col()


class ServiceNotice(Base):
    """Уведомления Geekist: показываем по правилам сервиса, без повторов по ID."""

    __tablename__ = "service_notices"
    notice_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    heading: Mapped[str] = mapped_column(String(80), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    action_required: Mapped[bool] = mapped_column(Boolean, default=False)
    shown_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = _now_col()


# --- Самооценка и измерения ------------------------------------------------------------


class Checkin(Base):
    """Пять независимых оценок 0–10 и сон. Исправление создаёт новую версию (supersedes_id)."""

    __tablename__ = "checkins"
    id: Mapped[int] = mapped_column(primary_key=True)
    local_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(12), default="morning")  # morning | update
    physical: Mapped[int | None] = mapped_column(Integer)
    mental: Mapped[int | None] = mapped_column(Integer)
    mood: Mapped[int | None] = mapped_column(Integer)
    motivation: Mapped[int | None] = mapped_column(Integer)
    work_stress: Mapped[int | None] = mapped_column(Integer)
    sleep_hours: Mapped[Decimal | None] = mapped_column(Numeric(4, 2))
    note: Mapped[str] = mapped_column(Text, default="")
    supersedes_id: Mapped[int | None] = mapped_column(ForeignKey("checkins.id"))
    superseded: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(24), default="telegram")
    created_at: Mapped[datetime] = _now_col()


class Measurement(Base):
    __tablename__ = "measurements"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # weight | waist
    value: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    unit: Mapped[str] = mapped_column(String(8), nullable=False)
    local_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(24), default="telegram")
    supersedes_id: Mapped[int | None] = mapped_column(ForeignKey("measurements.id"))
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = _now_col()


# --- План дня и договорённости ---------------------------------------------------------


class DailyPlan(Base):
    """Версия плана на дату. Новая версия не удаляет прежнюю, а ссылается на неё."""

    __tablename__ = "daily_plans"
    __table_args__ = (UniqueConstraint("local_date", "version", name="uq_plan_version"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    mode: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True)
    previous_id: Mapped[int | None] = mapped_column(ForeignKey("daily_plans.id"))
    created_at: Mapped[datetime] = _now_col()


COMMITMENT_STATUSES = (
    "proposed",
    "agreed",
    "done",
    "partial",
    "moved",
    "cancelled",
    "no_report",
)


class Commitment(Base):
    __tablename__ = "commitments"
    id: Mapped[int] = mapped_column(primary_key=True)
    due_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # gym | walk | bedtime | nutrition | other
    text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="proposed")
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("daily_plans.id"))
    moved_to_id: Mapped[int | None] = mapped_column(ForeignKey("commitments.id"))
    report: Mapped[str] = mapped_column(Text, default="")
    garmin_activity_id: Mapped[str | None] = mapped_column(String(32))
    asked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _now_col()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# --- Тренировки ------------------------------------------------------------------------


class TrainingSession(Base):
    __tablename__ = "sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    local_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("daily_plans.id"))
    status: Mapped[str] = mapped_column(String(12), default="planned")  # planned|active|done|cancelled
    template: Mapped[str] = mapped_column(String(48), default="")
    planned: Mapped[dict[str, Any]] = mapped_column(default=dict)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    garmin_activity_id: Mapped[str | None] = mapped_column(String(32))
    report: Mapped[str] = mapped_column(Text, default="")
    rpe: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _now_col()


class ExerciseSet(Base):
    __tablename__ = "exercise_sets"
    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"), index=True)
    exercise: Mapped[str] = mapped_column(String(80), nullable=False)
    equipment: Mapped[str] = mapped_column(String(40), default="")
    weight_kg: Mapped[Decimal | None] = mapped_column(Numeric(6, 2))
    reps: Mapped[int | None] = mapped_column(Integer)
    rir: Mapped[int | None] = mapped_column(Integer)
    rpe: Mapped[Decimal | None] = mapped_column(Numeric(3, 1))
    knee: Mapped[str] = mapped_column(String(80), default="")
    position: Mapped[int] = mapped_column(Integer, default=0)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = _now_col()


# --- Питание ---------------------------------------------------------------------------


class FoodSnapshot(Base):
    """Итог за день на момент времени. Новый снимок за ту же дату заменяет прежний."""

    __tablename__ = "food_snapshots"
    id: Mapped[int] = mapped_column(primary_key=True)
    local_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    kcal: Mapped[Decimal | None] = mapped_column(Numeric(7, 1))
    protein_g: Mapped[Decimal | None] = mapped_column(Numeric(6, 1))
    fat_g: Mapped[Decimal | None] = mapped_column(Numeric(6, 1))
    carbs_g: Mapped[Decimal | None] = mapped_column(Numeric(6, 1))
    source: Mapped[str] = mapped_column(String(16), default="text")  # text | photo
    superseded: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = _now_col()


class FoodEntry(Base):
    """Отдельное блюдо. included_in_snapshot снимает двойной счёт при смешении способов."""

    __tablename__ = "food_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    local_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    kcal: Mapped[Decimal | None] = mapped_column(Numeric(7, 1))
    protein_g: Mapped[Decimal | None] = mapped_column(Numeric(6, 1))
    fat_g: Mapped[Decimal | None] = mapped_column(Numeric(6, 1))
    carbs_g: Mapped[Decimal | None] = mapped_column(Numeric(6, 1))
    accuracy: Mapped[str] = mapped_column(String(12), default="exact")  # exact | estimate
    kcal_low: Mapped[Decimal | None] = mapped_column(Numeric(7, 1))
    kcal_high: Mapped[Decimal | None] = mapped_column(Numeric(7, 1))
    included_in_snapshot: Mapped[bool | None] = mapped_column(Boolean)
    corrected_id: Mapped[int | None] = mapped_column(ForeignKey("food_entries.id"))
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    eaten_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _now_col()


# --- Диалог ----------------------------------------------------------------------------


class DialogState(Base):
    """Открытые вопросы и незавершённые опросы. Один ключ — одна ветка (survey, clarify ...)."""

    __tablename__ = "dialog_state"
    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    state: Mapped[dict[str, Any]] = mapped_column(nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class MessageLink(Base):
    """Привязка сообщения Telegram к сущности: ответ на сообщение относится к его дате и записи."""

    __tablename__ = "message_links"
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    entity: Mapped[str] = mapped_column(String(24), nullable=False)
    entity_id: Mapped[int | None] = mapped_column(BigInteger)
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = _now_col()


class ChatTurn(Base):
    """Короткая история реплик для контекста модели. Храним ограниченное окно."""

    __tablename__ = "chat_turns"
    id: Mapped[int] = mapped_column(primary_key=True)
    role: Mapped[str] = mapped_column(String(8), nullable=False)  # user | coach
    text: Mapped[str] = mapped_column(Text, nullable=False)
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = _now_col()


class DailyNote(Base):
    __tablename__ = "daily_notes"
    local_date: Mapped[date] = mapped_column(Date, primary_key=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    open_items: Mapped[list[Any]] = mapped_column(default=list)


# --- Подтверждения, входящие события, доставка -----------------------------------------


class Confirmation(Base):
    """Одноразовое подтверждение конкретной версии действия (например, сохранения в Garmin)."""

    __tablename__ = "confirmations"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(12), default="pending")  # pending|used|expired|unknown|failed
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = _now_col()


class InboundEvent(Base):
    __tablename__ = "inbound_events"
    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    received_at: Mapped[datetime] = _now_col()


OUTBOX_STATUSES = ("pending", "sending", "sent", "unknown", "failed", "skipped")


class Outbox(Base):
    __tablename__ = "outbox"
    __table_args__ = (
        UniqueConstraint("owner_id", "local_date", "event_type", "slot", name="uq_outbox_slot"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    slot: Mapped[str] = mapped_column(String(16), nullable=False, server_default=text("'main'"))
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending")
    text: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = _now_col()
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ModelUsage(Base):
    __tablename__ = "model_usage"
    local_date: Mapped[date] = mapped_column(Date, primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, default=0)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str] = mapped_column(String(80), default="")
