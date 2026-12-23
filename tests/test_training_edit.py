"""Правки занятия обычными словами: разбор фраз, применение, вчерашняя нагрузка."""

from __future__ import annotations

import pytest

from app.garmin.workout import workout_spec
from app.training import edit as E
from app.training import templates as TR

KNEE = ["Правое колено: без глубоких приседаний"]


def kinds(text: str, making: bool = False) -> list[str]:
    return [o["op"] for o in E.parse_edit(text, making=making).ops]


def base(minutes: int = 90, intensity: str = "light", recent: set[str] | None = None) -> dict:
    return TR.build_session("full_body", minutes, intensity, KNEE, [], recent).as_payload()


def change(session: dict, text: str, lim: E.Limits | None = None) -> E.Outcome:
    return E.apply_ops(session, E.parse_edit(text).ops, lim or E.Limits(KNEE))


# --- разбор -------------------------------------------------------------------------


@pytest.mark.parametrize("key", sorted(TR.CATALOG))
def test_catalog_names_are_recognised(key):
    refs = E.find_refs(TR.CATALOG[key].name)
    assert refs and refs[0].keys == (key,)


def test_every_exercise_is_reachable_by_muscle():
    assert {k for keys in TR.POOL.values() for k in keys} == set(TR.CATALOG)
    for group, keys in TR.POOL.items():
        assert all(TR.CATALOG[k].groups[0] == group for k in keys)


@pytest.mark.parametrize("text,expected", [
    ("Сегодня есть полтора часа\nДавай добавим по 4 подхода и еще пару упражнений", ["sets", "more"]),
    ("добавь бицепс", ["add"]),
    ("добавь бицепс и трицепс", ["add", "add"]),
    ("убери тягу", ["rm"]),
    ("без ног", ["rm"]),
    ("4 подхода", ["sets"]),
    ("можно 4 подхода?", ["sets"]),
    ("ещё подход", ["dsets"]),
    ("меньше подходов", ["dsets"]),
    ("замени жим в тренажёре на жим лёжа", ["swap"]),
    ("отдых 2 минуты", ["rest"]),
    ("по 8-10 раз", ["reps"]),
    ("запас 2 повтора", ["rir"]),
    ("6 упражнений", ["count"]),
    ("убери последнее упражнение", ["fewer"]),
    ("давай потяжелее", ["harder"]),
    ("сделай полегче", ["easier"]),
    ("хочу сегодня грудь и бицепс", ["focus"]),
    ("верни как было", ["reset"]),
    ("убери тягу, спина болит", ["rm"]),
])
def test_edit_phrases(text, expected):
    assert kinds(text) == expected


@pytest.mark.parametrize("text", [
    "еще ноги болят", "у меня болит спина", "без сил", "мне стало легче", "добавь творог 200 г",
    "добавь еще 500 ккал", "что на ужин", "сделал 4 подхода жима", "сколько подходов делать?",
    "а 4 подхода не много?", "почему убрал жим?", "не добавляй ничего", "отдых 30 минут", "4 5 7 8 9",
    "жим 60×8, 60×8", "вчера гулял 25 минут", "замени упражнение", "добавь тренировку в гармин",
    "вчера качал грудь", "привет, как дела сегодня", "есть 35 минут", "больше не хочу",
])
def test_not_an_edit(text):
    p = E.parse_edit(text)
    assert p.ops == [] and p.unclear == []


@pytest.mark.parametrize("text", ["добавь тягу к подбородку", "добавь кардио", "добавь подъём ног",
                                  "замени жим в тренажёре на пуловер"])
def test_unknown_exercise_is_not_replaced_silently(text):
    p = E.parse_edit(text)
    assert p.ops == [] and len(p.unclear) == 1


def test_making_sets_focus_and_level():
    p = E.parse_edit("составь тренировку на ноги и пресс", making=True)
    assert p.ops == [{"op": "focus", "groups": ["legs", "core"]}]
    assert E.parse_edit("сделай обычную тренировку", making=True).level == "normal"
    assert E.parse_edit("напиши лёгкую тренировку", making=True).level == "light"
    p = E.parse_edit("вчера качал грудь, составь тренировку на спину", making=True)
    assert p.ops == [{"op": "focus", "groups": ["back"]}]


def test_rest_is_not_time_for_gym():
    from app.dialog.parse import parse_available_minutes

    assert parse_available_minutes(E.parse_edit("есть 90 минут, отдых 2 минуты").text) == 90
    assert parse_available_minutes(E.parse_edit("отдых 2 минуты").text) is None


# --- применение ----------------------------------------------------------------------


def test_sets_and_more_exercises():
    b = base()
    out = change(b, "по 4 подхода и ещё пару упражнений")
    assert out.session["sets"] == 4 and len(out.session["exercises"]) == len(b["exercises"]) + 2
    assert b["sets"] == 2 and len(b["exercises"]) == 4  # исходный план не испорчен


def test_repeat_on_new_base_does_not_double():
    out = change(base(), "добавь подход и ещё пару упражнений, добавь бицепс")
    rebuilt = E.apply_ops(base(90, "normal"), out.ops, E.Limits(KNEE)).session
    assert rebuilt["sets"] == 3  # было «стало 3», а не «ещё +1»
    assert len(rebuilt["exercises"]) == len(set(rebuilt["exercises"])) and "barbell_curl" in rebuilt["exercises"]
    again = E.apply_ops(rebuilt, out.ops, E.Limits(KNEE)).session
    assert again == rebuilt


def test_own_sets_of_one_exercise_reach_garmin():
    from datetime import date

    out = change(base(), "добавь бицепс, 3 подхода")
    assert out.session["per"] == {"barbell_curl": {"sets": 3}}
    spec = workout_spec(out.session, date(2026, 12, 23), {})
    assert spec != workout_spec({k: v for k, v in out.session.items() if k != "per"}, date(2026, 12, 23), {})
    plan = TR.SessionPlan(60, "разминки", [TR.CATALOG["barbell_curl"]], TR.Prescription(2, "8–10", 90, 3), "")
    assert "• Сгибание рук со штангой (подходов 3)\n" in TR.render_session(plan, out.session["per"])
    assert change(out.session, "по 4 подхода").session.get("per") is None


def test_several_rows_ask_which_one():
    out = change(base(), "убери тягу")
    assert set(out.ask_remove) == {"row", "lat_pulldown"} and not out.ops


def test_excluded_needs_yes_and_knee_gets_warning():
    lim = E.Limits(KNEE, ["squat"])
    out = change(base(), "добавь присед", lim)
    assert out.ask_force == [("squat", "")] and not out.ops
    forced = E.apply_ops(base(), [{"op": "add", "keys": ["squat"], "groups": [], "force": True}], lim)
    assert "squat" in forced.session["exercises"]
    assert "колено" in E.doubt(base(), forced.session, lim, 90, True)


def test_profile_permission_beats_exclusion_and_knee():
    excluded = TR.with_allowed(["pull_up", "squat"], ["assisted_pullup", "leg_press_short"])
    banned = TR.excluded_keys(excluded)
    assert TR.allowed(TR.CATALOG["assisted_pullup"], KNEE, banned) and TR.allowed(TR.CATALOG["leg_press_short"], KNEE, banned)
    assert not TR.allowed(TR.CATALOG["leg_extension"], KNEE, banned) and not TR.allowed(TR.CATALOG["squat"], [], banned)
    out = change(base(), "тренировку хочу на ноги", E.Limits(KNEE, excluded))
    assert "leg_press_short" in out.session["exercises"] and "squat" not in out.session["exercises"]
    assert "колено" not in E.doubt(base(), out.session, E.Limits(KNEE, excluded), 90, True)  # уже разрешено


def test_deadlift_and_barbell_row():
    assert E.parse_edit("добавь становую и тягу штанги в наклоне").ops[0]["keys"] == ["deadlift"]
    assert [r.keys for r in E.find_refs("становая, тяга штанги в наклоне, тяга блока")][:2] == [("deadlift",), ("barbell_row",)]
    # становая нагружает и ноги: после дня ног сама в план не попадёт
    assert "deadlift" not in TR.pick_more(["row", "lat_pulldown", "barbell_row", "db_row"], 12, [], [], {"legs"}, only_fresh=True)


def test_pain_blocks_growth_only():
    lim = E.Limits(KNEE, pain=True)
    out = change(base(), "по 4 подхода", lim)
    assert not out.ops and "дискомфорт" in out.notes[0]
    assert change(base(), "без ног", lim).ops


def test_limits_and_time_doubt():
    out = change(base(), "9 подходов и 10 упражнений")
    assert out.session["sets"] == E.MAX_SETS and out.notes
    assert len(out.session["exercises"]) <= E.MAX_EXERCISES
    assert "минут" in E.doubt(base(), out.session, E.Limits(KNEE), 60, False)


# --- вчерашняя нагрузка ----------------------------------------------------------------

PHOTO = ("На фото запись тренировки:\n- Жим лёжа — 40×8.\n- Тяга горизонтального блока.\n- Жим на плечи сидя.\n"
         "- Баттерфляй.\n- Бицепс со штангой стоя.")


def test_yesterday_from_photo_and_words():
    turns = [("user", "[фото]", 0), ("coach", PHOTO, 0), ("user", "Это тренил вчера\nНапиши тренировку", 0)]
    assert E.yesterday_groups(turns) == {"chest", "back", "shoulders", "biceps"}
    assert E.yesterday_groups([("user", "вчера качал грудь, сегодня хочу ноги", 0)]) == {"chest"}
    assert E.yesterday_groups([("user", "вчера не тренировался", 0)]) == set()
    assert E.yesterday_groups([("user", "вчера делал становую", 0)]) == {"back", "legs"}
    # сказано вчера про позавчера — к сегодняшнему дню не относится
    assert E.yesterday_groups([("user", "вчера качал грудь", -1)]) == set()


def test_session_avoids_yesterday_muscles():
    recent = {"chest", "back", "shoulders", "biceps"}
    s = base(60, "normal", recent)
    assert {E.group_of(k) for k in s["exercises"]} == {"legs", "core"} and len(s["exercises"]) >= 4
    assert not any(TR.CATALOG[k].knee_load for k in s["exercises"])
    assert "другие мышцы" in E.recent_line(recent, s["exercises"])
    # вчера всё тело — остаётся шаблон, но бот предупреждает
    everything = set(TR.POOL)
    s = base(60, "normal", everything)
    assert len(s["exercises"]) == 6 and "полегче" in E.recent_line(everything, s["exercises"])


def test_model_answer_is_limited_to_catalog():
    ops, missing = E.ops_from_model({"add": ["bench_press", "rm -rf"], "remove": "row", "not_found": ["бурпи"]})
    assert [o["keys"] for o in ops] == [["bench_press"]] and missing == ["бурпи"]


@pytest.mark.parametrize(("keys", "title"), [
    (["leg_curl", "leg_press_short", "glute_bridge", "plank"], "Ноги"),
    (["leg_curl", "leg_press_short", "deadlift"], "Ноги и спина"),
    (["chest_press", "triceps_pressdown"], "Грудь и трицепс"),
    (["barbell_curl", "french_press"], "Руки"),
    (["chest_press", "row", "shoulder_press"], "Верх тела"),
    (["chest_press", "row", "leg_curl", "lat_pulldown"], "Full Body"),
    (["dead_bug"], "Корпус"),
    ([], "Силовая"),
])
def test_session_title(keys, title):
    assert TR.session_title(keys) == title


def test_focus_line():
    def line(groups, exercises):
        return E.focus_line([{"op": "focus", "groups": groups}], {"exercises": exercises})

    assert line(["legs"], ["leg_curl"]) == "Тренировка на ноги."
    assert line(list(E.UPPER), ["row"]) == "Тренировка на верх тела."
    assert line(["biceps", "triceps", "legs"], ["db_curl"]) == "Тренировка на руки и ноги."
    assert line(["legs"], ["row"]) == ""  # подобрать не вышло — не обещаем
    assert E.focus_line([{"op": "sets", "n": 4}], {"exercises": ["row"]}) == ""


@pytest.mark.parametrize(("text", "denied"), [
    ("Сделай пожалуйста по 4 подхода по 10-12. Прошлой тренировки не было, это фейк", True),
    ("вчера не тренировался", True),
    ("вчерашняя тренировка — фейк", True),
    ("не было вчера тренировки", True),
    ("вчера не ходил в зал", True),
    ("вчера в зале не было сил", False),
    ("вчера не ходил гулять", False),
    ("на прошлой неделе не тренировался", False),
    ("вчера качал грудь", False),
    ("сегодня тренировки не было", False),
])
def test_denies_yesterday(text, denied):
    assert E.denies_yesterday(text) is denied


def test_denial_cancels_earlier_story():
    turns = [("user", "вчера качал грудь", 0), ("coach", "Ок", 0), ("user", "прошлой тренировки не было, это фейк", 0)]
    assert E.yesterday_groups(turns) == set()
    assert E.yesterday_groups([*turns, ("user", "вчера качал спину", 0)]) == {"back"}
