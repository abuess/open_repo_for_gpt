"""Правки занятия обычными словами: «4 подхода», «добавь бицепс», «убери тягу», «тренировка на ноги».

`parse_edit` даёт список операций, `apply_ops` применяет их к занятию. Операции хранятся в плане
дня и повторяются, если план пересобран (пришли оценки, изменилось время). Просьба владельца
сильнее шаблона: сомнение бот высказывает одной фразой, отказывает только при дискомфорте.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.training import templates as TR

MAX_SETS, MAX_EXERCISES, MAX_REPS = 6, 10, 30
MANY_SETS = 24

# --- Словарь ---------------------------------------------------------------------------
# Порядок важен: точные названия раньше общих. Общее слово («тяга») даёт несколько вариантов.
_EXERCISES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (r"французск\w* жим\w*", ("french_press",)),
    (r"жим\w* ног\w*(?: в неполной амплитуде)?", ("leg_press_short",)),
    (r"жим\w* гантел\w* (?:сидя|вверх|стоя|на плеч\w*)", ("db_shoulder",)),
    (r"жим\w* (?:на )?плеч\w*|жим\w* вверх(?: в тренажер\w*)?|shoulder press", ("shoulder_press",)),
    (r"жим\w* гантел\w* (?:на|под) (?:наклон\w*|угл\w*)(?: скамье)?|наклонн\w* жим\w*", ("incline_db_press",)),
    (r"жим\w* гантел\w*(?: леж\w*)?", ("db_press",)),
    (r"жим\w* (?:от груди )?в тренажер\w*|chest press", ("chest_press",)),
    (r"жим\w* (?:штанг\w* )?леж\w*|жим\w* штанг\w*|bench press", ("bench_press",)),
    (r"жим(?:а|у|ом|ы|ов)?\b", ("chest_press", "bench_press", "db_press", "incline_db_press", "shoulder_press",
                                "db_shoulder", "leg_press_short", "french_press")),
    (r"бат+ерфл\w*|бабочк\w*|сведени\w*(?: рук)?(?: в (?:тренажер|кроссовер)\w*)?", ("butterfly",)),
    (r"тяг\w* (?:верхн|вертикальн)\w*(?: блок\w*)?|верхн\w* блок\w*|вертикальн\w* (?:тяг|блок)\w*",
     ("lat_pulldown",)),
    (r"тяг\w* (?:горизонтальн|нижн)\w*(?: блок\w*)?|горизонтальн\w* (?:тяг|блок)\w*|нижн\w* блок\w*", ("row",)),
    (r"станов\w*(?: тяг\w*)?|тяг\w* станов\w*|тяг\w* штанг\w* с пола", ("deadlift",)),
    (r"тяг\w* штанг\w*(?: в наклоне)?", ("barbell_row",)),
    (r"тяг\w* гантел\w*(?: в наклоне)?(?: с опорой)?", ("db_row",)),
    (r"тяг\w* в (?:рычажн\w* )?тренажер\w*|рычажн\w* тяг\w*", ("machine_row",)),
    (r"тяг\w* к лиц\w*|фейс ?пул\w*|face pull", ("face_pull",)),
    (r"румынск\w*(?: тяг\w*)?|мертв\w* тяг\w*", ("romanian_deadlift",)),
    (r"тяг(?:а|у|и|ой|е|ам|ами)?\b",
     ("row", "lat_pulldown", "barbell_row", "db_row", "machine_row", "deadlift", "face_pull", "romanian_deadlift")),
    (r"сгибани\w* ног леж\w*", ("lying_curl",)),
    (r"сгибани\w* ног(?: сидя)?", ("leg_curl",)),
    (r"разгибани\w* ног", ("leg_extension",)),
    (r"(?:сгибани\w* рук )?«?молот(?:ок|ки|ка|ков)\b»?|молотков\w*", ("hammer_curl",)),
    (r"(?:бицепс\w*|сгибани\w* рук|подъем\w* на бицепс) (?:со )?штанг\w*", ("barbell_curl",)),
    (r"(?:бицепс\w*|сгибани\w* рук|подъем\w* на бицепс) (?:с )?гантел\w*", ("db_curl",)),
    (r"сгибани\w* рук|подъем\w* на бицепс", ("barbell_curl", "db_curl", "hammer_curl")),
    (r"разгибани\w* рук(?: на блок\w*)?|разгибани\w* на трицепс|трицепс\w* на блок\w*", ("triceps_pressdown",)),
    (r"(?:мах\w*|разведени\w*|подъем\w*) (?:с )?(?:гантел\w* )?в сторон\w*|разведени\w* гантел\w*|махи\b",
     ("lateral_raise",)),
    (r"ягодичн\w* мост\w* со штанг\w*|хип ?тр[аэ]ст\w*|hip thrust", ("hip_thrust",)),
    (r"(?:ягодичн\w* )?мост(?:ик)?(?:а|у|ом)?\b", ("glute_bridge",)),
    (r"гиперэкстензи\w*", ("hyperextension",)),
    (r"подъем\w* на носк\w*|икр(?:ы|а|ам|ами)?\b|икроножн\w*", ("calf_raise",)),
    (r"присед\w*", ("squat",)),
    (r"выпад(?:ы|ов|ами|а)?\b", ("lunge",)),
    (r"планк\w*", ("plank",)),
    (r"«?мертв\w* жук\w*»?|dead ?bug", ("dead_bug",)),
    (r"скручивани\w*(?: на блоке)?", ("cable_crunch",)),
    (r"отжимани\w*(?: от скамьи)?", ("pushup",)),
    (r"подтягивани\w*(?: в гравитроне)?|гравитрон\w*", ("assisted_pullup",)),
)
# Узнаём, но в каталоге их нет: похожим не подменяем, для вчерашней нагрузки знаем мышцы.
_UNKNOWN: tuple[tuple[str, tuple[str, ...]], ...] = (
    (r"подъем\w* (?:ног|колен)\w*(?: в висе)?", ("core",)),
    (r"разводк\w*(?: гантел\w*)?(?: леж\w*)?|пуловер\w*", ("chest",)),
    (r"тяг\w* (?:штанг\w* )?к подбородк\w*", ("shoulders",)),
)
UPPER = ("chest", "back", "shoulders", "biceps", "triceps")
_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (r"груд(?:ь|и|ью|ные|ных)\b", ("chest",)),
    (r"спин(?:а|у|ы|е|ой)\b|широчайш\w*", ("back",)),
    (r"плеч(?:и|о|а|ей|ам|ами)\b|дельт\w*", ("shoulders",)),
    (r"бицепс\w*|бицух\w*", ("biceps",)),
    (r"трицепс\w*", ("triceps",)),
    (r"руки\b|рук\b", ("biceps", "triceps")),
    (r"ног(?:и|а|у|ам|ами)?\b|низ(?: тела)?\b|ягодиц\w*|бедр\w*", ("legs",)),
    (r"пресс(?:а|у|ом)?\b|кор(?:а|у)?\b|корпус\w*|живот\w*", ("core",)),
    (r"верх(?:а|у|ом)?(?: тела)?\b", UPPER),
)
GROUP_NAMES = {"chest": "грудь", "back": "спину", "shoulders": "плечи", "biceps": "бицепс", "triceps": "трицепс",
               "legs": "ноги", "core": "корпус"}  # винительный падеж: «нагрузка на …»
_REF = re.compile(r"(?<!\w)(?:" + "|".join(
    [f"(?P<u{i}>{p})" for i, (p, _) in enumerate(_UNKNOWN)]
    + [f"(?P<e{i}>{p})" for i, (p, _) in enumerate(_EXERCISES)]
    + [f"(?P<g{i}>{p})" for i, (p, _) in enumerate(_GROUPS)]) + ")")


@dataclass(frozen=True)
class Ref:
    text: str
    keys: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()  # мышцы упражнения, которого нет в каталоге


def clean(text: str) -> str:
    return " ".join((text or "").lower().replace("ё", "е").split())


def find_refs(text: str) -> list[Ref]:
    out = []
    for m in _REF.finditer(clean(text)):
        name = m.lastgroup or "e0"
        i = int(name[1:])
        if name[0] == "u":
            out.append(Ref(m[0], unknown=_UNKNOWN[i][1]))
            continue
        out.append(Ref(m[0], keys=_EXERCISES[i][1]) if name[0] == "e" else Ref(m[0], groups=_GROUPS[i][1]))
    return out


def group_of(key: str) -> str:
    return TR.CATALOG[key].groups[0]


def groups_in(text: str) -> set[str]:
    """Группы мышц, о которых говорит текст: по названиям мышц и упражнений."""
    out: set[str] = set()
    for r in find_refs(text):
        out.update(r.groups or r.unknown or TR.CATALOG[r.keys[0]].groups)
    return out


# --- Вчерашняя тренировка из переписки ---------------------------------------------------
_TRAINED = re.compile(r"(?<!не )\b(?:по)?(?:тренил\w*|тренировал\w*|качал\w*|занимал\w*|жал|делал\w*|"
                      r"была? (?:тренировк\w*|в зале)|ходил\w* в зал)\b")
_GYM_TALK = re.compile(r"\bэт(?:о|у|и|от)\b|\b(?:по)?(?:тренил|тренировал|качал)\w*|\bзал\w*|\bтренировк\w*")
_TODAY = re.compile(r"\b(?:сегодня|давай|хочу|напиши|составь|сделай|добавь|убери)\b")


def told_yesterday(text: str) -> bool:
    t = clean(text)
    return re.search(r"\bвчера\b", t) is not None and _TRAINED.search(t) is not None


_PAST_GYM = re.compile(r"\b(?:вчера|вчерашн\w*|(?:прошл|предыдущ|последн)\w* (?:раз|тренировк)\w*)\b")
_NO_GYM = re.compile(r"\bне (?:по)?(?:тренил|тренировал|качал)\w*|\bне (?:занимал|ходил)\w*(?=$| в зал| на трен)|\b(?:это )?(?:фейк|выдумк|выдуман)\w*")
_GYM_ABSENT = re.compile(r"\bне было(?=$| (?:(?:вчера|никак\w*) )*(?:тренировк|зал))")


def denies_yesterday(text: str) -> bool:
    """«Прошлой тренировки не было», «вчера не тренировался», «вчерашняя тренировка — фейк»."""
    for raw in re.split(r"[.,;!?\n]", (text or "").lower()):
        part = clean(raw)
        if _PAST_GYM.search(part) and "недел" not in part and (
                _NO_GYM.search(part) or (_GYM_ABSENT.search(part) and re.search(r"тренировк|\bзал", part))):
            return True
    return False


def _yesterday_part(text: str) -> str:
    """Только фразы про вчера: «вчера грудь, сегодня хочу ноги» не должно дать ноги."""
    out, on = [], False
    for part in re.split(r"[.,;!?\n]", (text or "").lower()):
        if re.search(r"\bвчера\b", part):
            on = True
        elif _TODAY.search(part):
            on = False
        if on:
            out.append(part)
    return " , ".join(out)


def yesterday_groups(turns: list[tuple[str, str, int]]) -> set[str]:
    """Что владелец рассказал о вчерашней тренировке. turns: (роль, текст, сдвиг дня: 0 — сегодня).
    «Это тренил вчера» относится к предыдущему фото или сообщению со списком упражнений."""
    out: set[str] = set()
    for i, (role, text, day) in enumerate(turns):
        if role == "user" and day == 0 and denies_yesterday(text):
            out = set()  # всё рассказанное раньше отменяется
            continue
        if role != "user" or day != 0 or not told_yesterday(text):
            continue
        found = groups_in(_yesterday_part(text))
        for j in range(i, max(-1, i - 6), -1):
            if found or not _GYM_TALK.search(clean(text)):
                break
            r2, t2, _ = turns[j]
            if r2 != "user":
                continue
            if t2.startswith("[фото]") and j + 1 < len(turns) and turns[j + 1][0] == "coach":
                found = groups_in(turns[j + 1][1])
            elif j != i and len(groups_in(t2)) >= 2:
                found = groups_in(t2)
        out |= found
    return out


# --- Разбор правок ----------------------------------------------------------------------
_NUMS = {"один": 1, "одно": 1, "одну": 1, "два": 2, "две": 2, "пару": 2, "пара": 2, "три": 3, "четыре": 4,
         "пять": 5, "шесть": 6, "семь": 7, "восемь": 8}
_N = r"(?:\d{1,2}|" + "|".join(_NUMS) + r")"
_ADD = re.compile(r"(?<!не )\b(?:добав\w*|включи\w*|вставь\w*|допиши\w*)\b|\bплюс\b")
_MORE = re.compile(r"\bеще\b|\bбольше\b")
_RM = re.compile(r"(?<!не )\b(?:убер\w*|убра\w*|удали\w*|исключи\w*|выкин\w*|выбрось\w*)\b|\bбез\b|"
                 r"\bне (?:хочу|надо|буду)\b|\bменьше\b")
_SWAP = re.compile(r"(?<!не )\b(?:замени\w*|поменя\w*|вместо)\b")
_FOCUS_MAKE = re.compile(r"\bтренировк\w*")
_FOCUS = re.compile(r"\b(?:хочу|давай|сделаем|качаем|тренируем|прокачаем)\b|\bдень (?:ног|груди|спины|рук|плеч)\b")
_SETS = re.compile(rf"\b(?P<a>{_N})(?:-?х|-?ех)? (?:рабочих )?подход\w*|\bподход\w* (?:по |до )?(?P<b>{_N})\b")
_ONE_SET = re.compile(r"\bподход(?:у|ов|а)?\b")
_REPS = re.compile(r"\b(?P<a>\d{1,2})(?:\s*[-–—]\s*(?P<b>\d{1,2}))? (?:повтор\w*|раз(?:а)?\b)")
_REST = re.compile(r"\bотдых(?:а|ом|ать|аем)?\b(?: между подходами)?(?: по| до)? "
                   r"(?P<n>\d{1,3}(?:[.,]5)?|полторы|полминуты|минут[ау]|" + "|".join(_NUMS)
                   + r")\b(?: (?P<u>сек\w*|мин\w*|с\b))?")
_RIR = re.compile(rf"\bзапас\w* (?:в )?(?P<a>{_N})\b(?: повтор\w*)?|\b(?P<b>{_N})(?: повтор\w*)? в запасе")
_COUNT = re.compile(rf"\b(?:(?P<n>{_N}|несколько) )?(?:\w+ )?упражнени(?:е|я|й)\b")
_HARDER = re.compile(r"\b(?:по)?(?:тяжелее|жестче|интенсивнее|сложнее)\b")
_EASIER = re.compile(r"\b(?:по)?(?:легче|проще|мягче)\b")
_DONE = re.compile(r"\b(?:с|вы|про)делал\w*\b|\b(?:выполнил|закончил|получилось|осилил|успел)\w*\b")
_PAIN = re.compile(r"\bбол(?:ит|ят|ел|ь\b|и\b|ью\b|ез)\w*|\bно(?:ет|ют)\b|\bтян(?:ет|ут)\b|\bзабит\w*|\bустал\w*|\bне держ\w*")
_ASKING = re.compile(r"\b(?:почему|зачем|сколько|стоит ли|нужно ли|можно ли|не много|не мало|а если)\b|"
                     r"^(?:а )?(?:что|как|какие|какой|какая|когда)\b")
_WISH = re.compile(r"\b(?:давай|сделай|сделаем|хочу|можно|надо|нужно|поставь|пусть)\b")
_RESET = re.compile(r"\bверни\b|\bкак было\b|\bзаново\b|\bс нуля\b")
_OTHER = re.compile(r"\b(?:друг(?:ую|ие|ой)|нов(?:ую|ый)|ин(?:ую|ые)) (?:тренировк\w*|упражнени\w*|план|вариант)")
_HINT = re.compile(r"\b(?:бурпи|кранч|рывок|толчок|тяг|жим|сгиб|разгиб|подъем|мах|кроссовер|тренаж|штанг|гантел|кардио|бег|"
                   r"велосипед|дорожк|эллипс)\w*")
_VERBS = {"add": "добавь", "rm": "убери", "swap": "замени"}
_SPLIT = re.compile(r"[,;.!?\n]+|\bи\b|\bа\b|\bно\b")


@dataclass
class Parsed:
    ops: list[dict[str, Any]] = field(default_factory=list)
    unclear: list[str] = field(default_factory=list)  # просьба понятна, а упражнение — нет
    level: str | None = None  # normal | light: «обычную тренировку», «лёгкую тренировку»
    text: str = ""  # фраза без отдыха и запаса: только в ней ищем «есть 90 минут»


def _num(s: str | None) -> int:
    s = s or ""
    return int(s) if s.isdigit() else _NUMS.get(s, 3 if s == "несколько" else 1)


def _rest_seconds(m: re.Match[str]) -> int:
    n, unit = m["n"], m["u"] or ""
    if n == "полторы":
        sec = 90.0
    elif n == "полминуты":
        sec = 30.0
    elif n.startswith("минут"):
        sec = 60.0
    else:
        v = float(n.replace(",", ".")) if n[0].isdigit() else float(_num(n))
        sec = v * 60 if unit.startswith("мин") or (not unit and v <= 5) else v
    return int(max(sec, 20))


def _want(verb: str, seg: str) -> str:
    """Кусок фразы вместе с глаголом: «добавь бицепс и становую» → «добавь становую»."""
    rx = {"add": _ADD, "rm": _RM, "swap": _SWAP}[verb]
    return seg if rx.search(seg) else f"{_VERBS[verb]} {seg}"


def parse_edit(text: str, *, making: bool = False) -> Parsed:
    """making — это просьба составить тренировку: «на ноги» тогда задаёт её состав."""
    low = (text or "").lower().replace("ё", "е")
    out = Parsed(text=text or "")
    if _DONE.search(low):
        return out  # это отчёт о сделанном, а не просьба
    asks = clean(low)
    if not making and (_ASKING.search(asks) or ("?" in low and not any(
            rx.search(asks) for rx in (_ADD, _RM, _SWAP, _WISH)))):
        return out  # вопрос о плане — не команда его менять
    ops = out.ops
    if _RESET.search(low) and (making or re.search(r"план|трениров|как было", low)):
        ops.append({"op": "reset"})
    elif _OTHER.search(low):
        ops.append({"op": "other"})

    def take(rx: re.Pattern[str], to_op: Callable[[re.Match[str]], dict[str, Any]]) -> None:
        nonlocal low
        m = rx.search(low)
        if m and not (rx is _REST and _rest_seconds(m) > 300):  # «отдых 30 минут» — не про паузы
            ops.append(to_op(m))
            low = low[:m.start()] + " , " + low[m.end():]
            out.text = low

    take(_REST, lambda m: {"op": "rest", "v": _rest_seconds(m)})
    take(_RIR, lambda m: {"op": "rir", "v": min(_num(m["a"] or m["b"]), 6)})
    if re.search(r"(?<!не )\bдо отказа\b", low):
        ops.append({"op": "rir", "v": 0})

    verb = ""
    last: Ref | None = None
    for raw in _SPLIT.split(low):
        seg = clean(raw)
        if not seg:
            continue
        if _PAIN.search(seg) or re.search(r"\b(?:поза)?вчера\b", seg):
            verb = ""
            continue
        if _SWAP.search(seg):
            verb = "swap"
        elif _ADD.search(seg):
            verb = "add"
        elif _RM.search(seg):
            verb = "rm"
        elif _MORE.search(seg):
            verb = "add"
        elif _FOCUS.search(seg) or (making and _FOCUS_MAKE.search(seg)):
            verb = "focus"
        refs = find_refs(seg[seg.index("без "):] if verb == "rm" and re.search(r"\bбез ", seg) else seg)
        if any(r.unknown for r in refs):
            if verb in _VERBS:
                out.unclear.append(seg if verb == "swap" else _want(verb, seg))
            verb = "" if verb == "swap" else verb
            continue

        if verb == "swap":
            if len(refs) >= 2:
                ops.append({"op": "swap", "from": list(refs[0].keys), "from_g": list(refs[0].groups),
                            "to": list(refs[1].keys), "to_g": list(refs[1].groups)})
            elif refs and re.search(r"\bна\b", seg):
                out.unclear.append(seg)  # на что менять — не разобрали
            elif refs:
                ops.append({"op": "swap", "from": list(refs[0].keys), "from_g": list(refs[0].groups),
                            "to": [], "to_g": []})
            elif _HINT.search(seg):
                out.unclear.append(seg)
            verb = ""
            continue

        used = False
        sets, reps, count = _SETS.search(seg), _REPS.search(seg), _COUNT.search(seg)
        everywhere = re.search(r"\bпо\b|\bвезде\b|\bвсе", seg) is not None
        into = re.search(r"подход\w* (?:в|к|на|для) ", seg) is not None
        target = refs[0] if len(refs) == 1 else None
        if not refs and last is not None and not everywhere:
            target = last  # «добавь бицепс, 3 подхода»
        scope: dict[str, Any] = {}
        if target is not None:
            scope = {"keys": list(target.keys), "groups": list(target.groups)}

        if verb in ("add", "rm") and refs and not into:
            for r in refs:
                n = _num(count["n"]) if count and count["n"] and r.groups else 1
                ops.append({"op": verb, "keys": list(r.keys), "groups": list(r.groups), "n": n, "word": r.text})
            last, used = refs[-1], True
        elif verb == "focus" and refs and all(r.groups for r in refs) and not sets:
            fo = next((o for o in ops if o["op"] == "focus"), None)
            if fo is None:
                fo = {"op": "focus", "groups": []}
                ops.insert(0, fo)
            fo["groups"] += [g for r in refs for g in r.groups if g not in fo["groups"]]
            used = True

        if sets:
            n = _num(sets["a"] or sets["b"])
            if verb == "rm" and not refs:
                ops.append({"op": "dsets", "n": -n})
            elif verb == "add" and n <= 2 and (into or (not everywhere and not used and target is None)):
                ops.append({"op": "dsets", "n": n, **scope})
            else:
                ops.append({"op": "sets", "n": n, **scope})
            used = True
        elif verb in ("add", "rm") and not used and not reps and _ONE_SET.search(seg):
            ops.append({"op": "dsets", "n": 1 if verb == "add" else -1, **(scope if into else {})})
            used = True
        if reps:
            a, b = int(reps["a"]), int(reps["b"] or 0)
            if 1 <= max(a, b) <= MAX_REPS and a >= 1 and (not b or a < b) and "еще раз" not in seg:
                ops.append({"op": "reps", "v": f"{a}–{b}" if b else str(a), **scope})
                used = True
        if not used and not refs and count:
            if verb in ("add", "rm"):
                if _HINT.search(seg):
                    out.unclear.append(_want(verb, seg))
                else:
                    ops.append({"op": "more" if verb == "add" else "fewer", "n": _num(count["n"])})
                used = True
            elif count["n"] and not verb and "?" not in text:
                ops.append({"op": "count", "n": _num(count["n"])})
                used = True
        if not used and verb in ("add", "rm") and _HINT.search(seg):
            out.unclear.append(_want(verb, seg))
    if making or _WISH.search(low) or len(asks.split()) <= 2:  # «стало легче» — самочувствие, а не просьба
        if _HARDER.search(low):
            ops.append({"op": "harder"})
        elif _EASIER.search(low):
            ops.append({"op": "easier"})
    if making and re.search(r"\bлегк\w* (?:\w+ )?тренировк", low):
        out.level = "light"
    elif making and re.search(r"\b(?:обычн|полноценн|нормальн|тяжел|больш)\w* (?:\w+ )?тренировк", low):
        out.level = "normal"
    return out


# --- Применение ------------------------------------------------------------------------
@dataclass
class Limits:
    restrictions: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    recent: set[str] = field(default_factory=set)
    pain: bool = False


@dataclass
class Outcome:
    session: dict[str, Any]
    ops: list[dict[str, Any]] = field(default_factory=list)  # что сработало: это хранится в плане
    ask_force: list[tuple[str, str]] = field(default_factory=list)  # исключено в профиле: (что, вместо чего)
    ask_remove: list[str] = field(default_factory=list)  # «убери тягу», а тяг несколько
    notes: list[str] = field(default_factory=list)


def _set_per(s: dict[str, Any], key: str, name: str, value: Any) -> None:
    per = {k: dict(v) for k, v in (s.get("per") or {}).items()}
    per.setdefault(key, {})[name] = value
    s["per"] = per


def sets_of(s: dict[str, Any], key: str) -> int:
    return int(((s.get("per") or {}).get(key) or {}).get("sets") or s.get("sets", 2))


def total_sets(s: dict[str, Any]) -> int:
    return sum(sets_of(s, k) for k in s.get("exercises", []))


def estimate_minutes(s: dict[str, Any]) -> int:
    return round(5 + total_sets(s) * (int(s.get("rest_s", 90)) + 40) / 60)


def _grows(op: dict[str, Any], s: dict[str, Any]) -> bool:
    kind, now = op["op"], int(s.get("sets", 2))
    return (kind in ("add", "more", "harder")
            or (kind == "count" and op["n"] > len(s.get("exercises", [])))
            or (kind == "dsets" and op["n"] > 0)
            or (kind == "sets" and op["n"] > now)
            or (kind == "effort" and op["sets"] > now)
            or (kind == "rir" and op["v"] < int(s.get("rir", 3))))


def apply_ops(session: dict[str, Any], ops: list[dict[str, Any]], lim: Limits) -> Outcome:
    s = {**session, "exercises": list(session.get("exercises", []))}
    out = Outcome(s)
    exs: list[str] = s["exercises"]
    banned = TR.excluded_keys(lim.excluded)

    def cap(n: int) -> int:
        if n > MAX_SETS:
            out.notes.append(f"Больше {MAX_SETS} подходов на упражнение не ставлю.")
        return min(max(n, 1), MAX_SETS)

    def insert(key: str) -> None:
        if key in exs or key not in TR.CATALOG:
            return
        if len(exs) >= MAX_EXERCISES:
            out.notes.append(f"Больше {MAX_EXERCISES} упражнений за раз не ставлю.")
        else:
            exs.append(key)
            out.ops.append({"op": "add", "keys": [key], "groups": [], "force": True})

    def choose(keys: list[str], groups: list[str]) -> str | None:
        """Первое подходящее из названного: без исключённых и без нагрузки на колено."""
        pool = keys or [k for g in groups for k in TR.POOL[g]]
        return next((k for k in pool if k not in exs and TR.allowed(TR.CATALOG[k], lim.restrictions, banned)), None)

    def named(op: dict[str, Any], keys: str = "keys", groups: str = "groups") -> list[str]:
        return [k for k in exs if k in (op.get(keys) or []) or group_of(k) in (op.get(groups) or [])]

    for op in ops:
        kind = op["op"]
        before = (list(exs), {k: v for k, v in s.items() if k != "exercises"})
        keep_op: dict[str, Any] | None = op
        if lim.pain and _grows(op, s):
            out.notes.append("Сегодня есть дискомфорт, поэтому нагрузку не увеличиваю.")
            continue
        if kind == "add":
            keep_op = None  # записывает insert
            keys, groups = list(op.get("keys") or []), list(op.get("groups") or [])
            word = op.get("word") or "этого"
            if len(keys) == 1:
                k = keys[0]
                if k in exs:
                    out.notes.append(f"{TR.CATALOG[k].name.capitalize()} уже в плане.")
                elif k in banned and not op.get("force"):
                    out.ask_force.append((k, ""))
                else:
                    insert(k)
            else:
                for gs in ([[g] for g in groups] or [[]]):
                    for _ in range(max(1, int(op.get("n") or 1))):
                        k = choose(keys, gs)
                        if k is None:
                            out.notes.append(f"Для «{word}» больше нечего добавить: остальное исключено или уже в плане.")
                            break
                        insert(k)
        elif kind == "rm":
            hit = named(op)
            if not hit:
                out.notes.append("Этого в плане и так нет.")
            elif len(hit) > 1 and op.get("keys"):
                out.ask_remove += hit
            elif len(hit) == len(exs):
                out.notes.append("Тогда ничего не останется. Если сегодня без зала, напиши «не иду в зал».")
            else:
                exs[:] = [k for k in exs if k not in hit]
                if op.get("keys"):
                    keep_op = {"op": "rm", "keys": hit, "groups": []}
        elif kind == "swap":
            src = next(iter(named(op, "from", "from_g")), None)
            to, to_g = list(op.get("to") or []), list(op.get("to_g") or [])
            if src is None:
                out.notes.append("Того, что нужно заменить, в плане нет.")
            elif len(to) == 1 and to[0] in banned and not op.get("force"):
                out.ask_force.append((to[0], src))
            elif len(to) == 1 and to[0] in exs:
                out.notes.append(f"{TR.CATALOG[to[0]].name.capitalize()} уже в плане.")
            else:
                if len(to) == 1:
                    dst: str | None = to[0]
                elif to or to_g:
                    dst = choose(to, to_g)
                else:
                    alt = TR.swap_for(src, lim.restrictions, set(exs), lim.excluded)
                    dst = alt.key if alt else None
                if dst is None or (lim.pain and TR.CATALOG[dst].knee_load):
                    out.notes.append(f"Подходящей замены для «{TR.CATALOG[src].name}» не нашёл.")
                else:
                    exs[exs.index(src)] = dst
                    keep_op = {"op": "swap", "from": [src], "to": [dst], "force": True}
        elif kind == "more":
            keep_op = None
            for k in TR.pick_more(exs, int(op["n"]), lim.restrictions, lim.excluded, lim.recent):
                insert(k)
        elif kind == "fewer":
            exs[:] = exs[:max(1, len(exs) - int(op["n"]))]
        elif kind == "count":
            n = min(max(int(op["n"]), 1), MAX_EXERCISES)
            exs[:] = exs[:n] if n < len(exs) else exs + TR.pick_more(
                exs, n - len(exs), lim.restrictions, lim.excluded, lim.recent)
        elif kind == "focus":
            groups = [g for g in op["groups"] if g in TR.POOL]
            size = min(max(len(exs), 3), 6)
            keep = [k for k in exs if group_of(k) in groups]
            pools = {g: [k for k in TR.POOL[g] if k not in keep
                         and TR.allowed(TR.CATALOG[k], lim.restrictions, banned)][:4] for g in groups}
            while len(keep) < size and any(pools.values()):
                g = min((g for g in groups if pools[g]), key=lambda g: sum(group_of(k) == g for k in keep))
                keep.append(pools[g].pop(0))
            if keep:
                exs[:] = keep
        elif kind == "other":
            for i, k in enumerate(list(exs)):
                if alt := TR.swap_for(k, lim.restrictions, set(exs), lim.excluded):
                    exs[i] = alt.key
        elif kind in ("sets", "dsets", "reps"):
            scoped = bool(op.get("keys") or op.get("groups"))
            keys = named(op)
            if op.get("groups"):
                keys = keys[-1:]  # «добавь бицепс, 3 подхода» — про только что добавленное
            if scoped and not keys:
                out.notes.append("Такого упражнения в плане нет.")
            elif kind == "reps" and scoped:
                keep_op = {**op, "keys": keys, "groups": []}
                for k in keys:
                    _set_per(s, k, "reps", op["v"])
            elif kind == "reps":
                s["reps"] = op["v"]
            elif scoped:
                n = cap(op["n"] if kind == "sets" else sets_of(s, keys[0]) + op["n"])
                keep_op = {"op": "sets", "n": n, "keys": keys, "groups": []}
                for k in keys:
                    _set_per(s, k, "sets", n)
            else:
                s["sets"] = cap(op["n"] if kind == "sets" else int(s.get("sets", 2)) + op["n"])
                keep_op = {"op": "sets", "n": s["sets"]}
                if s.get("per"):  # общее «по 4 подхода» отменяет прежние частные числа
                    s["per"] = {k: {a: b for a, b in v.items() if a != "sets"} for k, v in s["per"].items()}
        elif kind == "rest":
            s["rest_s"] = op["v"]
        elif kind == "rir":
            s["rir"] = op["v"]
        elif kind in ("harder", "easier"):
            step = 1 if kind == "harder" else -1
            s["sets"] = cap(int(s.get("sets", 2)) + step)
            s["rir"] = min(max(int(s.get("rir", 3)) - step, 1), 5)
            keep_op = {"op": "effort", "sets": s["sets"], "rir": s["rir"]}
        elif kind == "effort":
            s["sets"], s["rir"] = op["sets"], op["rir"]
        if before != (exs, {k: v for k, v in s.items() if k != "exercises"}):
            if keep_op is not None:
                out.ops.append(keep_op)
    per = {k: v for k, v in (s.get("per") or {}).items() if k in exs and v}
    s.pop("per", None)
    if per:
        s["per"] = per
    out.notes = list(dict.fromkeys(out.notes))
    return out


# --- Тексты ----------------------------------------------------------------------------
def _join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " и " + names[-1]


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def describe_change(a: dict[str, Any], b: dict[str, Any]) -> str:
    """Что изменилось в занятии — одной фразой."""
    x, y = a.get("exercises", []), b.get("exercises", [])
    name = {k: TR.CATALOG[k].name for k in [*x, *y] if k in TR.CATALOG}
    parts = []
    if added := [name[k] for k in y if k not in x]:
        parts.append("добавил: " + _join(added))
    if gone := [name[k] for k in x if k not in y]:
        parts.append("убрал: " + _join(gone))
    if a.get("sets") != b.get("sets"):
        parts.append(f"подходов теперь по {b['sets']}")
    for k, v in (b.get("per") or {}).items():
        if v != (a.get("per") or {}).get(k):
            bits = [f"{v['sets']} {plural(v['sets'], 'подход', 'подхода', 'подходов')}"] if v.get("sets") else []
            bits += [f"по {v['reps']} повторов"] if v.get("reps") else []
            parts.append(f"{name.get(k, k)} — {' '.join(bits)}")
    if a.get("reps") != b.get("reps"):
        parts.append(f"повторов {b['reps']}")
    if a.get("rest_s") != b.get("rest_s"):
        parts.append(f"отдых {b['rest_s']} секунд")
    if a.get("rir") != b.get("rir"):
        parts.append("работа до отказа" if b["rir"] == 0 else f"повторов в запасе {b['rir']}")
    text = "; ".join(parts)
    return text[:1].upper() + text[1:] + "." if text else ""


def focus_line(ops: list[dict[str, Any]], session: dict[str, Any]) -> str:
    """Начало ответа на новую тренировку: «Тренировка на ноги.»"""
    groups = next((o["groups"] for o in ops if o["op"] == "focus"), [])
    if not any(group_of(k) in groups for k in session.get("exercises", []) if k in TR.CATALOG):
        return ""
    names = [GROUP_NAMES[g] for g in groups if g in GROUP_NAMES]
    for whole, name in ((UPPER, "верх тела"), (("biceps", "triceps"), "руки")):
        if set(whole) <= set(groups):
            names = [name] + [GROUP_NAMES[g] for g in groups if g not in whole]
            break
    return f"Тренировка на {_join(names)}."


def doubt(a: dict[str, Any], b: dict[str, Any], lim: Limits, minutes: int | None) -> str:
    """Одно сомнение, самое важное. Решение остаётся за владельцем."""
    added = [k for k in b.get("exercises", []) if k not in a.get("exercises", [])]
    knee = [k for k in added if TR.CATALOG[k].knee_load]
    knee = [k for k in knee if not TR.allowed(TR.CATALOG[k], lim.restrictions, TR.excluded_keys(lim.excluded))]
    if knee and TR.knee_limited(lim.restrictions):
        return (f"{TR.CATALOG[knee[0]].name.capitalize()} — нагрузка на колено: начни с лёгкого веса "
                "и остановись при дискомфорте.")
    if tired := [g for k in added for g in TR.CATALOG[k].groups if g in lim.recent]:
        return f"Вчера уже была нагрузка на {GROUP_NAMES[tired[0]]}, здесь веса бери полегче."
    need, total = estimate_minutes(b), total_sets(b)
    more = total > total_sets(a)
    if minutes and need > minutes + 10 and need > estimate_minutes(a):
        return f"Это примерно {need} минут, а есть {minutes}. Не успеешь — пропусти последнее упражнение."
    if more and total > MANY_SETS:
        return f"Всего {total} {plural(total, 'подход', 'подхода', 'подходов')}, это много. Устанешь — последние пропусти."
    return ""


def recent_line(groups: set[str], exercises: list[str]) -> str:
    """Как учтена вчерашняя тренировка. Если те же мышцы остались в занятии, так и говорим."""
    names = [name for g, name in GROUP_NAMES.items() if g in groups]
    if not names:
        return ""
    head = f"Вчера была нагрузка на {_join(names)}"
    if not any(groups.intersection(TR.CATALOG[k].groups) for k in exercises if k in TR.CATALOG):
        return head + ", поэтому сегодня другие мышцы."
    return head + ": на эти мышцы бери веса полегче."


# --- Помощь модели ---------------------------------------------------------------------
def ops_from_action(a: dict[str, Any]) -> list[dict[str, Any]]:
    """Просьба о тренировке, разобранная моделью в разговоре, → операции. Незнакомое отбрасываем."""
    def many(name: str, known: Any) -> list[str]:
        v = a.get(name)
        return list(dict.fromkeys(x for x in v if isinstance(x, str) and x in known))[:MAX_EXERCISES] \
            if isinstance(v, list) else []

    def number(name: str, low: int, high: int) -> int | None:
        v = a.get(name)
        ok = isinstance(v, (int, float)) and not isinstance(v, bool) and low <= v <= high
        return int(v) if ok else None

    ops: list[dict[str, Any]] = []
    if groups := many("focus", TR.POOL):
        ops.append({"op": "focus", "groups": groups})
    for kind, name in (("rm", "remove"), ("add", "add")):
        ops += [{"op": kind, "keys": [k], "groups": [], "word": TR.CATALOG[k].name} for k in many(name, TR.CATALOG)]
    if n := number("exercises_count", 1, MAX_EXERCISES):
        ops.append({"op": "count", "n": n})
    if n := number("sets", 1, MAX_SETS):
        ops.append({"op": "sets", "n": n})
    m = re.fullmatch(r"(\d{1,2})(?:\s*[-–—]\s*(\d{1,2}))?", str(a.get("reps") or "").strip())
    if m and 1 <= int(m[1]) <= MAX_REPS and (not m[2] or int(m[1]) < int(m[2]) <= MAX_REPS):
        ops.append({"op": "reps", "v": f"{int(m[1])}–{int(m[2])}" if m[2] else str(int(m[1]))})
    if n := number("rest_s", 20, 300):
        ops.append({"op": "rest", "v": n})
    return ops


def extract_schema() -> dict[str, Any]:
    keys = {"type": "array", "items": {"type": "string", "enum": sorted(TR.CATALOG)}}
    return {
        "type": "object",
        "properties": {
            "add": {**keys, "description": "Ключи упражнений, которые просят добавить. Если названа не техника, а мышца или "
                                          "назначение («для поясницы»), выбери одно самое подходящее из каталога."},
            "remove": {**keys, "description": "Ключи упражнений из текущего плана, которые просят убрать."},
            "not_found": {"type": "array", "items": {"type": "string"},
                          "description": "Конкретные упражнения, которых нет в каталоге. Не подменяй их похожими."},
        },
        "required": ["add", "remove", "not_found"],
        "additionalProperties": False,
    }


def ops_from_model(data: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Ответ модели → операции. Доверяем только ключам каталога."""
    def known(v: Any) -> list[str]:
        return list(dict.fromkeys(k for k in v if isinstance(k, str) and k in TR.CATALOG))[:5] if isinstance(v, list) else []

    ops: list[dict[str, Any]] = []
    for kind, field_ in (("rm", "remove"), ("add", "add")):
        ops += [{"op": kind, "keys": [k], "groups": [], "word": TR.CATALOG[k].name} for k in known(data.get(field_))]
    nf = data.get("not_found")
    return ops, [str(x)[:40] for x in nf[:3]] if isinstance(nf, list) else []
