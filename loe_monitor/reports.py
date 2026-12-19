"""Тексти звітів: «Баланс годин» під /grafik та /stats (HTML для Telegram)."""
from __future__ import annotations

from datetime import date

from .constants import ALL_GROUPS
from .history import MINUTES_PER_DAY
from .intervals import group_sort_key


def ua_plural(n: int, one: str, few: str, many: str) -> str:
    """Українська форма після числа: 1 добу / 2 доби / 5 діб (11–14 → many)."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def fmt_hours(minutes: float, precision: int = 2) -> str:
    """Хвилини → години з комою й без зайвих нулів: 2070 → «34,5», 480 → «8»."""
    text = f"{minutes / 60:.{precision}f}".rstrip("0").rstrip(".")
    return (text or "0").replace(".", ",")


def build_balance_text(day: date, minutes: dict) -> str:
    """Скільки годин без світла / зі світлом має кожна підгрупа на дату `day`;
    від найбільшої кількості відключень до найменшої (рівні — за номером групи)."""
    rows = sorted(((g, int(minutes.get(g, 0))) for g in ALL_GROUPS),
                  key=lambda r: (-r[1], group_sort_key(r[0])))
    lines = [
        f"📊 <b>Баланс годин на {day:%d.%m.%Y}</b>",
        "🌑 без світла · 💡 зі світлом",
        "Від найбільшої кількості відключень до найменшої:",
        "",
    ]
    for group, out in rows:
        lines.append(f"• Група {group}: 🌑 {fmt_hours(out)} год · "
                     f"💡 {fmt_hours(MINUTES_PER_DAY - out)} год")
    return "\n".join(lines)


def _groups_label(groups: list) -> str:
    return (f"група {groups[0]}" if len(groups) == 1
            else "групи " + ", ".join(groups))


def build_stats_text(days: int, window: dict) -> str:
    """Звіт за період. `window` — {дата: {група: хв}} із HistoryStore.window()."""
    n = len(window)
    head = (f"📊 <b>Статистика відключень</b>\n"
            f"За останні {days} днів (враховано {n} {ua_plural(n, 'добу', 'доби', 'діб')})")
    if n == 0:
        return head + "\n\nДаних за цей період поки немає — статистика накопичується " \
                      "з кожним опублікованим графіком."

    totals = {g: sum(day_minutes.get(g, 0) for day_minutes in window.values())
              for g in ALL_GROUPS}
    ranking = sorted(ALL_GROUPS, key=lambda g: (-totals[g], group_sort_key(g)))
    hi, lo = max(totals.values()), min(totals.values())

    lines = [head, ""]
    if hi == lo:
        lines.append(f"⚖️ Усі групи мали однаково без світла: {fmt_hours(hi)} год")
    else:
        worst = [g for g in ranking if totals[g] == hi]
        best = sorted((g for g in ranking if totals[g] == lo), key=group_sort_key)
        lines.append(f"🔴 Найбільше без світла: {_groups_label(worst)} ({fmt_hours(hi)} год)")
        lines.append(f"🟢 Найменше без світла: {_groups_label(best)} ({fmt_hours(lo)} год)")
    lines += ["", "Рейтинг підгруп (години без світла):"]
    for group in ranking:
        avg = fmt_hours(totals[group] / n, 1)
        lines.append(f"• Група {group}: {fmt_hours(totals[group])} год "
                     f"(в середньому {avg} год/добу)")
    lines += ["", "<i>Враховано останній (актуальний) графік кожної доби.</i>"]
    return "\n".join(lines)
