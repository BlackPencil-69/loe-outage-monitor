"""Порівняння графіків (diff по групах і годинах) та текстові шаблони сповіщень."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import date

from .constants import FALLBACK_TEXT_LIMIT, MESSAGE_LIMIT
from .intervals import fmt_delta, fmt_ranges, group_sort_key, subtract_intervals, total_outage_minutes
from .parser import schedule_to_minutes

@dataclass
class ScheduleDiff:
    added_hours: dict           # група → нові години відключень
    removed_hours: dict         # група → скасовані години відключень
    added_groups: dict          # група → години (групи, яких раніше не було)
    removed_groups: dict        # група → години (групи, відключення яких скасовано повністю)
    # Повні знімки «було / стало» (хв) — для карток візуального diff. Необов'язкові:
    # без них `intervals_for` відновлює лише додані/прибрані групи.
    old_minutes: dict = field(default_factory=dict)
    new_minutes: dict = field(default_factory=dict)

    def is_empty(self) -> bool:
        return not (self.added_hours or self.removed_hours
                    or self.added_groups or self.removed_groups)

    def changed_groups(self) -> set:
        """Групи, у яких щось змінилося (відключення додано, скасовано чи змінено)."""
        return (set(self.added_hours) | set(self.removed_hours)
                | set(self.added_groups) | set(self.removed_groups))

    def delta_minutes(self, group: str) -> int:
        """Зміна сумарної тривалості відключень групи, хв: >0 — відключень БІЛЬШЕ, <0 — менше,
        0 — години змістилися без зміни тривалості. new = old − removed + added, тож
        різниця дорівнює |added| − |removed| і не залежить від повних знімків."""
        added = self.added_hours.get(group) or self.added_groups.get(group) or []
        removed = self.removed_hours.get(group) or self.removed_groups.get(group) or []
        return total_outage_minutes(added) - total_outage_minutes(removed)

    def intervals_for(self, group: str) -> tuple:
        """(було, стало) — списки інтервалів групи в хвилинах."""
        if group in self.old_minutes or group in self.new_minutes:
            return (list(self.old_minutes.get(group, [])), list(self.new_minutes.get(group, [])))
        if group in self.added_groups:
            return [], list(self.added_groups[group])
        if group in self.removed_groups:
            return list(self.removed_groups[group]), []
        return [], []


def diff_schedules(old: dict, new: dict) -> ScheduleDiff:
    old_m, new_m = schedule_to_minutes(old), schedule_to_minutes(new)
    diff = ScheduleDiff({}, {}, {}, {}, old_minutes=old_m, new_minutes=new_m)
    for group in sorted(set(old_m) | set(new_m), key=group_sort_key):
        if group in new_m and group not in old_m:
            diff.added_groups[group] = new_m[group]
        elif group in old_m and group not in new_m:
            diff.removed_groups[group] = old_m[group]
        else:
            added = subtract_intervals(new_m[group], old_m[group])
            removed = subtract_intervals(old_m[group], new_m[group])
            if added:
                diff.added_hours[group] = added
            if removed:
                diff.removed_hours[group] = removed
    return diff


# ──────────────────────────────────────────────────────────────────────────────
# Шаблони сповіщень
# ──────────────────────────────────────────────────────────────────────────────
KIND_NEW = "new"                         # сценарій 1 (сьогодні / загальний новий графік)
KIND_TOMORROW_FIRST = "tomorrow_first"   # сценарій 2
KIND_TOMORROW_UPDATE = "tomorrow_update" # сценарій 3

NO_DIFF_NOTE = "ℹ️ Змін у годинах чи групах не виявлено — оновлено зображення графіка."


def _delta_tag(diff: ScheduleDiff, group: str) -> str:
    """« (-2 год)» — зміна сумарної тривалості відключень групи; для чистого зсуву годин
    (тривалість та сама) порожньо: додані й скасовані години й так видно з рядків."""
    delta = diff.delta_minutes(group)
    return f" ({fmt_delta(delta)})" if delta else ""


ADD_HEADER = "➕ <b>Додано години відключень:</b>"
REMOVE_HEADER = "➖ <b>Скасовано відключення (додано світло):</b>"


def _diff_lines(diff: ScheduleDiff) -> list:
    """Рядки змін по групах. Зміни складу груп (додано/прибрано) — окремі рядки без власного
    заголовка: вони й так самоописові, а зайві «📊/👥»-заголовки лише дублювали зміст."""
    lines: list = []
    if diff.added_hours:
        lines.append(ADD_HEADER)
        lines += [f"• Група {g}{_delta_tag(diff, g)}: {fmt_ranges(r)}"
                  for g, r in diff.added_hours.items()]
    if diff.removed_hours:
        lines.append(REMOVE_HEADER)
        lines += [f"• Група {g}{_delta_tag(diff, g)}: {fmt_ranges(r)}"
                  for g, r in diff.removed_hours.items()]
    if diff.added_groups or diff.removed_groups:
        lines += [f"• Групу {g}{_delta_tag(diff, g)} додано до графіків ({fmt_ranges(r)})"
                  for g, r in diff.added_groups.items()]
        lines += [f"• Групу {g}{_delta_tag(diff, g)} прибрано з графіків — відключень не "
                  f"заплановано (раніше: {fmt_ranges(r)})" for g, r in diff.removed_groups.items()]
    return lines


def build_notification(kind: str, schedule_date: date, groups: dict, diff) -> tuple:
    """Повертає (заголовок, деталі). Деталі можуть бути порожніми.

    • перший графік на завтра — «ГРАФІК … НА ЗАВТРА»;
    • перша публікація на дату — «НОВИЙ ГРАФІК …» + перелік запланованих відключень;
    • будь-яке ОНОВЛЕННЯ (є попередня версія) — «ОНОВЛЕНИЙ ГРАФІК ВІДКЛЮЧЕННЯ СВІТЛА на ДД.ММ.РРРР»
      і лише самі зміни по групах (з дельтою годин); без змін у групах — NO_DIFF_NOTE."""
    if kind == KIND_TOMORROW_FIRST:
        return "<b>ГРАФІК ВІДКЛЮЧЕННЯ СВІТЛА НА ЗАВТРА</b>", ""

    if kind == KIND_TOMORROW_UPDATE or diff is not None:
        title = f"<b>ОНОВЛЕНИЙ ГРАФІК ВІДКЛЮЧЕННЯ СВІТЛА на {schedule_date:%d.%m.%Y}</b>"
        lines = _diff_lines(diff) if diff else []
        return title, "\n".join(lines or [NO_DIFF_NOTE])

    title = f"<b>НОВИЙ ГРАФІК ВІДКЛЮЧЕННЯ СВІТЛА на {schedule_date:%d.%m.%Y}</b>"
    if not groups:     # перша фіксація без розпізнаних груп
        return title, ""
    sched = schedule_to_minutes(groups)
    lines = ["🗓 <b>Заплановані відключення:</b>"]
    lines += [f"• Група {g}: {fmt_ranges(sched[g])}" for g in sorted(sched, key=group_sort_key)]
    return title, "\n".join(lines)


def build_schedule_text(sched_date: date, groups: dict, fallback_text: str = "") -> tuple:
    """Заголовок і деталі відповіді на /schedule: «Заплановані відключення:» по групах.
    Якщо груп не розпізнано — додається очищений текст rawHtml (fallback_text)."""
    title = f"<b>ГРАФІК ВІДКЛЮЧЕНЬ СВІТЛА на {sched_date:%d.%m.%Y}</b>"
    header = "🗓 <b>Заплановані відключення:</b>"
    sched = schedule_to_minutes(groups)
    if sched:
        lines = [header]
        lines += [f"• Група {g}: {fmt_ranges(sched[g])}" for g in sorted(sched, key=group_sort_key)]
        return title, "\n".join(lines)
    details = f"{header}\nГруп із відключеннями не знайдено."
    return title, append_fallback_text(details, fallback_text)


def visible_len(text: str) -> int:
    """Довжина тексту так, як її рахує Telegram (без HTML-тегів)."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def _cut_position(s: str, limit: int) -> tuple[int, int]:
    """Де розрізати надто довгий рядок `s` (len(s) > limit).

    Повертає (cut, skip): перша частина — s[:cut] (cut <= limit), далі продовжуємо
    з s[cut + skip:]. Перевага — розріз по пробілу (він «з'їдається», skip=1);
    розріз не робиться всередині <тегу> чи &сутності;, щоб не ламати parse_mode=HTML.
    Якщо безпечного місця немає — жорсткий розріз рівно по `limit`."""

    def unsafe(i: int) -> bool:
        head = s[:i]
        if head.rfind("<") > head.rfind(">"):
            return True
        amp = head.rfind("&")
        return amp != -1 and ";" not in head[amp:] and i - amp <= 10

    for i in range(limit, 0, -1):
        if s[i] == " " and not unsafe(i):
            return i, 1
    for i in range(limit, 0, -1):
        if not unsafe(i):
            return i, 0
    return limit, 0


def split_message(text: str, limit: int = MESSAGE_LIMIT) -> list:
    """Ділить текст на частини довжиною <= limit (по рядках; надто довгий рядок —
    по пробілах, а якщо їх немає — жорстко)."""
    if limit < 1:
        raise ValueError("limit має бути >= 1")
    chunks, cur = [], ""
    for line in text.split("\n"):
        was_long = len(line) > limit
        while len(line) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            cut, skip = _cut_position(line, limit)
            piece = line[:cut]
            if piece.strip():
                chunks.append(piece)
            line = line[cut + skip:]
        if was_long and not line.strip():
            continue
        if cur and len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks



def append_fallback_text(details: str, text: str) -> str:
    """Додає очищений текст rawHtml (екранований під HTML-режим Telegram) до деталей."""
    if not text:
        return details
    if len(text) > FALLBACK_TEXT_LIMIT:
        text = text[:FALLBACK_TEXT_LIMIT].rstrip() + "…"
    body = html.escape(text, quote=False)
    return f"{details}\n\n{body}" if details else body

