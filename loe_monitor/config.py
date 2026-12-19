"""Конфігурація: config.json + змінні середовища LOE_*."""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass

from .constants import (
    CONFIG_PATH, CONFIG_VERSION, DEFAULT_API_URL, DEFAULT_INTERVAL_SECONDS, DEFAULT_SITE_URL,
    DEFAULT_STATE_RETENTION_DAYS, DEFAULT_USER_AGENT, ENV_PREFIX, LEGACY_DEFAULT_INTERVAL,
    MIN_INTERVAL_SECONDS,
)
from .utils import _write_json_atomic, log, url_origin

_CONFIG_LOCK = threading.Lock()


class ConfigError(Exception):
    pass

@dataclass
class Config:
    bot_token: str
    admin_id: int
    chat_id: str = ""            # «основний» чат/канал; може бути порожнім
    interval: int = DEFAULT_INTERVAL_SECONDS
    api_url: str = DEFAULT_API_URL
    site_url: str = DEFAULT_SITE_URL
    user_agent: str = DEFAULT_USER_AGENT
    state_retention_days: int = DEFAULT_STATE_RETENTION_DAYS
    watermark_text: str = ""     # напис праворуч унизу PNG-графіка; порожній — кут чистий
    desktop_notifications: bool = True   # локальні сповіщення Windows про новий графік (меню трею)

    @property
    def media_base(self) -> str:
        """Корінь API — від нього будуються абсолютні посилання на зображення графіків."""
        return url_origin(self.api_url)


CONFIG_TEMPLATE = {
    "BOT_TOKEN": "PUT_YOUR_BOT_TOKEN_HERE",
    "ADMIN_ID": "PUT_YOUR_TELEGRAM_ID_HERE",
    "CHAT_ID": "",
    "CHECK_INTERVAL_SECONDS": DEFAULT_INTERVAL_SECONDS,
    "WATERMARK_TEXT": "",
    "DESKTOP_NOTIFICATIONS": True,
    "CONFIG_VERSION": CONFIG_VERSION,
}


def _env(name: str) -> str:
    return os.environ.get(ENV_PREFIX + name, "").strip()


def _to_int(value, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _to_bool(value, default: bool) -> bool:
    """true/false з JSON або зі змінної середовища («1», «yes», «on», «так» …)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on", "так"):
            return True
        if low in ("0", "false", "no", "off", "ні"):
            return False
    return default


def _http_url(raw: dict, key: str, default: str) -> str:
    value = _env(key) or str(raw.get(key) or "").strip() or default
    if not value.lower().startswith(("https://", "http://")):
        raise ConfigError(f"{key} у config.json має починатися з https:// (отримано: {value!r}).")
    return value


def load_config(path: str = CONFIG_PATH) -> Config:
    """Читає налаштування з config.json; змінні середовища LOE_* мають пріоритет
    (так токен можна не зберігати у файлі). Обов'язкові: BOT_TOKEN і ADMIN_ID."""
    raw: dict = {}
    from_file = os.path.isfile(path)
    if from_file:
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError("корінь JSON має бути об'єктом")
        except (OSError, ValueError) as exc:
            raise ConfigError(f"Не вдалося прочитати config.json:\n{path}\n\n{exc}") from exc
    elif not (_env("BOT_TOKEN") and _env("ADMIN_ID")):
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(CONFIG_TEMPLATE, f, ensure_ascii=False, indent=2)
        except OSError as exc:
            raise ConfigError(f"Не вдалося створити config.json: {exc}") from exc
        raise ConfigError(
            "Створено шаблон config.json:\n"
            f"{path}\n\n"
            "Заповніть BOT_TOKEN та ADMIN_ID, збережіть файл і запустіть програму знову."
        )

    token = _env("BOT_TOKEN") or str(raw.get("BOT_TOKEN", "")).strip()
    if not token or ":" not in token or "PUT_YOUR" in token:
        raise ConfigError(
            "Не заповнено BOT_TOKEN (токен від @BotFather).\n"
            f"{path}\n\nЗаповніть його і запустіть програму знову."
        )

    try:
        admin_id = int(str(_env("ADMIN_ID") or raw.get("ADMIN_ID", "")).strip())
    except ValueError:
        admin_id = 0
    if admin_id <= 0:
        raise ConfigError(
            "Не заповнено ADMIN_ID — числовий Telegram-ID адміністратора "
            "(його можна дізнатися, наприклад, у бота @userinfobot).\n"
            f"{path}\n\nЗаповніть його і запустіть програму знову."
        )

    chat_id = _env("CHAT_ID") or str(raw.get("CHAT_ID", "") or "").strip()
    if "PUT_YOUR" in chat_id:
        chat_id = ""

    interval = _to_int(raw.get("CHECK_INTERVAL_SECONDS"), DEFAULT_INTERVAL_SECONDS)

    # Одноразова міграція зі старого формату: до CONFIG_VERSION 2 шаблон писав інтервал
    # 600 с. Щоб сповіщення прискорилися без ручного редагування, 600 → 60; далі
    # (вже з CONFIG_VERSION) будь-яке значення користувача поважається.
    if from_file and _to_int(raw.get("CONFIG_VERSION"), 0) < CONFIG_VERSION:
        if interval == LEGACY_DEFAULT_INTERVAL:
            interval = DEFAULT_INTERVAL_SECONDS
            raw["CHECK_INTERVAL_SECONDS"] = interval
            log.info("config.json: інтервал 600 с замінено на %s с", interval)
        raw["CONFIG_VERSION"] = CONFIG_VERSION
        try:
            _write_json_atomic(path, raw, sort_keys=False)
        except OSError as exc:
            log.warning("Не вдалося оновити config.json: %s", exc)

    if _env("CHECK_INTERVAL_SECONDS"):
        interval = _to_int(_env("CHECK_INTERVAL_SECONDS"), interval)
    interval = max(MIN_INTERVAL_SECONDS, interval)

    return Config(
        bot_token=token,
        admin_id=admin_id,
        chat_id=chat_id,
        interval=interval,
        api_url=_http_url(raw, "API_URL", DEFAULT_API_URL),
        site_url=_http_url(raw, "SITE_URL", DEFAULT_SITE_URL),
        user_agent=_env("USER_AGENT") or str(raw.get("USER_AGENT") or "").strip() or DEFAULT_USER_AGENT,
        state_retention_days=max(1, _to_int(_env("STATE_RETENTION_DAYS")
                                            or raw.get("STATE_RETENTION_DAYS"),
                                            DEFAULT_STATE_RETENTION_DAYS)),
        watermark_text=(_env("WATERMARK_TEXT")
                        or str(raw.get("WATERMARK_TEXT") or "").strip())[:80],
        desktop_notifications=_to_bool(_env("DESKTOP_NOTIFICATIONS")
                                       or raw.get("DESKTOP_NOTIFICATIONS"), True),
    )



def save_config_updates(updates: dict, path: str = CONFIG_PATH) -> None:
    """Атомарно оновлює окремі ключі в config.json, не чіпаючи решту полів користувача
    (і їхній порядок). Якщо файлу ще немає — створює його лише з `updates`."""
    with _CONFIG_LOCK:
        raw: dict = {}
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8-sig") as f:
                    raw = json.load(f)
                if not isinstance(raw, dict):
                    raise ValueError("корінь JSON має бути об'єктом")
            except (OSError, ValueError) as exc:
                raise ConfigError(f"Не вдалося прочитати config.json:\n{path}\n\n{exc}") from exc
        raw.update(updates)
        try:
            _write_json_atomic(path, raw, sort_keys=False)
        except OSError as exc:
            raise ConfigError(f"Не вдалося зберегти config.json: {exc}") from exc
