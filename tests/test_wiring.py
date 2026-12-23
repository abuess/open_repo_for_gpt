"""Сборка тренера: флаги .env — потолок, без файлов учётных данных внешние сервисы не подключаются."""

from __future__ import annotations

import json

from app import wiring
from app.config import Settings


def _settings(tmp_path, **env):
    return Settings(SECRETS_DIR=str(tmp_path), **env)


def test_empty_env_values(tmp_path):
    s = _settings(tmp_path, OWNER_TELEGRAM_ID="", MODEL_ENABLED="", MODEL_DAILY_BUDGET="", DELIVERY_MODE="")
    assert (s.owner_telegram_id, s.model_enabled, s.model_daily_budget, s.delivery_mode) == (0, False, 30, "off")


async def test_everything_off_by_default(tmp_path):
    parts = wiring.build(_settings(tmp_path))
    assert parts.coach.provider_factory is None
    assert parts.coach.garmin_sync is None and parts.coach.garmin_writer is None
    await parts.aclose()


async def test_flags_without_credentials(tmp_path):
    parts = wiring.build(_settings(tmp_path, MODEL_ENABLED="1", GARMIN_ENABLED="1", GARMIN_WRITE_ENABLED="1"))
    assert parts.coach.provider_factory is None and parts.coach.garmin_sync is None
    assert "нет файла" in parts.status["model"] and "нет файла" in parts.status["garmin"]
    await parts.aclose()


async def test_flags_with_credentials(tmp_path):
    (tmp_path / "openai-credentials.json").write_text(json.dumps({"access_token": "x"}))
    (tmp_path / "geekist-credentials.json").write_text(json.dumps({"access_token": "y"}))
    parts = wiring.build(_settings(tmp_path, MODEL_ENABLED="1", GARMIN_ENABLED="1", GARMIN_WRITE_ENABLED="0"))
    assert parts.coach.provider_factory is not None
    assert parts.coach.provider_factory({}).name == "siwc"
    assert parts.coach.garmin_sync is not None
    assert parts.coach.garmin_writer is None  # запись включается отдельным флагом
    await parts.aclose()
