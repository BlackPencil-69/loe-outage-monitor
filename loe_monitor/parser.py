"""Парсинг rawHtml графіка, визначення дати та розбір відповіді API меню."""
from __future__ import annotations

import re
from datetime import date

from bs4 import BeautifulSoup

from .constants import DEFAULT_API_BASE
from .intervals import fmt_minutes, group_sort_key, merge_intervals, parse_hhmm

_BLOCK_END_RE = re.compile(r"</(?:p|div|li|tr|h[1-6]|ul|ol|table|section)\s*>|<br\s*/?>", re.I)

_GROUP_TAIL = r"(?:\s*(?:,|;|/|та|і|й)\s*\d\s*[.,]\s*\d(?!\d))*"
_GROUP_KEYWORD_RE = re.compile(
    r"(?:груп|(?:під)?черг)[а-яіїєґ']*\s*№?\s*(\d\s*[.,]\s*\d(?!\d)" + _GROUP_TAIL + ")",
    re.I,
)
_GROUP_BARE_RE = re.compile(r"^\s*(\d\s*[.,]\s*\d(?!\d)" + _GROUP_TAIL + ")")
_GROUP_NUM_RE = re.compile(r"(\d)\s*[.,]\s*(\d)")
# Час: `08:00` (двокрапка, будь-які хвилини) або `08.00` / `12.30` (крапка — лише :00 і :30).
# Обмеження для крапки захищає від дат (`17.10 - 18.10`) і груп (`1.1 - 1.2`): місяць не
# може бути 00 чи 30, а номер підгрупи — двоцифровим. Захисні умови для крапкової форми:
#   (?<![\d.])    — час не є хвостом більшого числа/дати («26.12.00»);
#   (?!\d|\.\d)  — після хвилин не йде ще цифра/«.цифра» («08.00.2026», «12.300»).
_TIME_PAT = (
    r"(?:(?<!\d)(\d{1,2})\s*:\s*(\d{2})"                 # групи: год, хв (двокрапка)
    r"|(?<![\d.])(\d{1,2})\.(00|30)(?!\d|\.\d))"          # групи: год, хв (крапка)
)
_RANGE_RE = re.compile(_TIME_PAT + r"\s*(?:[-–—−]|до|по)\s*" + _TIME_PAT, re.I)


def html_to_text(raw_html: str) -> str:
    """HTML → чистий текст; кожен блочний елемент починається з нового рядка."""
    prepared = _BLOCK_END_RE.sub("\n", raw_html or "")
    text = BeautifulSoup(prepared, "html.parser").get_text(" ")
    text = text.replace("\xa0", " ").replace("\u200b", "")
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def extract_ranges(segment: str) -> list:
    """Усі часові проміжки `HH:MM - HH:MM` / `з HH:MM до HH:MM` / `з HH.00 до HH.30`.

    Особливі випадки: `22:00 - 00:00` → до кінця доби; `00:00 - 24:00` і `00:00 - 00:00`
    → уся доба (0, 1440); перехід через північ (`22:00 - 02:00`) розбивається на два інтервали.
    """
    out = []
    for m in _RANGE_RE.finditer(segment):
        g = m.groups()          # (год, хв, год, хв) — двокрапка; потім те саме для крапки
        h1, m1 = (int(g[0]), int(g[1])) if g[0] is not None else (int(g[2]), int(g[3]))
        h2, m2 = (int(g[4]), int(g[5])) if g[4] is not None else (int(g[6]), int(g[7]))
        if h1 > 24 or h2 > 24 or m1 > 59 or m2 > 59:
            continue
        start, end = h1 * 60 + m1, h2 * 60 + m2
        if start >= 1440 or end > 1440:
            continue
        if start == 0 and end in (0, 1440):   # «00:00 - 24:00» / «00:00 - 00:00» = уся доба
            out.append((0, 1440))
        elif end == 0:                        # «22:00 - 00:00» = до кінця доби
            out.append((start, 1440))
        elif end > start:
            out.append((start, end))
        elif end < start:                     # перехід через північ: 22:00 - 02:00
            out.extend([(start, 1440), (0, end)])
        # end == start (≠ 0) — нульова тривалість, ігноруємо
    return out


def _group_numbers(fragment: str) -> list:
    seen: list = []
    for a, b in _GROUP_NUM_RE.findall(fragment):
        g = f"{a}.{b}"
        if g not in seen:
            seen.append(g)
    return seen


# Явні маркери «відключень немає» у фрагменті після назви групи. Свідомо НЕ збігається з
# «Електроенергії немає» (це якраз відключення).
_NO_OUTAGE_RE = re.compile(
    r"(?:електроенергі[яю]|світло)\s+є(?!\w)"
    r"|відключень\s+(?:немає|нема|не\s+заплановано)"
    r"|не\s+вимика\w+"
    r"|без\s+(?:планових\s+)?відключень",
    re.I,
)
# Службові рядки, години в яких не стосуються жодної групи.
_SERVICE_LINE_RE = re.compile(r"гаряч\w*\s+лін|телефон|call[-\s]?центр|диспетчер|контакт", re.I)


def _is_info_line(line: str) -> bool:
    return bool(_INFO_DATE_HINT_RE.search(line) or _SERVICE_LINE_RE.search(line))


def _parse_lines(lines: list, marker_re) -> dict:
    schedule: dict = {}
    context: list = []  # групи з попереднього рядка (для рядків-продовжень лише з часом)

    def assign(groups, ranges):
        for g in groups:
            schedule.setdefault(g, []).extend(ranges)

    for line in lines:
        matches = list(marker_re.finditer(line))
        if not matches:
            if _is_info_line(line):          # «Станом на 14:00 - 15:00», «Гаряча лінія: 08:00 - 20:00»
                context = []
                continue
            ranges = extract_ranges(line)
            if not ranges:                   # рядок без груп і без часу розриває «продовження»
                context = []
            elif context:
                assign(context, ranges)
            continue
        prefix = line[: matches[0].start()]
        before = [] if _is_info_line(prefix) else extract_ranges(prefix)
        for idx, m in enumerate(matches):
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(line)
            groups = _group_numbers(m.group(1))
            segment = line[m.end():end]
            ranges = extract_ranges(segment)
            no_outage = bool(_NO_OUTAGE_RE.search(segment))
            if idx == 0 and before and not ranges and not no_outage:   # «08:00 - 12:00 — групи 1.1, 2.1»
                ranges = before
            if ranges:
                assign(groups, ranges)
            # «Група 2.1. Електроенергія є.» — відключень немає, наступні рядки з часом
            # (службові години тощо) до цієї групи не належать.
            context = [] if no_outage else groups
    return schedule


def parse_schedule_from_html(raw_html: str) -> dict:
    """
    rawHtml → {"1.1": [["08:00","12:00"], ["18:00","22:00"]], "1.2": [...]}.
    Групи без запланованих відключень у результат не потрапляють.
    """
    text = html_to_text(raw_html)
    lines = text.split("\n")
    schedule = _parse_lines(lines, _GROUP_KEYWORD_RE)
    if not schedule and not any(_GROUP_KEYWORD_RE.search(ln) for ln in lines):
        schedule = _parse_lines(lines, _GROUP_BARE_RE)   # запасний варіант: «1.1: 08:00-12:00»
    result = {}
    for group, ranges in schedule.items():
        merged = merge_intervals(ranges)
        if merged:
            result[group] = [[fmt_minutes(s), fmt_minutes(e)] for s, e in merged]
    return dict(sorted(result.items(), key=lambda kv: group_sort_key(kv[0])))


def schedule_to_minutes(schedule: dict) -> dict:
    out = {}
    for group, ranges in (schedule or {}).items():
        try:
            items = merge_intervals((parse_hhmm(s), parse_hhmm(e)) for s, e in ranges)
        except (ValueError, TypeError):
            continue
        if items:
            out[group] = items
    return out


def has_no_outage_marker(text: str) -> bool:
    """Чи є в тексті явне «відключень немає / світло є» (для оголошень без груп)."""
    return bool(_NO_OUTAGE_RE.search(text or ""))


MONTHS_UA = {
    "січня": 1, "лютого": 2, "березня": 3, "квітня": 4, "травня": 5, "червня": 6,
    "липня": 7, "серпня": 8, "вересня": 9, "жовтня": 10, "листопада": 11, "грудня": 12,
}
_NUM_DATE_RE = re.compile(r"(?<![\d.])(\d{1,2})[./-](\d{1,2})[./-](\d{4}|\d{2})(?!\d)")
_WORD_DATE_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s+(" + "|".join(MONTHS_UA) + r")(?:\s+(\d{4}))?", re.I
)
_INFO_DATE_HINT_RE = re.compile(r"станом|оновлен|актуальн|опублік|на\s+момент", re.I)
# «на» (+ необов'язковий день тижня/«завтра») безпосередньо перед датою: «графік на неділю, »
_DAY_WORD = (
    r"(?:понеділ\w*|вівтор\w*|серед\w*|четвер\w*|п['’ʼ`]?ятниц\w*|субот\w*|неділ\w*"
    r"|сьогодні|завтра|післязавтра|пн|вт|ср|чт|пт|сб|нд)\.?"
)
_SCHEDULE_ON_TAIL_RE = re.compile(
    r"(?<!\w)на\s*(?:" + _DAY_WORD + r"[\s,(–—-]*)?$", re.I
)
# Межа речення/клаузи: перенос рядка, «;», «!», «?» або крапка перед пробілом (не крапка в даті).
_CLAUSE_BREAK_RE = re.compile(r"[\n;!?]|\.(?=\s|$)")
_URL_DATE_RES = (
    re.compile(r"(?<!\d)(\d{4})[-_.](\d{2})[-_.](\d{2})(?!\d)"),
    re.compile(r"(?<!\d)(\d{2})[-_.](\d{2})[-_.](\d{4})(?!\d)"),
)


def _safe_date(y: int, m: int, d: int):
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _nearest_year_date(day: int, month: int, today: date):
    best = None
    for y in (today.year - 1, today.year, today.year + 1):
        cand = _safe_date(y, month, day)
        if cand and (best is None or abs((cand - today).days) < abs((best - today).days)):
            best = cand
    return best


def _date_priority(text: str, pos: int) -> int:
    """0 — «на [день тижня,] <дата>» (дата графіка); 1 — нейтрально; 2 — «станом на…/оновлено…».

    Аналізується лише локальний контекст перед датою: вікно обрізається по останній межі
    речення/клаузи (перенос рядка, «;», «.» перед пробілом). Якщо в клаузі є і «станом…»,
    і «на …» прямо перед датою, виграє маркер, що ближче до дати:
      «Станом на 14:00 графік на 18.10.2026» → 0 (між «станом» і «на» є інший текст);
      «Станом на 17.10.2026»                  → 2 («на» належить до «станом на»).
    """
    window = text[max(0, pos - 80):pos]
    breaks = list(_CLAUSE_BREAK_RE.finditer(window))
    if breaks:
        window = window[breaks[-1].end():]
    hints = list(_INFO_DATE_HINT_RE.finditer(window))
    on = _SCHEDULE_ON_TAIL_RE.search(window)
    if on:
        if hints:
            # хвіст слова-маркера («оновлена», «актуальні») не рахуємо проміжним текстом
            between = re.sub(r"^\w*", "", window[hints[-1].end():on.start()]).strip()
            if not between:
                return 2          # «станом на <дата>» / «оновлено на <дата>»
        return 0
    if hints:
        return 2
    return 1


def extract_schedule_date(text: str, today: date):
    """Дата, на яку складено графік (формати `ДД.ММ.РРРР` та «18 жовтня 2026 року»)."""
    t = (text or "").lower()
    found = []
    for m in _NUM_DATE_RE.finditer(t):
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        dt = _safe_date(y, mo, d)
        if dt:
            found.append((_date_priority(t, m.start()), m.start(), dt))
    for m in _WORD_DATE_RE.finditer(t):
        d, mo = int(m.group(1)), MONTHS_UA[m.group(2)]
        dt = _safe_date(int(m.group(3)), mo, d) if m.group(3) else _nearest_year_date(d, mo, today)
        if dt:
            found.append((_date_priority(t, m.start()), m.start(), dt))
    if not found:
        return None
    found.sort(key=lambda x: (x[0], x[1]))
    return found[0][2]


def extract_date_from_url(url: str):
    name = url.rsplit("/", 1)[-1]
    m = _URL_DATE_RES[0].search(name)
    if m:
        return _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = _URL_DATE_RES[1].search(name)
    if m:
        return _safe_date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    return None



def absolute_media_url(image_url: str, base: str = DEFAULT_API_BASE) -> str:
    if image_url.startswith(("http://", "https://")):
        return image_url
    return base.rstrip("/") + ("" if image_url.startswith("/") else "/") + image_url


def is_gpv_image(image_url) -> bool:
    """Чи є це зображенням графіка ГПВ (у назві файлу є `_GPV`). None/порожнє → False."""
    return bool(image_url) and "_GPV" in str(image_url).upper()


def is_mobile_image(image_url) -> bool:
    """`*_GPV-mobile.png` — офіційна мобільна вертикальна картинка (поле `slug`)."""
    if not image_url:
        return False
    return "mobile" in str(image_url).split("?")[0].rsplit("/", 1)[-1].lower()


def pick_gpv_image(item: dict) -> str | None:
    """Відносний шлях офіційної картинки графіка з menuItem.

    Пріоритет 1 — `slug` (мобільна вертикальна `*_GPV-mobile.png`), якщо в ньому є `_GPV`;
    пріоритет 2 — `imageUrl` (десктопна `*_GPV.png`), якщо в ньому є `_GPV`;
    інакше None (аварійні ГАВ/СГАВ, скасований графік) — діє текстовий fallback."""
    for field_name in ("slug", "imageUrl"):
        value = item.get(field_name)
        value = value.strip() if isinstance(value, str) else ""
        if is_gpv_image(value):
            return value
    return None


def is_archive_item(item: dict) -> bool:
    """Архівний пункт меню (`name == "Arhiv"`) — до графіків не належить."""
    name = item.get("name")
    return isinstance(name, str) and name.strip().lower() == "arhiv"


def item_raw_html(item: dict) -> str:
    """`rawHtml`, а якщо він порожній — `rawMobileHtml` (текст для парсингу груп)."""
    for field_name in ("rawHtml", "rawMobileHtml"):
        value = item.get(field_name)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def extract_menu_items(data) -> list[dict]:
    """Усі елементи ["hydra:member"][0]["menuItems"] (сьогодні + завтра тощо)."""
    if isinstance(data, dict):
        members = data.get("hydra:member") or data.get("member") or []
    elif isinstance(data, list):
        members = data
    else:
        members = []
    if not members:
        raise ValueError("API повернуло порожній список hydra:member")
    items = (members[0] or {}).get("menuItems") or []
    items = [it for it in items if isinstance(it, dict)]
    if not items:
        raise ValueError("У hydra:member[0] відсутній menuItems")
    return items


def extract_menu_item(data) -> dict:
    """Зворотна сумісність: лише перший елемент menuItems."""
    return extract_menu_items(data)[0]

