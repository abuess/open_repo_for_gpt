"""Примеры сообщений и границы допустимых значений."""

from datetime import time
from decimal import Decimal as D

import pytest

from app.dialog.parse import (
    INTENTS, SCORE_FIELDS, Ambiguous, FoodTotal, MeasurementValue, Scores, SetEntry, WalkReport,
    detect_intents, parse_clock_time, parse_duration_minutes, parse_energy_update, parse_food_total,
    parse_measurements, parse_relative_day, parse_scores, parse_sets, parse_sleep_hours, parse_walk,
)


@pytest.mark.parametrize("text", ["4 5 7 8 9", "4,5,7,8,9", "4/5/7/8/9", "4 5 7 8 9. Спал 6 часов"])
def test_open_survey(text):
    assert parse_scores(text, True) == Scores(4, 5, 7, 8, 9)
    assert parse_scores(text, False) is None


@pytest.mark.parametrize("text", ["оценки 4 5 7 8 9", "ОЦЕНКИ: 4, 5, 7, 8, 9"])
def test_explicit_survey(text):
    assert tuple(parse_scores(text, False).filled()) == SCORE_FIELDS
    assert parse_scores(text, False) == Scores(4, 5, 7, 8, 9)


@pytest.mark.parametrize("text", [
    "11 2 3 4 5", "1 2 3 4 11", "1 2 999 4 5", "-1 2 3 4 5", "1 2 3 4", "1 2 3 4 5 6",
    "стресс 11", "тело -2", "стресс 7,5", "стресс 7/12", "оценки: 1 2 3 4 15",
])
def test_bad_scores(text):
    assert parse_scores(text, True) is None


@pytest.mark.parametrize("text,expected", [
    ("стресс 7", Scores(work_stress=7)), ("стресс всё-таки 7", Scores(work_stress=7)),
    ("стресс все-таки 7", Scores(work_stress=7)), ("рабочий стресс 9", Scores(work_stress=9)),
    ("энергия физическая 4", Scores(physical=4)), ("физическая 4", Scores(physical=4)),
    ("физическая энергия 4", Scores(physical=4)), ("физ 4", Scores(physical=4)),
    ("психологическая 5", Scores(mental=5)), ("псих 5", Scores(mental=5)),
    ("голова 5", Scores(mental=5)), ("ментальная 5", Scores(mental=5)),
    ("настроение 7", Scores(mood=7)), ("мотивация 8", Scores(motivation=8)),
    ("тело 0, стресс 10", Scores(physical=0, work_stress=10)),
    ("оценки: 0/1/5/9/10", Scores(0, 1, 5, 9, 10)),
])
def test_named_scores(text, expected):
    assert parse_scores(text, False) == expected
    assert parse_energy_update(text) is None


def test_filled():
    assert Scores(physical=0, mood=6).filled() == {"physical": 0, "mood": 6}


@pytest.mark.parametrize("text,expected", [
    ("Сил уже 7", 7), ("силы 7", 7), ("энергия 7/10", 7), ("энергия 7", 7),
    ("по силам 6", 6), ("силы 0", 0), ("сил 10", 10), ("энергия 11", None),
    ("сил -1", None), ("силы 6,5", None), ("энергия 4/5", None),
])
def test_energy(text, expected):
    assert parse_energy_update(text) == expected
    assert parse_scores(text, True) is None


@pytest.mark.parametrize("text,hours", [
    ("спал 6 часов", "6"), ("спал 6,5 ч", "6.5"), ("спал 7:30", "7.5"),
    ("сон 5 ч 40 мин", "5.67"), ("спал часов 6", "6"), ("поспал 8", "8"),
    ("выспался 16", "16"), ("4 5 7 8 9. Спал 6 часов", "6"), ("сон 0:00", "0"),
    ("6 часов", None), ("сон 16:01", None), ("спал 7:60", None), ("спал 6:5", None),
    ("сон 17", None), ("сон -2", None), ("спал 5 ч 60 мин", None), ("спал 30 минут", None),
])
def test_sleep(text, hours):
    assert parse_sleep_hours(text) == (None if hours is None else D(hours))


@pytest.mark.parametrize("text", [
    "У меня уже 1450 ккал и 95 г белка", "пока 1450 ккал и 95 белка", "1450 ккал, 95 б",
    "ккал 1450/95", "1450/95 ккал", "съел 1450/95", "пока 1450/95", "уже 1450/95",
])
def test_food_pair(text):
    assert parse_food_total(text) == FoodTotal(D(1450), D(95))


@pytest.mark.parametrize("text,expected", [
    ("итого 1900 и 130", FoodTotal(D(1900), D(130), is_final=True)),
    ("итого 1450/95", FoodTotal(D(1450), D(95), is_final=True)),
    ("всего за день 1900 ккал", FoodTotal(D(1900), None, is_final=True)),
    ("за день белка 95", FoodTotal(None, D(95), is_final=True)),
    ("белка 95", FoodTotal(None, D(95))), ("белок 95,5", FoodTotal(None, D("95.5"))),
    ("жиры 70", FoodTotal(None, None, D(70))), ("ж 70", FoodTotal(None, None, D(70))),
    ("углеводы 250", FoodTotal(None, None, None, D(250))),
    ("у 250", FoodTotal(None, None, None, D(250))),
    ("б/ж/у 120/70/250", FoodTotal(None, D(120), D(70), D(250))),
    ("1900 ккал Б/Ж/У 120,5/70/250", FoodTotal(D(1900), D("120.5"), D(70), D(250))),
    ("б 0 ж 10 у 12,5", FoodTotal(None, D(0), D(10), D("12.5"))),
    ("1450/95", None), ("1450", None), ("сил уже 7/10", None), ("-30 ккал", None),
    ("энергия уже 8/10", None), ("б/ж/у 120/70", None),
])
def test_food(text, expected):
    assert parse_food_total(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("вес 85,6", [MeasurementValue("weight", D("85.6"), "kg")]),
    ("85.6 кг", [MeasurementValue("weight", D("85.6"), "kg")]),
    ("талия 92", [MeasurementValue("waist", D(92), "cm")]),
    ("талия 92 см, вес 85,4", [
        MeasurementValue("waist", D(92), "cm"), MeasurementValue("weight", D("85.4"), "kg"),
    ]),
    ("вес 30, талия 200", [MeasurementValue("weight", D(30), "kg"), MeasurementValue("waist", D(200), "cm")]),
    ("талия 40 вес 250", [MeasurementValue("waist", D(40), "cm"), MeasurementValue("weight", D(250), "kg")]),
    ("талия 39, вес 29", []), ("вес 250,1 талия 201", []), ("-85 кг", []),
    ("жим 60 кг", []), ("сгибание ног 35кг 12 раз", []), ("просто 70", []), ("70 71", []),
    ("29,99", []), ("251", []), ("вес 70 см", []), ("талия 92 кг", []),
])
def test_measurements(text, expected):
    assert parse_measurements(text) == expected


@pytest.mark.parametrize("text", ["70", "30", "250", "85,6"])
def test_ambiguous(text):
    assert parse_measurements(text) == [Ambiguous(D(text.replace(",", ".")), ("weight", "gym_weight"))]


@pytest.mark.parametrize("text,expected", [
    ("Жим 60×8, 60×8", [SetEntry("жим", D(60), 8)] * 2),
    ("жим 60×8,62,5×6", [SetEntry("жим", D(60), 8), SetEntry("жим", D("62.5"), 6)]),
    ("тяга 50x10 x3", [SetEntry("тяга", D(50), 10, 3)]),
    ("тяга 50 на 10, 3 подхода", [SetEntry("тяга", D(50), 10, 3)]),
    ("Сгибание  ног 35кг 12 раз", [SetEntry("сгибание ног", D(35), 12)]),
    ("60×8 60×8 62,5×6", [SetEntry(None, D(60), 8)] * 2 + [SetEntry(None, D("62.5"), 6)]),
    ("жим 60x8; тяга 50x10", [SetEntry("жим", D(60), 8), SetEntry("тяга", D(50), 10)]),
    ("жим 60Х8\nтяга 50*10", [SetEntry("жим", D(60), 8), SetEntry("тяга", D(50), 10)]),
    ("отжимания без веса 12 раз", [SetEntry("отжимания", None, 12)]),
    ("собственный вес × 10 х2", [SetEntry(None, None, 10, 2)]),
    ("0x1 500x100", [SetEntry(None, D(0), 1), SetEntry(None, D(500), 100)]),
    ("501х10 0х0 30х101", []), ("-60x8", []), ("жим 50x8 x0", []), ("жим 60 кг", []),
    ("50x8,5", []), ("50x-1", []), ("-62,5x8", []),
])
def test_sets(text, expected):
    assert parse_sets(text) == expected



@pytest.mark.parametrize("text,expected", [
    ("есть 35 минут", 35), ("полчаса", 30), ("час", 60), ("есть час", 60),
    ("полтора часа", 90), ("минут 40", 40), ("45 мин", 45), ("1,5 часа", 90),
    ("1 минута", 1), ("5 часов", 300), ("301 мин", None), ("0 минут", None),
    ("-1 час", None), ("1.5 ч", 90), ("6 часов", None),
])
def test_duration(text, expected):
    assert parse_duration_minutes(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("вчера гулял минут 25", WalkReport(25, -1)), ("прогулялся 40 минут", WalkReport(40, 0)),
    ("гулял", WalkReport(None, 0)), ("вчера выходил гулять", WalkReport(None, -1)),
    ("прогулка полчаса", WalkReport(30, 0)), ("погулял час", WalkReport(60, 0)),
    ("прошёлся", WalkReport(None, 0)), ("прошелся", WalkReport(None, 0)),
    ("не гулял", None), ("вчера не выходил гулять", None), ("не прогулялся", None),
])
def test_walk(text, expected):
    assert parse_walk(text) == expected


@pytest.mark.parametrize("text,has_pain", [
    ("колено болит", True), ("болит колено", True), ("дискомфорт в колене", True), ("ноет колено", True),
    ("колено норм", False), ("колено не болит", False), ("без боли", False), ("нет дискомфорта", False),
    ("готово, было тяжело, колено норм", False),
])
def test_pain_negation(text, has_pain):
    assert ("pain" in detect_intents(text)) is has_pain


DAY_ONE = "4 5 7 8 9. Спал 6 часов, вчера гулял минут 25. Сегодня на зал есть только полчаса."


def test_day_one_message_splits_durations():
    from app.dialog.parse import parse_available_minutes

    assert parse_walk(DAY_ONE) == WalkReport(25, -1)
    assert parse_available_minutes(DAY_ONE) == 30
    assert parse_sleep_hours(DAY_ONE) == D("6")


@pytest.mark.parametrize("text,expected", [
    ("есть 35 минут", 35), ("погулял 40 минут", None), ("спал 7 часов", None),
    ("спал 7 часов, на зал час", 60), ("прогулка полчаса. В зал есть 45 минут", 45),
])
def test_available_minutes(text, expected):
    from app.dialog.parse import parse_available_minutes

    assert parse_available_minutes(text) == expected


@pytest.mark.parametrize("text,offset", [
    ("сегодня", 0), ("вчера", -1), ("позавчера", -2), ("ЗАВТРА встаю в 7", 1), ("послезавтра", 0),
])
def test_relative_day(text, offset):
    assert parse_relative_day(text) == offset


@pytest.mark.parametrize("text,expected", [
    ("завтра встаю в 7", time(7)), ("в 23:30", time(23, 30)), ("к 8.15", time(8, 15)),
    ("в 7 утра", time(7)), ("в 11 вечера", time(23)), ("в 0", time(0)),
    ("в 23:59", time(23, 59)), ("к 24:00", None), ("в 7:60", None), ("в 7:2", None),
    ("в -1", None), ("в 7,5", None), ("7:30", time(7, 30)), ("4 5 7 8 9", None),
    ("7 часов", None), ("в 7:", None),
])
def test_clock_time(text, expected):
    assert parse_clock_time(text) == expected


_PHRASES = {
    "greeting": "доброе утро|привет|утро",
    "gym_go": "иду в зал|пошёл в зал|еду на тренировку|в зал",
    "workout_make": "составь тренировку|Еще раз - тренировка для теста записи|сделай мне лёгкую тренировку|дай тестовую тренировку на сегодня|составь план тренировки",
    "gym_done": "готово|закончил|потренировался|сделал тренировку|отзанимался",
    "gym_skip": (
        "не пойду|идти не буду|пропущу зал|не буду тренироваться|отменяю зал|"
        "не иду в зал|не пойду в зал|не еду на тренировку|в зал не пойду"
    ),
    "gym_swap": "заменить упражнение|замени|нет тренажёра|занят тренажёр",
    "no_energy": "нет сил|без сил|устал|разбит|сил нет",
    "food_question": "что поесть|что на ужин|что съесть|чем перекусить|что на обед",
    "sleep_question": "когда лечь|во сколько спать|когда спать|отбой",
    "wake_change": "встаю в|подъём в|проснусь в",
    "pause": "пауза|не пиши до|помолчи",
    "resume": "продолжаем|снять паузу",
    "week_report": "отчёт за неделю|итоги недели|недельный отчёт",
    "correct_last": "исправь последнее|исправь|ошибся",
    "export": "выгрузи|экспорт",
    "delete_data": "удали мои данные|удалить все данные",
    "garmin_save": "занеси тренировку в гармин|сохрани в Garmin|отправь план на часы",
    "charged": "зарядил|синхронизировал|всё заряжено",
    "help": "помощь|что ты умеешь",
    "pain": "болит|боль|дискомфорт в колене|ноет колено",
    "severe_symptom": (
        "боль в груди|давит в груди|темнеет в глазах|потерял сознание|обморок|"
        "онемела рука|сильное головокружение|задыхаюсь"
    ),
    "show_plan": "покажи план|Окей, дай списком что делаем|Дай план - что делаем|что сегодня делаем|покажи тренировку",
}


@pytest.mark.parametrize("key,phrase", [
    (key, phrase) for key, phrases in _PHRASES.items() for phrase in phrases.split("|")
])
def test_intent(key, phrase):
    assert detect_intents(phrase) == [key]
    assert detect_intents(phrase.replace("ё", "е").upper()) == [key]


def test_intent_order_and_negations():
    assert tuple(_PHRASES) == INTENTS
    assert detect_intents("Сил нет, привет! Устал. Не иду в зал, что съесть?") == [
        "no_energy", "greeting", "gym_skip", "food_question",
    ]
    assert detect_intents("силы есть, не устал, не разбит") == []
    assert detect_intents("Колено болит, задыхаюсь") == ["pain", "severe_symptom"]
    assert detect_intents("приветствие, болит123, заново") == []


@pytest.mark.parametrize("text", ["", "  ", "☃??", "абракадабра", "9" * 5000, None])
def test_garbage(text):
    assert parse_scores(text, True) is None
    assert parse_energy_update(text) is None
    assert parse_sleep_hours(text) is None
    assert parse_food_total(text) is None
    assert parse_measurements(text) == []
    assert parse_sets(text) == []
    assert parse_duration_minutes(text) is None
    assert parse_walk(text) is None
    assert parse_relative_day(text) == 0
    assert parse_clock_time(text) is None
    assert detect_intents(text) == []


@pytest.mark.parametrize("text", [
    "напиши план питания", "какие упражнения лучше для спины", "что делаем с коленом", "покажи план на неделю",
    "Что скажешь по последней доступной тренировке?",
])
def test_not_show_plan(text):
    assert "show_plan" not in detect_intents(text)
