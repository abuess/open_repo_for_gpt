"""Запись тренировки: предпросмотр, одно создание, неясный исход без повтора."""

from __future__ import annotations

import pytest

from app.garmin.client import GarminCallError, ToolInfo, parse_tool_result
from app.garmin.write import GarminWriteAccessRequired, create_workout, preview_workout

SPEC = {"workoutName": "Ноги А", "steps": [{"type": "exercise", "name": "Жим ногами", "sets": 3}]}


def ok(payload):
    return parse_tool_result({"structuredContent": payload, "content": []})


class FakeClient:
    def __init__(self, handlers, scopes=frozenset({"garmin:read", "garmin:write"})):
        self.handlers = handlers
        self.scopes = set(scopes)
        self.calls = []
        self.tools = [
            ToolInfo("garmin_preview_workout", "", {"type": "object", "properties": {"workout": {"type": "object"}}}),
            ToolInfo(
                "garmin_create_workout",
                "",
                {
                    "type": "object",
                    "properties": {
                        "workout": {"type": "object"},
                        "confirmationToken": {"type": "string"},
                        "confirmed": {"type": "boolean"},
                    },
                },
            ),
        ]

    async def find_tool(self, pred):
        return next((t for t in self.tools if pred(t)), None)

    async def call(self, name, args):
        self.calls.append((name, args))
        res = self.handlers[name](args)
        if isinstance(res, Exception):
            raise res
        return res


def preview_handler(args):
    return ok({"workout": {**args["workout"], "normalized": True}, "confirmationToken": "tok-1", "summary": "3 подхода"})


async def test_preview_then_create_once():
    client = FakeClient(
        {
            "garmin_preview_workout": preview_handler,
            "garmin_create_workout": lambda a: ok({"workoutId": 987}),
        }
    )
    p = await preview_workout(client, SPEC)
    assert p.token == "tok-1" and p.spec["normalized"] is True and p.summary_text == "3 подхода"
    res = await create_workout(client, p, confirmed=True)
    assert res.status == "created" and res.workout_id == "987"
    create_calls = [c for c in client.calls if c[0] == "garmin_create_workout"]
    assert create_calls == [
        ("garmin_create_workout", {"workout": p.spec, "confirmationToken": "tok-1", "confirmed": True})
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
                {"workouts": [{"workoutId": 5, "workoutName": "Ноги А"}, {"workoutId": 6, "workoutName": "Другое"}]}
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
