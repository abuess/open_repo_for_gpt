"""Шаблоны ответов. Работают и без модели: модель лишь переписывает их в стиле тренера."""

from __future__ import annotations

from datetime import date, time, timedelta, datetime
from decimal import Decimal

from app.domain.clock import human_date

SCORE_LABELS = {
    "physical": "физическая энергия",
    "mental": "психологическая энергия",
    "mood": "настроение",
    "motivation": "мотивация",
    "work_stress": "рабочий стресс",
}

METRIC_LABELS = {
    "sleep_seconds": "Сон",
    "sleep_score": "Sleep Score",
    "hrv_last_night": "HRV",
    "resting_hr": "Пульс покоя",
    "body_battery_morning": "Body Battery утром",
    "stress_avg": "Стресс Garmin",
    "steps": "Шаги",
    "physical": "Физическая энергия",
    "work_stress": "Рабочий стресс",
}

SURVEY_ASK = (
    "Дай пять оценок от 0 до 10. По порядку — физическая энергия, психологическая энергия, "
    "настроение, мотивация, рабочий стресс."
)

MODE_TITLES = {
    "stop": "стоп спорту на сегодня",
    "rest": "отдых",
    "walk": "спокойная прогулка",
    "gym_light": "лёгкий зал",
    "gym_short": "короткий зал",
    "gym": "зал по плану",
}


def num(v: Decimal | int | float | None) -> str:
    if v is None:
        return "—"
    d = Decimal(str(v))
    if d == d.to_integral_value():
        return str(int(d))
    return f"{d.normalize():f}".replace(".", ",")


def hhmm(t: time) -> str:
    return f"{t.hour:02d}:{t.minute:02d}"


def minus_minutes(t: time, minutes: int) -> time:
    dt = datetime.combine(date(2000, 1, 2), t) - timedelta(minutes=minutes)
    return dt.time()


def scores_line(scores: dict[str, int]) -> str:
    parts = [f"{SCORE_LABELS[k]} {v}/10" for k, v in scores.items() if k in SCORE_LABELS]
    return ", ".join(parts)


def stale_note(metric_label: str, d: date, today: date) -> str:
    return f"{metric_label}: последние данные за {human_date(d, today)}."


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


HELP = (
    "Пиши как удобно — пойму обычный текст. Например:\n"
    "• «4 5 7 8 9» — утренние оценки\n"
    "• «спал 6,5 ч», «вчера гулял 25 минут»\n"
    "• «иду в зал, есть 35 минут», «жим 60×8, 60×8», «закончил»\n"
    "• «составь тренировку на ноги», «добавь бицепс», «по 4 подхода», «убери тягу», «отдых 2 минуты»\n"
    "• «вчера качал грудь и спину» — сегодня дам другие мышцы\n"
    "• «пока 1450 ккал и 95 белка», «что на ужин?»\n"
    "• «вес 85,6», «талия 92», «отчёт за неделю»\n"
    "• «когда лечь?», «завтра встаю в 7»\n"
    "• «пауза до понедельника», «исправь последнее»"
)

SEVERE = (
    "Остановимся со спортом на сегодня. Если есть боль в груди, слабость в руке, спутанность, "
    "обморок или резкое ухудшение — звони 103 или 112 прямо сейчас. Я не ставлю диагнозов. "
    "Напиши, когда станет лучше, — вернёмся к плану."
)

NO_MODEL_MODE = "Сейчас работаю без модели: понимаю команды и типовые фразы, свободный разговор ограничен."

GARMIN_PRIVACY = (
    "Перед первым чтением Garmin — что происходит с данными.\n"
    "• Читаю через сервис Geekist (сторонний, не Garmin): сон, HRV, пульс покоя, Body Battery, стресс, шаги "
    "и сводки активностей. GPS-треки и идентификаторы устройств не беру.\n"
    "• Храню в своей базе на твоём сервере, чтобы сравнивать дни. Токен доступа лежит отдельным файлом, "
    "не в базе и не в чате.\n"
    "• Модели (если включена) передаю только короткую сводку чисел, без токенов и полного журнала.\n"
    "• Отключить можно в «Настройках», выгрузить или удалить журнал — там же."
)

GARMIN_TO_WATCH = ("Чтобы пройти её с часами, открой в Garmin Connect «Тренировки», выбери её "
                   "и нажми «Отправить на устройство».")

PHOTO_NO_MODEL = ("Фото разбираю только с подключённой моделью, сейчас она выключена. "
                  "Пришли итог текстом, например «пока 1450 ккал и 95 белка». Фото я не храню.")
PHOTO_FAILED = ("Не получилось разобрать фото. Пришли итог текстом, например «пока 1450 ккал и 95 белка». "
                "Фото я не храню.")
