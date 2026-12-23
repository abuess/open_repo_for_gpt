"""Запись тренировки: предпросмотр, одно создание, неясный исход без повтора."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import jsonschema
import pytest

from app.garmin.client import GarminCallError, ToolInfo, parse_tool_result
from app.garmin.workout import GARMIN_EXERCISES, describe_spec, workout_spec
from app.garmin.write import GarminWriteAccessRequired, create_workout, preview_workout
from app.training.templates import CATALOG

TOOLS = json.loads((Path(__file__).parent / "fixtures" / "garmin" / "write_tools.json").read_text(encoding="utf-8"))
SCHEMAS = {t["name"]: t["input_schema"] for t in TOOLS}  # настоящие схемы Geekist, снятые list_tools
DAY = date(2026, 12, 23)
PLANNED = {"warmup": "5 минут лёгкого велосипеда", "exercises": ["chest_press", "row", "dead_bug"], "sets": 2,
           "reps": "8–10", "rest_s": 90, "rir": 3}
SPEC = workout_spec(PLANNED, DAY, {"chest_press": "42.5"})
NAME = "Тренер: Грудь и спина 23.12"


def ok(payload):
    return parse_tool_result({"structuredContent": payload, "content": []})


class FakeClient:
    def __init__(self, handlers, scopes=frozenset({"garmin:read", "garmin:write"})):
        self.handlers = handlers
        self.scopes = set(scopes)
        self.calls = []
        self.tools = [
            ToolInfo(name, "", SCHEMAS[name]) for name in ("garmin_preview_workout", "garmin_create_workout")
        ]

    async def find_tool(self, pred):
        return next((t for t in self.tools if pred(t)), None)

    async def call(self, name, args):
        jsonschema.validate(args, SCHEMAS[name])  # как сервис: лишнее или неверное поле — ошибка
        self.calls.append((name, args))
        res = self.handlers[name](args)
        if isinstance(res, Exception):
            raise res
        return res


def preview_handler(args):
    # форма ответа — как у живого сервиса 23.12.2026
    return ok({"ok": True, "status": "preview", "workout": args["workout"], "confirmation": "tok-1",
               "expiresAt": 4102444800000, "message": "No workout has been saved to Garmin."})


async def test_preview_then_create_once():
    client = FakeClient(
        {
            "garmin_preview_workout": preview_handler,
            "garmin_create_workout": lambda a: ok({"workoutId": 987}),
        }
    )
    p = await preview_workout(client, SPEC)
    assert p.token == "tok-1" and p.spec == SPEC and p.expires_at is not None
    res = await create_workout(client, p, confirmed=True)
    assert res.status == "created" and res.workout_id == "987"
    create_calls = [c for c in client.calls if c[0] == "garmin_create_workout"]
    assert create_calls == [
        ("garmin_create_workout", {"workout": p.spec, "confirmation": "tok-1", "confirmed": True})
    ]


async def test_not_confirmed_does_nothing():
    client = FakeClient({"garmin_preview_workout": preview_handler})
    p = await preview_workout(client, SPEC)
    res = await create_workout(client, p, confirmed=False)
    assert res.status == "not_confirmed"
    assert [c[0] for c in client.calls] == ["garmin_preview_workout"]


async def test_timeout_is_uncertain_and_not_repeated():
    client = FakeClient(
        {
            "garmin_preview_workout": preview_handler,
            "garmin_create_workout": lambda a: GarminCallError("garmin_create_workout:timeout", uncertain=True),
            "garmin_list_workouts": lambda a: ok(
                {"workouts": [{"workoutId": 5, "workoutName": NAME}, {"workoutId": 6, "workoutName": "Другое"}]}
            ),
        }
    )
    p = await preview_workout(client, SPEC)
    res = await create_workout(client, p, confirmed=True)
    assert res.status == "uncertain" and res.workout_id == "5"
    assert [c[0] for c in client.calls].count("garmin_create_workout") == 1


async def test_write_access_requested_when_scope_missing():
    client = FakeClient(
        {"garmin_require_write_access": lambda a: ok({"granted": False, "message": "Откройте ссылку"})},
        scopes={"garmin:read"},
    )
    with pytest.raises(GarminWriteAccessRequired):
        await preview_workout(client, SPEC)
    assert [c[0] for c in client.calls] == ["garmin_require_write_access"]


@pytest.mark.parametrize("key", sorted(CATALOG))
def test_every_exercise_fits_service_schema(key):
    assert key in GARMIN_EXERCISES
    for sets in (1, 3):
        spec = workout_spec({**PLANNED, "exercises": [key], "sets": sets}, DAY, {key: "20"})
        jsonschema.validate({"workout": spec}, SCHEMAS["garmin_preview_workout"])


def test_spec_weights_and_description():
    press, row, bug = (s["steps"][0] for s in SPEC["steps"][1:])
    assert press["weightKg"] == 42.5 and press["reps"] == 10 and "weightKg" not in row
    # свой вес, гравитрон и планка: без веса, планка — по времени
    other = workout_spec({**PLANNED, "exercises": ["assisted_pullup", "plank"]}, DAY, {"assisted_pullup": "30", "plank": "5"})
    pull, plank = (s["steps"][0] for s in other["steps"][1:])
    assert "weightKg" not in pull and "weightKg" not in plank and plank["time"] == 30 and "reps" not in plank
    text = describe_spec(SPEC)
    assert NAME in text and "разминка — 5 мин" in text
    assert "жим в тренажёре — 2 × 10 повторов, 42,5 кг, отдых 90 с" in text
    assert bug["exercise"] == {"category": "HIP_STABILITY", "name": "DEAD_BUG"}
