"""Довгострокова історія відключень: history.json (дата → хвилини без світла по 12 підгрупах).

КРИТИЧНЕ ПРАВИЛО: для кожної доби зберігається лише ОСТАННІЙ (фінальний) графік. Коли
графік на дату D оновлюється протягом дня, запис D перезаписується найсвіжішим станом —
проміжні версії ніколи не підсумовуються.

Формат файлу (DATA_DIR/history.json):
    {"2026-12-06": {"updated_at": "2026-12-06T22:15:00+02:00",
                    "minutes": {"1.1": 150, "1.2": 0, …, "6.2": 240}}}
"""
from __future__ import annotations

import json
import os
import threading
from datetime import date, timedelta

from .constants import ALL_GROUPS, HISTORY_RETENTION_DAYS
from .intervals import total_outage_minutes
from .parser import schedule_to_minutes
from .utils import _write_json_atomic, log

MINUTES_PER_DAY = 24 * 60


def outage_minutes_by_group(groups) -> dict:
    """parsed_groups → {"1.1": хв, …, "6.2": хв} для всіх 12 підгруп (0 — без відключень).
    Перекриття інтервалів не рахуються двічі; значення обмежене добою."""
    result = {g: 0 for g in ALL_GROUPS}
    if not groups:
        return result
    for group, ranges in schedule_to_minutes(groups).items():
        if group not in result:
            continue
        valid = [(int(s), int(e)) for s, e in ranges if int(e) > int(s)]
        result[group] = min(total_outage_minutes(valid), MINUTES_PER_DAY)
    return result


class HistoryStore:
    """Потокобезпечне сховище: пише монітор (потік перевірки), читає бот (/stats)."""

    def __init__(self, path: str, retention_days: int = HISTORY_RETENTION_DAYS) -> None:
        self.path = path
        self.retention_days = retention_days
        self._lock = threading.RLock()
        self.data: dict = {}
        self.load()

    # ---- збереження ----
    def load(self) -> None:
        with self._lock:
            raw = {}
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                log.error("history.json пошкоджено (%s) — починаю з порожньої історії", exc)
                try:
                    os.replace(self.path, self.path + ".bak")
                except OSError:
                    pass
            self.data = self._sanitize(raw)

    @staticmethod
    def _sanitize(raw) -> dict:
        """Лишає лише коректні записи; нестача підгруп добивається нулями."""
        clean: dict = {}
        if not isinstance(raw, dict):
            return clean
        for key, rec in raw.items():
            try:
                date.fromisoformat(key)
            except (TypeError, ValueError):
                continue
            minutes = rec.get("minutes") if isinstance(rec, dict) else None
            if not isinstance(minutes, dict):
                continue
            fixed = {}
            for group in ALL_GROUPS:
                try:
                    fixed[group] = max(0, min(int(minutes.get(group, 0)), MINUTES_PER_DAY))
                except (TypeError, ValueError):
                    fixed[group] = 0
            clean[key] = {"updated_at": str(rec.get("updated_at") or ""), "minutes": fixed}
        return clean

    def _save(self) -> None:           # викликати під self._lock
        try:
            _write_json_atomic(self.path, self.data)
        except OSError as exc:
            log.error("Не вдалося зберегти history.json: %s", exc)

    # ---- запис ----
    def has(self, day: date) -> bool:
        with self._lock:
            return day.isoformat() in self.data

    def record(self, day: date, minutes: dict, updated_at: str,
               only_if_missing: bool = False) -> bool:
        """Перезаписує запис за `day` найсвіжішим станом. True — файл змінився."""
        key = day.isoformat()
        new = {"updated_at": updated_at,
               "minutes": {g: int(minutes.get(g, 0)) for g in ALL_GROUPS}}
        with self._lock:
            if only_if_missing and key in self.data:
                return False
            if self.data.get(key) == new:
                return False
            self.data[key] = new
            self._save()
            return True

    def record_schedule(self, day: date, groups, updated_at: str,
                        only_if_missing: bool = False, allow_empty: bool = False) -> bool:
        """Рахує хвилини з parsed_groups і записує. Порожні groups (текстове оголошення
        або скасований/нерозпізнаний ГПВ) ігноруються: нулі спотворили б статистику.
        Виняток — `allow_empty=True`: в оголошенні явно сказано «відключень немає», і це
        фінальний стан доби (інакше в статистиці лишилась би застаріла проміжна версія)."""
        if not groups and not allow_empty:
            return False
        return self.record(day, outage_minutes_by_group(groups), updated_at, only_if_missing)

    def ensure_from_state(self, state_data: dict) -> int:
        """Дописує в історію дати зі state.json, яких там ще немає (наявні НЕ чіпає:
        вони вже містять свіжіший стан). Повертає кількість доданих дат."""
        added = 0
        with self._lock:
            for key, entry in state_data.items():
                if key in self.data or not isinstance(entry, dict):
                    continue
                groups = entry.get("parsed_groups")
                if not groups:
                    continue
                try:
                    date.fromisoformat(key)
                except ValueError:
                    continue
                self.data[key] = {"updated_at": str(entry.get("updated_at") or ""),
                                  "minutes": outage_minutes_by_group(groups)}
                added += 1
            if added:
                self._save()
        return added

    def prune(self, today: date) -> None:
        limit = (today - timedelta(days=self.retention_days)).isoformat()
        with self._lock:
            old = [k for k in self.data if k < limit]      # ISO-дати порівнюються як рядки
            for key in old:
                del self.data[key]
            if old:
                self._save()

    # ---- читання ----
    def window(self, days: int, today: date) -> dict:
        """{дата: {група: хв}} для діб `today-days+1 … today`, які є в історії.
        Майбутні дати (графік на завтра) не враховуються."""
        start = today - timedelta(days=days - 1)
        with self._lock:
            out: dict = {}
            for key in sorted(self.data):
                day = date.fromisoformat(key)
                if start <= day <= today:
                    out[day] = dict(self.data[key]["minutes"])
            return out

