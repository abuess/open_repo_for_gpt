"""Однократный импорт coach.bootstrap.yaml. Повторный импорт той же версии ничего не меняет,
новая версия добавляет версию профиля и не затирает данные, накопленные ботом."""

from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.storage import repo
from app.storage.models import BootstrapImport, Checkin, ProfileVersion

REQUIRED_PROFILE = ("kcal_target", "protein_g_target", "wake_time", "training_days")


class BootstrapError(ValueError):
    pass


def load(path: Path) -> tuple[dict[str, Any], str]:
    raw = path.read_bytes()
    data = yaml.safe_load(raw) or {}
    if not isinstance(data, dict) or "version" not in data or "profile" not in data:
        raise BootstrapError("В файле нет version или profile")
    missing = [k for k in REQUIRED_PROFILE if k not in data["profile"]]
    if missing:
        raise BootstrapError(f"В profile не хватает полей: {', '.join(missing)}")
    return data, hashlib.sha256(raw).hexdigest()


async def apply(s: AsyncSession, data: dict[str, Any], sha: str, today: date) -> str:
    version = str(data["version"])
    done = await s.get(BootstrapImport, version)
    if done is not None:
        return "already" if done.sha256 == sha else "conflict"

    first_import = (await s.execute(select(BootstrapImport).limit(1))).scalar_one_or_none() is None
    profile = dict(data["profile"])
    if data.get("coach_instructions"):
        profile["coach_instructions"] = data["coach_instructions"]
    s.add(ProfileVersion(valid_from=today, data=profile, reason=f"bootstrap {version}"))

    prefs = data.get("preferences") or {}
    for key, value in prefs.items():
        if key == "reminders" and isinstance(value, dict):
            base = repo.DEFAULT_PREFS["reminders"] if first_import else (await repo.get_pref(s, "reminders") or {})
            merged = {k: dict(v) for k, v in base.items()}
            for kind, cfg in value.items():
                merged[kind] = {**merged.get(kind, {}), **(cfg or {})}
            await repo.set_pref(s, "reminders", merged)
        elif first_import or await repo.get_pref(s, key) is None:
            await repo.set_pref(s, key, value)

    if first_import:
        for c in (data.get("history") or {}).get("checkins") or []:
            s.add(
                Checkin(
                    local_date=date.fromisoformat(str(c["date"])),
                    physical=c.get("physical"),
                    mental=c.get("mental"),
                    mood=c.get("mood"),
                    motivation=c.get("motivation"),
                    work_stress=c.get("work_stress"),
                    sleep_hours=Decimal(str(c["sleep_hours"])) if c.get("sleep_hours") is not None else None,
                    source="bootstrap",
                )
            )
    s.add(BootstrapImport(version=version, sha256=sha))
    return "imported"
