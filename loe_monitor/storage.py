"""Постійний стан: state.json (хеші графіків) та access.json (одержувачі)."""
from __future__ import annotations

import hashlib
import html
import json
import os
import threading
from datetime import date, timedelta

from .constants import (
    ALL_GROUPS, DEFAULT_STATE_RETENTION_DAYS, REMINDER_DEFAULTS, REMINDER_OFF_CHOICES,
    REMINDER_ON_CHOICES, SENT_REMINDERS_KEY,
)
from .diff_engine import append_fallback_text  # noqa: F401  (реекспорт: storage.append_fallback_text)
from .intervals import parse_hhmm
from .utils import _write_json_atomic, kyiv_now, log


class StateStore:
    """state.json: {"YYYY-MM-DD": запис графіка, …} + службові секції з префіксом «_»
    (зараз `_sent_reminders`). Службові секції живуть окремо в `self.meta`, тож `self.data`
    лишається чистим словником «дата → запис» (prune, history.ensure_from_state і монітор
    працюють із ним як раніше), а `save()` пише обидві частини в один файл.

    `self.lock` (RLock) серіалізує зміни й запис файлу: state.json тепер торкаються і потік
    монітора, і ReminderWorker."""

    def __init__(self, path: str, retention_days: int = DEFAULT_STATE_RETENTION_DAYS) -> None:
        self.path = path
        self.retention_days = retention_days
        self.lock = threading.RLock()
        self.data: dict = {}
        self.meta: dict = {}

    def load(self) -> None:
        with self.lock:
            self.data, self.meta = {}, {}
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    for key in list(data):
                        if str(key).startswith("_"):      # службові секції (старі версії їх не знають)
                            self.meta[key] = data.pop(key)
                    self.data = data
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                log.error("state.json пошкоджено (%s) — починаю з порожнього стану", exc)
                try:
                    os.replace(self.path, self.path + ".bak")
                except OSError:
                    pass
                self.data, self.meta = {}, {}

    def save(self) -> None:
        with self.lock:
            _write_json_atomic(self.path, {**self.data, **self.meta})

    def snapshot(self) -> dict:
        """Поверхова копія «дата → запис» для читання з інших потоків. Записи замінюються
        цілком, а не змінюються на місці, тож цього достатньо."""
        with self.lock:
            return dict(self.data)

    # ---- нагадування: що вже надіслано (захист від дублів після перезапуску) ----
    def _sent(self) -> dict:
        sent = self.meta.get(SENT_REMINDERS_KEY)
        if not isinstance(sent, dict):
            sent = self.meta[SENT_REMINDERS_KEY] = {}
        return sent

    def reminder_sent(self, key: str) -> bool:
        with self.lock:
            return key in self._sent()

    def mark_reminders_sent(self, items: dict) -> None:
        """`items`: {ключ нагадування: ISO-дата події}. Дата потрібна для очищення старих записів."""
        if not items:
            return
        with self.lock:
            self._sent().update(items)
            self.save()

    def _prune_reminders(self, today: date) -> None:
        sent = self.meta.get(SENT_REMINDERS_KEY)
        if not isinstance(sent, dict):
            return
        limit = today - timedelta(days=1)         # вчорашні події ще можуть бути «сусідами» через північ
        for key, value in list(sent.items()):
            try:
                if date.fromisoformat(str(value)) < limit:
                    del sent[key]
            except ValueError:
                del sent[key]

    def prune(self, today: date, on_expire=None) -> None:
        """Видаляє записи старші за `retention_days`. `on_expire(дата, запис)` викликається
        ПЕРЕД видаленням кожного застарілого запису (так history.json гарантовано
        отримує дату, перш ніж вона зникне зі state.json); його помилки не блокують prune.
        Заодно чистить `_sent_reminders` (події старші за добу)."""
        with self.lock:
            limit = today - timedelta(days=self.retention_days)
            for key in list(self.data):
                try:
                    day = date.fromisoformat(key)
                except ValueError:
                    del self.data[key]
                    continue
                if day < limit:
                    if on_expire is not None:
                        try:
                            on_expire(day, self.data[key])
                        except Exception:
                            log.exception("prune: не вдалося заархівувати %s перед видаленням", key)
                    del self.data[key]
            self._prune_reminders(today)


def compute_hash(image_url, groups: dict, text: str = "") -> str:
    payload = {"image_url": image_url, "groups": groups}
    if text:   # текст враховуємо лише коли груп немає — хеші зі старого state.json лишаються чинними
        payload["text"] = text
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _valid_hhmm(value, default: str) -> str:
    try:
        text = str(value).strip()
        minutes = parse_hhmm(text)
        if 0 <= minutes < 24 * 60 and len(text) == 5:
            return text
    except (TypeError, ValueError):
        pass
    return default


def normalize_reminders(raw) -> dict:
    """Безпечне читання блоку `reminders`: пропущені/некоректні поля замінюються
    значеннями за замовчуванням, тож старі записи access.json працюють без міграції."""
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in REMINDER_DEFAULTS.items()}
    if not isinstance(raw, dict):
        return out
    out["enabled"] = bool(raw.get("enabled", False))
    if isinstance(raw.get("groups"), list):
        wanted = {str(g) for g in raw["groups"]}
        out["groups"] = [g for g in ALL_GROUPS if g in wanted]

    def minutes(key: str, allowed: tuple) -> None:
        if key in raw and isinstance(raw[key], list):      # порожній список — свідомо «вимк»
            vals = set()
            for item in raw[key]:
                try:
                    vals.add(int(item))
                except (TypeError, ValueError):
                    pass
            out[key] = sorted(v for v in vals if v in allowed)

    minutes("before_off_min", REMINDER_OFF_CHOICES)
    minutes("before_on_min", REMINDER_ON_CHOICES)
    out["quiet_enabled"] = bool(raw.get("quiet_enabled", True))
    out["quiet_start"] = _valid_hhmm(raw.get("quiet_start"), REMINDER_DEFAULTS["quiet_start"])
    out["quiet_end"] = _valid_hhmm(raw.get("quiet_end"), REMINDER_DEFAULTS["quiet_end"])
    return out


def _now_iso() -> str:
    return kyiv_now().isoformat(timespec="seconds")


def display_name(user: dict) -> str:
    name = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p).strip()
    return (name or user.get("username") or str(user.get("id", "?")))[:64]


def fmt_person(uid, rec: dict) -> str:
    """«Ім'я (@username) — ID» у HTML (усе екрановано)."""
    name = html.escape(str(rec.get("name") or "без імені"))
    uname = f" (@{html.escape(str(rec['username']))})" if rec.get("username") else ""
    return f"{name}{uname} — <code>{uid}</code>"


class AccessRegistry:
    """Хто отримує сповіщення: адмін, основний чат із config.json, схвалені
    користувачі та групи/канали, куди бота додав адмін. Зберігається в access.json."""

    def __init__(self, path: str, admin_id: int, main_chat_id: str = "") -> None:
        self.path = path
        self.admin_id = int(admin_id)
        self.main_chat_id = str(main_chat_id or "")
        self._lock = threading.RLock()
        self.data = self._empty()
        self.load()

    @staticmethod
    def _empty() -> dict:
        return {"users": {}, "pending": {}, "denied": {}, "groups": {}, "pending_groups": {},
                "admin_notify": True, "admin_reminders": {}}

    # ---- збереження ----
    def load(self) -> None:
        with self._lock:
            raw: dict = {}
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if not isinstance(loaded, dict):
                    raise ValueError("корінь JSON має бути об'єктом")
                raw = loaded
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                log.error("access.json пошкоджено (%s) — починаю з порожнього списку", exc)
                try:
                    os.replace(self.path, self.path + ".bak")
                except OSError:
                    pass
            data = self._empty()
            for key in ("users", "pending", "denied", "groups", "pending_groups"):
                if isinstance(raw.get(key), dict):
                    data[key] = raw[key]
            for rec in data["groups"].values():         # поля вилученого автозакріплення зі старих файлів
                if isinstance(rec, dict):
                    for stale in ("auto_pin", "pinned_message_id", "pinned_date", "pin_warned"):
                        rec.pop(stale, None)
            data["admin_notify"] = bool(raw.get("admin_notify", True))
            if isinstance(raw.get("admin_reminders"), dict):
                data["admin_reminders"] = raw["admin_reminders"]
            self.data = data

    def _save(self) -> None:           # викликати під self._lock
        try:
            _write_json_atomic(self.path, self.data)
        except OSError as exc:
            log.error("Не вдалося зберегти access.json: %s", exc)

    # ---- перевірки ----
    def is_admin(self, uid) -> bool:
        try:
            return int(uid) == self.admin_id
        except (TypeError, ValueError):
            return False

    def is_allowed(self, uid) -> bool:
        return self.is_admin(uid) or str(uid) in self.data["users"]

    @property
    def admin_notify(self) -> bool:
        return self.data["admin_notify"]

    def set_admin_notify(self, value: bool) -> None:
        with self._lock:
            self.data["admin_notify"] = bool(value)
            self._save()

    # ---- користувачі ----
    def request_access(self, uid, name: str, username: str) -> str:
        """'allowed' | 'denied' | 'pending' (вже очікує) | 'new' (запит створено)."""
        with self._lock:
            key = str(uid)
            if self.is_allowed(uid):
                return "allowed"
            if key in self.data["denied"]:
                return "denied"
            if key in self.data["pending"]:
                return "pending"
            self.data["pending"][key] = {
                "name": name, "username": username, "requested_at": _now_iso(),
            }
            self._save()
            return "new"

    def add_user(self, uid, name: str = "", username: str = "", by=None) -> dict:
        with self._lock:
            key = str(uid)
            prev = self.data["pending"].pop(key, None) or self.data["denied"].pop(key, None) or {}
            rec = self.data["users"].get(key) or {"added_at": _now_iso()}
            rec["name"] = name or rec.get("name") or prev.get("name", "")
            rec["username"] = username or rec.get("username") or prev.get("username", "")
            rec.pop("inactive", None)
            if by is not None:
                rec["added_by"] = int(by)
            self.data["users"][key] = rec
            self._save()
            return rec

    def remove_user(self, uid) -> dict | None:
        with self._lock:
            rec = self.data["users"].pop(str(uid), None)
            if rec is not None:
                self._save()
            return rec

    def deny(self, uid) -> dict | None:
        """Відхиляє запит, що очікує. None — такого запиту вже немає."""
        with self._lock:
            rec = self.data["pending"].pop(str(uid), None)
            if rec is None:
                return None
            self.data["denied"][str(uid)] = {**rec, "denied_at": _now_iso()}
            self._save()
            return rec

    def touch_user(self, uid, name: str = "", username: str = "") -> bool:
        """Оновлює ім'я відомого користувача й знімає позначку «неактивний»."""
        with self._lock:
            rec = self.data["users"].get(str(uid))
            if rec is None:
                return False
            changed = False
            for field, value in (("name", name), ("username", username)):
                if value and rec.get(field) != value:
                    rec[field] = value
                    changed = True
            if rec.pop("inactive", None):
                changed = True
            if changed:
                self._save()
            return True

    def mark_user_inactive(self, uid) -> bool:
        with self._lock:
            rec = self.data["users"].get(str(uid))
            if rec is None or rec.get("inactive"):
                return False
            rec["inactive"] = True
            self._save()
            return True

    def pending_record(self, uid) -> dict | None:
        return self.data["pending"].get(str(uid))

    # ---- групи / канали ----
    def add_group(self, chat_id, title: str, kind: str, by) -> None:
        with self._lock:
            self.data["groups"][str(chat_id)] = {
                "title": title, "type": kind, "added_by": int(by), "added_at": _now_iso(),
            }
            self._save()

    def has_group(self, chat_id) -> bool:
        return str(chat_id) in self.data["groups"]

    def remove_group(self, chat_id) -> dict | None:
        with self._lock:
            rec = self.data["groups"].pop(str(chat_id), None)
            if rec is not None:
                self._save()
            return rec

    # ---- запити на підключення груп (pending_groups) ----
    def add_pending_group(self, chat_id, title: str, kind: str, by, by_name: str = "") -> str:
        """Бота додали в чат: запит чекає рішення адміна. Розсилка в такий чат НЕ йде, команди
        ігноруються. → 'new' (запис створено) | 'pending' (уже очікує) | 'active' (уже підключено)."""
        key = str(chat_id)
        with self._lock:
            if key in self.data["groups"]:
                return "active"
            if key in self.data["pending_groups"]:
                return "pending"
            try:
                added_by = int(by)
            except (TypeError, ValueError):
                added_by = 0
            self.data["pending_groups"][key] = {
                "title": title, "type": kind, "added_by": added_by, "added_at": _now_iso(),
                "added_by_name": by_name,
            }
            self._save()
            return "new"

    def has_pending_group(self, chat_id) -> bool:
        return str(chat_id) in self.data["pending_groups"]

    def approve_group(self, chat_id) -> dict | None:
        """pending_groups → groups (активні). None — запит уже оброблено/не існує."""
        key = str(chat_id)
        with self._lock:
            rec = self.data["pending_groups"].pop(key, None)
            if rec is None:
                return None
            self.data["groups"][key] = {
                "title": rec.get("title") or key, "type": rec.get("type") or "group",
                "added_by": rec.get("added_by", 0), "added_at": rec.get("added_at") or _now_iso(),
                "added_by_name": rec.get("added_by_name", ""), "approved_at": _now_iso(),
            }
            self._save()
            return self.data["groups"][key]

    def reject_group(self, chat_id) -> dict | None:
        """Прибирає запит із pending_groups. None — такого запиту немає."""
        with self._lock:
            rec = self.data["pending_groups"].pop(str(chat_id), None)
            if rec is not None:
                self._save()
            return rec

    def migrate_chat(self, old_id, new_id) -> str:
        """Група стала супергрупою (змінився chat_id). Повертає новий id як рядок."""
        old, new = str(old_id), str(new_id)
        with self._lock:
            rec = self.data["groups"].pop(old, None)
            if rec is not None:
                self.data["groups"][new] = rec
                self._save()
            pend = self.data["pending_groups"].pop(old, None)
            if pend is not None:
                self.data["pending_groups"][new] = pend
                self._save()
            if self.main_chat_id == old:
                self.main_chat_id = new
                log.warning("Основний чат змінив id: %s → %s (оновіть CHAT_ID у config.json)",
                            old, new)
        return new

    def drop_recipient(self, chat_id) -> str:
        """Чат недоступний (бота вигнали/заблокували): групу прибираємо, користувача
        позначаємо неактивним. Повертає 'group' | 'user' | 'other'."""
        key = str(chat_id)
        with self._lock:
            if key in self.data["groups"]:
                self.remove_group(key)
                return "group"
            if key in self.data["users"]:
                self.mark_user_inactive(key)
                return "user"
        return "other"

    # ---- персональні нагадування (/reminders) ----
    def _reminders_ref(self, uid):
        """(контейнер, ключ), де лежать налаштування: users[uid]["reminders"] або, для
        адміна (його може не бути в users), верхній рівень "admin_reminders". None — немає доступу."""
        if self.is_admin(uid):
            return self.data, "admin_reminders"
        rec = self.data["users"].get(str(uid))
        return (rec, "reminders") if rec is not None else None

    def get_reminders(self, uid) -> dict:
        with self._lock:
            ref = self._reminders_ref(uid)
            return normalize_reminders(ref[0].get(ref[1]) if ref else None)

    def update_reminders(self, uid, changes: dict) -> dict | None:
        """Змінює окремі поля й зберігає повний блок. None — користувача немає в списку."""
        with self._lock:
            ref = self._reminders_ref(uid)
            if ref is None:
                return None
            cur = normalize_reminders(ref[0].get(ref[1]))
            cur.update(changes)
            ref[0][ref[1]] = normalize_reminders(cur)
            self._save()
            return normalize_reminders(ref[0][ref[1]])

    def reminder_subscribers(self) -> list:
        """[(chat_id, налаштування)] для тих, хто увімкнув нагадування й обрав черги."""
        with self._lock:
            out: list = []
            prefs = normalize_reminders(self.data.get("admin_reminders"))
            if prefs["enabled"] and prefs["groups"]:
                out.append((str(self.admin_id), prefs))
            for key, rec in self.data["users"].items():
                if rec.get("inactive") or key == str(self.admin_id):
                    continue
                prefs = normalize_reminders(rec.get("reminders"))
                if prefs["enabled"] and prefs["groups"]:
                    out.append((key, prefs))
            return out

    # ---- одержувачі та лічильники ----
    def recipients(self) -> list:
        """Унікальні chat_id у порядку пріоритету: адмін, основний чат, користувачі, групи."""
        with self._lock:
            out: list = []

            def add(chat) -> None:
                chat = str(chat or "")
                if chat and chat not in out:
                    out.append(chat)

            if self.data["admin_notify"]:
                add(self.admin_id)
            add(self.main_chat_id)
            for key, rec in self.data["users"].items():
                if not rec.get("inactive"):
                    add(key)
            for key in self.data["groups"]:
                add(key)
            return out

    def counts(self) -> dict:
        with self._lock:
            return {
                "users": len(self.data["users"]),
                "pending": len(self.data["pending"]),
                "groups": len(self.data["groups"]),
                "pending_groups": len(self.data["pending_groups"]),
            }

