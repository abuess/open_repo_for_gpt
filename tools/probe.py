"""Живая проверка подключений на сервере (в контейнере). Ничего не пишет в Garmin.

    python -m tools.probe host-id   # хост-ID сервера для `tools/connect.py openai --host-id`
    python -m tools.probe openai    # refresh, список моделей, один короткий запрос
    python -m tools.probe garmin    # список инструментов и по одному вызову чтения → /secrets/probe

Ответы Garmin содержат личные данные и не обезличиваются автоматически, поэтому сохраняются
только в /secrets/probe (0600). Токены не печатаются.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.domain import clock

WRITE_MARKERS = ("create", "delete", "update", "preview", "require_write", "schedule", "upload", "write", "set_", "remove")
EXTRA_READ_TOOLS = ("garmin_account_status", "garmin_data_catalog", "garmin_workout_capabilities")


def _dump(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
    os.replace(tmp, path)


def host_id() -> int:
    from app.ai.siwc import ensure_host_id

    print(ensure_host_id(get_settings().openai_host_id_path))
    return 0


async def probe_openai() -> int:
    from app.ai.siwc import SiwcClient, SiwcError

    s = get_settings()
    client = SiwcClient(s.openai_credentials_path, s.openai_host_id_path)
    if not client.available():
        print("openai: нет файла учётных данных или скоупа chatgpt.tokens.use.direct:", s.openai_credentials_path)
        return 1
    try:
        await client.ensure_fresh()
        print("openai: токен действителен")
        models = await client.list_models()
        print("openai: модели:", ", ".join(f"{m.get('slug')} ({m.get('display_name', '')})" for m in models) or "нет")
        slug = s.model_slug or (models[0]["slug"] if models else "")
        if not slug:
            print("openai: нет доступных моделей")
            return 1
        res = await client.respond(
            model=slug,
            instructions="Отвечай одним словом.",
            input=[{"role": "user", "content": "Ответь словом: ок"}],
            timeout=60,
        )
        print(f"openai: модель={res.model} ответ={res.text.strip()[:80]!r} статус=ok")
        return 0
    except SiwcError as e:
        print(f"openai: ошибка {type(e).__name__} code={e.code} status={e.status}")
        return 2


def _is_read_tool(name: str) -> bool:
    if name in EXTRA_READ_TOOLS:
        return True
    if not (name.startswith("garmin_get_") or name.startswith("garmin_list_")):
        return False
    return not any(m in name for m in WRITE_MARKERS)


def _id_from(payload: Any, keys: tuple[str, ...]) -> Any:
    if isinstance(payload, dict):
        for k in keys:
            if payload.get(k) not in (None, ""):
                return payload[k]
        for v in payload.values():
            r = _id_from(v, keys)
            if r is not None:
                return r
    elif isinstance(payload, list):
        for v in payload:
            r = _id_from(v, keys)
            if r is not None:
                return r
    return None


async def probe_garmin() -> int:
    from app.garmin.client import GarminMCP
    from app.garmin.normalize import normalize_activities, normalize_daily
    from app.garmin.oauth import GarminAuthError, GarminTokenStore
    from app.garmin.sync import build_range_calls

    s = get_settings()
    clock.set_timezone(s.timezone)
    out = s.secrets_dir / "probe"
    store = GarminTokenStore(s.garmin_credentials_path)
    if not store.available():
        print("garmin: нет файла учётных данных:", s.garmin_credentials_path)
        return 1
    today = clock.local_date()
    start = today - timedelta(days=2)
    known_ids: dict[str, Any] = {}
    try:
        async with GarminMCP(store, s.garmin_mcp_url) as client:
            tools = await client.list_tools()
            _dump(
                out / "garmin-tools.json",
                [{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in tools],
            )
            print(f"garmin: инструментов {len(tools)} → {out / 'garmin-tools.json'}")
            read = [t for t in tools if _is_read_tool(t.name)]
            # списки первыми: из них берём ID для garmin_get_activity / garmin_get_workout
            read.sort(key=lambda t: (not t.name.startswith("garmin_list_"), t.name))
            for t in read:
                args = _args_for(t, start, today, known_ids, build_range_calls)
                if args is None:
                    print(f"  {t.name}: пропущен (не можем заполнить обязательные параметры)")
                    continue
                res = await client.call(t.name, args)
                payload = res.payload()
                _dump(
                    out / f"{t.name}.json",
                    {
                        "tool": t.name,
                        "args": args,
                        "is_error": res.is_error,
                        "structured": res.structured,
                        "text": res.text,
                        "notices": [n.__dict__ for n in res.notices],
                        "privacy_notice": res.privacy_notice,
                        "retry_after": res.retry_after,
                    },
                )
                if t.name == "garmin_list_activities":
                    known_ids["activity"] = _id_from(payload, ("activityId", "activity_id"))
                if t.name == "garmin_list_workouts":
                    known_ids["workout"] = _id_from(payload, ("workoutId", "workout_id", "id"))
                metrics = normalize_daily(payload, today=today)
                acts = normalize_activities(payload)
                summary = sorted({f"{m.metric}:{m.completeness}" for m in metrics})
                status = "ошибка" if res.is_error else "ok"
                print(f"  {t.name}: {status}; метрик {len(metrics)} {summary[:12]}; активностей {len(acts)}")
                for n in res.notices:
                    print(f"    [{n.heading}] {'(нужно действие) ' if n.action_required else ''}{n.text[:200]}")
                if res.privacy_notice:
                    print("    privacyNotice:", res.privacy_notice[:200])
                if res.retry_after:
                    print(f"    лимит запросов: повтор через {res.retry_after:.0f} с — останавливаюсь")
                    break
    except GarminAuthError as e:
        print(f"garmin: ошибка авторизации code={e.code} — нужно заново выполнить tools/connect.py garmin")
        return 2
    except Exception as e:  # noqa: BLE001
        print(f"garmin: сбой {type(e).__name__}: {str(e)[:200]}")
        return 2
    return 0


def _args_for(tool: Any, start: Any, end: Any, known: dict[str, Any], build: Any) -> dict[str, Any] | None:
    """Аргументы для пробного вызова: даты по схеме, известные ID, первое значение enum."""
    from dataclasses import replace

    schema = dict(tool.input_schema or {})
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    fixed: dict[str, Any] = {}
    for key in ("activityId", "activity_id"):
        if key in props and known.get("activity") is not None:
            fixed[key] = known["activity"]
    for key in ("workoutId", "workout_id"):
        if key in props and known.get("workout") is not None:
            fixed[key] = known["workout"]
    for key in required - set(fixed):
        spec = props.get(key) or {}
        if isinstance(spec, dict) and spec.get("enum"):
            fixed[key] = spec["enum"][0]
    reduced = replace(tool, input_schema={**schema, "required": sorted(required - set(fixed))})
    calls = build(reduced, start, end)
    if calls is None:
        return None
    base = calls[-2] if len(calls) > 1 else calls[-1]  # одна дата — берём вчера: сегодня день не закончен
    return {**base, **fixed}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.probe")
    ap.add_argument("target", choices=["host-id", "openai", "garmin"])
    args = ap.parse_args(argv)
    if args.target == "host-id":
        return host_id()
    if args.target == "openai":
        return asyncio.run(probe_openai())
    return asyncio.run(probe_garmin())


if __name__ == "__main__":
    sys.exit(main())
