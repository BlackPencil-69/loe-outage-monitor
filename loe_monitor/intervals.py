"""Інтервали часу (у хвилинах від початку доби)."""
from __future__ import annotations

Interval = tuple  # (start_minute, end_minute)


def fmt_minutes(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def parse_hhmm(value: str) -> int:
    h, m = value.split(":")
    return int(h) * 60 + int(m)


def merge_intervals(items) -> list:
    result: list = []
    for s, e in sorted(items):
        if result and s <= result[-1][1]:
            if e > result[-1][1]:
                result[-1] = (result[-1][0], e)
        else:
            result.append((s, e))
    return result


def subtract_intervals(a: list, b: list) -> list:
    """Частини інтервалів `a`, які не перекриваються інтервалами `b` (обидва впорядковані й злиті)."""
    result = []
    for s, e in a:
        cur = s
        for bs, be in b:
            if be <= cur or bs >= e:
                continue
            if bs > cur:
                result.append((cur, bs))
            cur = max(cur, be)
            if cur >= e:
                break
        if cur < e:
            result.append((cur, e))
    return result


def fmt_ranges(ranges) -> str:
    return ", ".join(f"{fmt_minutes(s)} - {fmt_minutes(e)}" for s, e in ranges)


def group_sort_key(group: str):
    try:
        return tuple(int(p) for p in group.split("."))
    except ValueError:
        return (999, group)



def fmt_delta(minutes: int) -> str:
    """+1 год, +1,5 год, -0,5 год, -2 год (кома, без зайвих нулів і без «.0»)."""
    if minutes == 0:
        return "0 год"
    sign = "+" if minutes > 0 else "-"
    text = f"{abs(minutes) / 60:.2f}".rstrip("0").rstrip(".").replace(".", ",")
    return f"{sign}{text} год"


def total_outage_minutes(intervals) -> int:
    """Сумарна тривалість (хв) списку інтервалів `(початок, кінець)`; перекриття не рахуються двічі."""
    return sum(e - s for s, e in merge_intervals(intervals))

