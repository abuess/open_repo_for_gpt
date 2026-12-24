"""Чистый разбор коротких сообщений владельца."""

import re
from dataclasses import dataclass
from datetime import time
from decimal import Decimal, ROUND_HALF_UP


def _clean(text: str) -> str:
    return " ".join(text.lower().replace("ё", "е").split()) if isinstance(text, str) else ""


# Ограничиваем длину числа и не извлекаем хвост отрицательного или дробного числа.
_NUM = r"[0-9]{1,12}(?:[.,][0-9]{1,10})?"
_START = r"(?<![\w+\-−.,])"
_END = r"(?!\w|[.,][0-9])"
_SEP = r"\s*[:=]?\s*"


def _decimal(value: str) -> Decimal:
    return Decimal(value.replace(",", "."))


SCORE_FIELDS = ("physical", "mental", "mood", "motivation", "work_stress")


@dataclass(frozen=True)
class Scores:
    """Ответы на опрос самочувствия."""

    physical: int | None = None
    mental: int | None = None
    mood: int | None = None
    motivation: int | None = None
    work_stress: int | None = None

    def filled(self) -> dict[str, int]:
        """Возвращает только заполненные поля."""
        return {key: v for key in SCORE_FIELDS if (v := getattr(self, key)) is not None}


_SCORE_LABELS = {
    "physical": r"физ(?:ическая)?(?: энергия)?|тело",
    "mental": r"псих(?:ологическая)?|голова|ментальная(?: энергия)?",
    "mood": r"настроение",
    "motivation": r"мотивация",
    "work_stress": r"(?:рабочий )?стресс",
}
_RATING = rf"{_SEP}([0-9]{{1,2}})(?:\s*/\s*10)?{_END}(?!\s*/)"
_FIVE = re.compile(r"[0-9]{1,2}(?:(?:\s*[,/]\s*|\s+)[0-9]{1,2}){4}(?!\w|[.,/]\d|\s*[,/]?\s*\d)")


def parse_scores(text: str, expecting: bool) -> Scores | None:
    """Разбирает пятёрку в контексте опроса или отдельные подписанные оценки."""
    text = _clean(text)
    label = re.search(rf"\bоценки\b{_SEP}", text)
    if expecting or label:
        match = _FIVE.match(text, label.end() if label else 0)
        if match:
            numbers = [int(n) for n in re.findall(r"[0-9]+", match[0])]
            return Scores(*numbers) if max(numbers) <= 10 else None
    values = {}
    for key, pattern in _SCORE_LABELS.items():
        match = re.search(rf"\b(?:{pattern})\b(?: все[- ]таки)?{_RATING}", text)
        if match and int(match[1]) <= 10:
            values[key] = int(match[1])
    return Scores(**values) if values else None


def parse_energy_update(text: str) -> int | None:
    """Извлекает общую оценку сил без уточнения вида энергии."""
    match = re.search(
        rf"\b(?:силы?|по силам|(?<!физическая )(?<!ментальная )энергия)\b(?: уже)?{_RATING}",
        _clean(text),
    )
    return int(match[1]) if match and int(match[1]) <= 10 else None


_HOURS = r"(?:час(?:а|ов)?|ч)"
_MINUTES = r"мин(?:ут(?:а|ы)?)?"
_SLEEP = re.compile(
    rf"\b(?:спал|сон|поспал|выспался)\b{_SEP}(?:{_HOURS}\s+)?"
    rf"(?P<hours>{_NUM})(?:"
    rf":(?P<clock>[0-9]{{2}})|"
    rf"\s*{_HOURS}(?:\s*(?P<minutes>[0-9]{{1,3}})\s*{_MINUTES})?"
    rf")?{_END}(?!:|\s*{_MINUTES}\b)"
)


def parse_sleep_hours(text: str) -> Decimal | None:
    """Переводит длительность сна в часы с точностью до сотых."""
    match = _SLEEP.search(_clean(text))
    if not match:
        return None
    hours = _decimal(match["hours"])
    minutes = int(match["clock"] or match["minutes"] or "0")
    if minutes >= 60 or (minutes and hours != int(hours)):
        return None
    total = hours + Decimal(minutes) / 60
    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if total <= 16 else None


@dataclass(frozen=True)
class FoodTotal:
    """Сообщённый итог питания."""

    kcal: Decimal | None
    protein_g: Decimal | None
    fat_g: Decimal | None = None
    carbs_g: Decimal | None = None
    is_final: bool = False


_FOOD_LABEL = r"ккал|бел(?:ок|ка|ки|ков)|жир(?:ы|а|ов)?|углевод(?:ы|а|ов)?|[бжу]"
_FOOD_KEYS = {"к": "kcal", "б": "protein_g", "ж": "fat_g", "у": "carbs_g"}
_FOOD = re.compile(
    rf"\bб\s*/\s*ж\s*/\s*у\b{_SEP}(?P<p>{_NUM})\s*/\s*(?P<f>{_NUM})\s*/\s*(?P<c>{_NUM}){_END}"
    rf"|{_START}(?P<bare>[0-9]{{3,5}})(?:\s*/\s*| и )(?P<bareprot>{_NUM})\s*(?:г\s*)?бел(?:ок|ка|ки|ков)\b"
    rf"|\b(?P<context>ккал|съел|пока|уже|итог|итого|за день)\b{_SEP}"
    rf"(?P<kcal>{_NUM})(?:\s*/\s*| и )(?P<protein>{_NUM}){_END}(?!\s*/)"
    rf"|{_START}(?P<k>{_NUM})\s*/\s*(?P<prot>{_NUM})\s*ккал\b"
    rf"|{_START}(?P<amount>{_NUM})\s*(?:г\s*)?(?P<after>{_FOOD_LABEL})\b"
    rf"|\b(?P<before>{_FOOD_LABEL})\b{_SEP}(?P<value>{_NUM})(?:\s*г)?{_END}(?!\s*/)"
)


def parse_food_total(text: str) -> FoodTotal | None:
    """Распознаёт подписанные КБЖУ и сокращённые записи итогов."""
    text = _clean(text)
    final = bool(re.search(r"\b(?:итого|за день)\b", text))
    values = {}
    for match in _FOOD.finditer(text):
        if match["p"]:
            values.update(
                protein_g=_decimal(match["p"]),
                fat_g=_decimal(match["f"]),
                carbs_g=_decimal(match["c"]),
            )
        elif match["bare"]:  # «1250 и 70 белка»
            values.update(kcal=_decimal(match["bare"]), protein_g=_decimal(match["bareprot"]))
        elif match["kcal"] or match["k"]:
            if match["context"] == "уже" and re.search(
                r"\b(?:силы?|по силам|энергия) $", text[:match.start()]
            ):
                continue
            values.update(
                kcal=_decimal(match["kcal"] or match["k"]),
                protein_g=_decimal(match["protein"] or match["prot"]),
            )
        else:
            label = match["before"] or match["after"]
            values[_FOOD_KEYS[label[0]]] = _decimal(match["value"] or match["amount"])
    if not values:
        return None
    return FoodTotal(
        values.get("kcal"), values.get("protein_g"), values.get("fat_g"), values.get("carbs_g"), final
    )



@dataclass(frozen=True)
class MeasurementValue:
    """Замер тела в килограммах или сантиметрах."""

    kind: str
    value: Decimal
    unit: str


@dataclass(frozen=True)
class Ambiguous:
    """Число, для которого нужно уточнить назначение."""

    value: Decimal
    options: tuple[str, ...]


@dataclass(frozen=True)
class SetEntry:
    """Подход или несколько одинаковых подходов."""

    exercise: str | None
    weight_kg: Decimal | None
    reps: int
    count: int = 1


_TIMES = r"(?:[xх×*]|на)"
_SET = re.compile(
    rf"(?:{_START}(?P<kg>{_NUM})\s*(?:кг\s*(?:{_TIMES}\s*)?|{_TIMES}\s*)"
    rf"|\b(?:без веса|собственный вес)\b\s*(?:{_TIMES}\s*)?)"
    rf"(?P<reps>[0-9]{{1,4}})(?:\s*раз(?:а)?)?"
    rf"(?:\s*(?:[xх×*]\s*(?P<count>[0-9]{{1,4}})|,?\s*(?P<sets>[0-9]{{1,4}}) подход(?:а|ов)?))?"
    rf"{_END}"
)


def parse_sets(text: str) -> list[SetEntry]:
    """Разбирает подходы, сохраняя название в пределах одного упражнения."""
    result = []
    if not isinstance(text, str):
        return result
    for part in re.split(r"[;\r\n]", text):
        part = _clean(part)
        # Запятая между соседними подходами может идти без пробела.
        part = re.sub(rf"({_TIMES}\s*[0-9]+),(?={_NUM}\s*{_TIMES})", r"\1, ", part)
        exercise = None
        for index, match in enumerate(_SET.finditer(part)):
            if index == 0:
                exercise = part[:match.start()].strip(" ,:–—-") or None
            kg = _decimal(match["kg"]) if match["kg"] else None
            reps = int(match["reps"])
            count = int(match["count"] or match["sets"] or "1")
            if 1 <= reps <= 100 and (kg is None or kg <= 500) and count > 0:
                result.append(SetEntry(exercise, kg, reps, count))
    return result


_MEASUREMENT = re.compile(
    rf"\b(?P<label>вес|талия)\b{_SEP}(?P<value>{_NUM})(?:\s*(?P<unit>кг|см))?{_END}"
    rf"|{_START}(?P<kg>{_NUM})\s*кг\b"
)
_EXERCISE = re.compile(r"\b(?:жим|тяга|присед(?:ания)?|штанга|гантели|подход|сгибание|разгибание)\b")


def parse_measurements(text: str) -> list[MeasurementValue | Ambiguous]:
    """Отличает замеры тела от рабочих весов и уточняет голые числа."""
    cleaned = _clean(text)
    if re.fullmatch(_NUM, cleaned):
        value = _decimal(cleaned)
        return [Ambiguous(value, ("weight", "gym_weight"))] if 30 <= value <= 250 else []

    result = []
    for part in re.split(r"[;\r\n]", text if isinstance(text, str) else ""):
        part = _clean(part)
        gym = _SET.search(part) or _EXERCISE.search(part)
        for match in _MEASUREMENT.finditer(part):
            if match["kg"] and gym:
                continue
            value = _decimal(match["value"] or match["kg"])
            if match["label"] == "талия":
                if match["unit"] != "кг" and 40 <= value <= 200:
                    result.append(MeasurementValue("waist", value, "cm"))
            elif match["unit"] != "см" and 30 <= value <= 250:
                result.append(MeasurementValue("weight", value, "kg"))
    return result


_DURATION = re.compile(
    rf"{_START}(?P<value>{_NUM})\s*(?P<unit>{_HOURS}|{_MINUTES})\b"
    rf"|\b{_MINUTES}\s+(?P<reverse>{_NUM}){_END}"
    rf"|\b(?P<word>полчаса|полтора часа|час)\b"
)


def parse_duration_minutes(text: str) -> int | None:
    """Переводит интервал в целые минуты в пределах пяти часов."""
    text = _clean(text)
    match = _DURATION.search(text)
    if not match:
        return None
    if match["word"]:
        if match["word"] == "час" and re.search(r"\d\s*$", text[:match.start()]):
            return None
        return {"полчаса": 30, "полтора часа": 90, "час": 60}[match["word"]]
    minutes = _decimal(match["value"] or match["reverse"])
    if match["unit"] and match["unit"].startswith("ч"):
        minutes *= 60
    return int(minutes) if 1 <= minutes <= 300 and minutes == int(minutes) else None


@dataclass(frozen=True)
class WalkReport:
    """Длительность прогулки и день относительно сегодняшнего."""

    minutes: int | None
    day_offset: int


_WALK = re.compile(r"\b(?P<negative>не )?(?:гулял|прогулка|прогулялся|погулял|выходил гулять|прошелся)\b")
_SLEEP_CLAUSE = re.compile(r"\b(?:спал|поспал|проспал|сон|сна)\b")


def clauses(text: str) -> list[str]:
    """Части сообщения: предложения и фрагменты между запятыми."""
    return [p.strip() for p in re.split(r"[.;!?\n]+(?:\s|$)|,\s*", _clean(text)) if p.strip()]


def parse_walk(text: str) -> WalkReport | None:
    """Распознаёт сообщение о состоявшейся прогулке. Длительность берётся из той же части фразы."""
    for part in clauses(text):
        walk = _WALK.search(part)
        if not walk:
            continue
        if walk["negative"]:
            return None
        return WalkReport(parse_duration_minutes(part), -1 if re.search(r"\bвчера\b", part) else 0)
    return None


def parse_available_minutes(text: str) -> int | None:
    """Время на тренировку: длительность из части фразы, где речь не о сне и не о прогулке."""
    for part in clauses(text):
        if _WALK.search(part) or _SLEEP_CLAUSE.search(part):
            continue
        minutes = parse_duration_minutes(part)
        if minutes is not None:
            return minutes
    return None


def parse_relative_day(text: str) -> int:
    """Возвращает сдвиг дня относительно сегодня."""
    match = re.search(r"\b(позавчера|вчера|завтра)\b", _clean(text))
    return {"позавчера": -2, "вчера": -1, "завтра": 1}[match[1]] if match else 0


def parse_clock_time(text: str) -> time | None:
    """Извлекает время суток с учётом утренней и вечерней записи."""
    match = re.search(
        r"(?:\b[вк] |^(?=[0-9]{1,2}:))"
        r"([0-9]{1,2})(?:[:.]([0-9]{2}))?(?!\w|:|[.,]\d)(?: (утра|вечера))?",
        _clean(text),
    )
    if not match:
        return None
    hour, minute = int(match[1]), int(match[2] or 0)
    if hour > 23 or minute > 59:
        return None
    if match[3] == "вечера" and 1 <= hour < 12:
        hour += 12
    elif match[3] == "утра" and hour == 12:
        hour = 0
    return time(hour, minute)



INTENTS = (
    "greeting", "gym_go", "workout_make", "gym_done", "gym_skip", "gym_swap", "no_energy", "food_question",
    "sleep_question", "wake_change", "pause", "resume", "week_report", "correct_last",
    "export", "delete_data", "garmin_save", "charged", "help", "pain", "severe_symptom", "show_plan",
)

# Более конкретные фразы занимают весь фрагмент: «боль в груди» не даёт ещё и «боль».
_INTENT_PATTERNS = {
    "severe_symptom": (
        r"боль в груди|давит в груди|темнеет в глазах|потерял сознание|обморок|"
        r"онемела рука|сильное головокружение|задыхаюсь"
    ),
    "greeting": r"доброе утро|привет|утро",
    "gym_skip": (
        r"не (?:иду|пойду|пошел|еду|поеду)(?: в зал| на тренировку)?|"
        r"идти не буду(?: в зал)?|пропущу зал|не буду тренироваться|отменяю зал|"
        r"отмен(?:и|яю|яем|ить) тренировку|"
        r"не в зал|в зал (?:не (?:иду|пойду|еду)|идти не буду)"
    ),
    "gym_go": r"(?:иду |пошел |еду )?в зал|еду на тренировку",
    "workout_make": (
        r"(?<!не )(?:состав(?:ь|ить|ишь)|напиши|собери|подбери|придумай|сделай|создай|распиши|предложи|накидай|дай|давай|"
        r"нужна|хочу)(?: (?:мне|нам|еще|раз|одну|план|программу|пожалуйста|на|сегодня|нов|тестов|легк|коротк|силов|друг|обычн|полноценн|нормальн|тяжел|больш)"
        r"[а-я]*){0,4} тренировк[уаи]|"
        r"(?:тестов(?:ая|ую) )?тренировк[уа] для (?:теста|проверки)"
    ),
    "show_plan": (
        r"(?:дай|покажи|скинь|пришли|напиши)(?: (?:мне|пожалуйста|еще|раз|весь|сам))* "
        r"(?:список|списком|план|тренировку|упражнения)(?: (?:упражнений|тренировки|на сегодня))?"
        r"(?! (?:питани|сна|еды|на недел|на завтра|продукт|покуп)[а-я]*)|"
        r"какие (?:сегодня упражнения|упражнения сегодня)|список упражнений|что (?:мы )?(?:сегодня )?делаем(?: сегодня)?(?! (?:с|со|если|по)\b)"
    ),
    "gym_done": r"готово|закончил|потренировался|сделал тренировку|отзанимался",
    "gym_swap": r"заменить упражнение|замени|нет тренажера|занят тренажер",
    "no_energy": r"нет сил|сил нет|без сил|(?<!не )устал|(?<!не )разбит",
    "food_question": r"что (?:поесть|на ужин|съесть|на обед)|чем перекусить",
    "sleep_question": r"когда (?:лечь|спать)|во сколько спать|отбой",
    "wake_change": r"(?:встаю|подъем|проснусь) в",
    "pause": r"пауза|не пиши до|помолчи",
    "resume": r"продолжаем|снять паузу",
    "week_report": r"отчет за неделю|итоги недели|недельный отчет",
    "correct_last": r"исправь(?: последнее)?|ошибся",
    "export": r"выгрузи|экспорт",
    "delete_data": r"удали(?:ть)? (?:все )?(?:мои )?данные|удали(?:ть)? (?:весь )?журнал",
    "garmin_save": (
        r"(?:сохрани|занеси|закинь|добавь|отправь|запиши|загрузи|перенеси)(?:ть)?(?: [а-яa-z-]+){0,4} "
        r"(?:гармин|garmin|часы)"
    ),
    "charged": r"зарядил|синхронизировал|все заряжено",
    "help": r"помощь|что ты умеешь",
    "pain": (
        r"(?<!не )болит|(?<!без )(?<!нет )бол(?:ь|и)|(?<!без )(?<!нет )дискомфорт\w*|"
        r"колено (?:ноет|тянет|щелкает|беспокоит)|ноет колено|тянет колено"
    ),
}
_INTENT = re.compile(
    r"\b(?:" + "|".join(f"(?P<{key}>{pattern})" for key, pattern in _INTENT_PATTERNS.items()) + r")\b"
)


def detect_intents(text: str) -> list[str]:
    """Возвращает уникальные намерения в порядке упоминания."""
    return list(dict.fromkeys(m.lastgroup for m in _INTENT.finditer(_clean(text)) if m.lastgroup))
