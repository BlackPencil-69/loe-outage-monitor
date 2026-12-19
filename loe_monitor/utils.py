"""Допоміжні засоби: час (Europe/Kyiv), JSON, логування, одиночний екземпляр, ресурси."""
from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
from datetime import date, datetime, timedelta, tzinfo
from logging.handlers import RotatingFileHandler
from urllib.parse import urlsplit

from .constants import DEFAULT_API_BASE, LOG_PATH, app_dir

try:  # Python 3.9+
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore

# У режимі --noconsole stdout/stderr дорівнюють None — захищаємося від падінь.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

log = logging.getLogger("loe_monitor")


def resource_path(relative_path: str) -> str:
    """Шлях до ресурсу, вбудованого в PyInstaller (--onefile) або лежачого поруч."""
    base = getattr(sys, "_MEIPASS", None) or app_dir()
    return os.path.join(base, relative_path)


def _last_sunday(year: int, month: int) -> date:
    d = date(year, month, 31)  # березень і жовтень мають 31 день
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _eu_transition(year: int, month: int, hour: int) -> datetime:
    """Наївний datetime переходу: остання неділя місяця о `hour` (год)."""
    d = _last_sunday(year, month)
    return datetime(d.year, d.month, d.day, hour)


class _FallbackKyiv(tzinfo):
    """Europe/Kyiv за правилами ЄС: UTC+2 взимку, UTC+3 влітку.

    Переходи відбуваються в останню неділю березня та жовтня о 01:00 UTC:
      • березень: локальний час 03:00 → 04:00 (години 03:xx не існує);
      • жовтень:  локальний час 04:00 → 03:00 (години 03:xx дві: fold=0 — літня
        (+03:00), fold=1 — зимова (+02:00)).
    Поведінка fold відповідає PEP 495 та zoneinfo."""

    _WINTER = timedelta(hours=2)
    _SUMMER = timedelta(hours=3)
    _HOUR = timedelta(hours=1)

    def _offset(self, dt: datetime) -> timedelta:
        """UTC-зсув для локального (wall-clock) часу `dt` з урахуванням dt.fold."""
        naive = dt.replace(tzinfo=None)
        spring = _eu_transition(naive.year, 3, 3)    # 03:00 EET — початок «діри»
        autumn = _eu_transition(naive.year, 10, 3)   # 03:00 EET — початок повтору
        if naive < spring:
            return self._WINTER
        if naive < spring + self._HOUR:              # неіснуючий час: fold=1 → вже літній
            return self._SUMMER if dt.fold else self._WINTER
        if naive < autumn:
            return self._SUMMER
        if naive < autumn + self._HOUR:              # повтор години: fold=1 → вже зимовий
            return self._WINTER if dt.fold else self._SUMMER
        return self._WINTER

    def utcoffset(self, dt):
        if dt is None:
            return None
        return self._offset(dt)

    def dst(self, dt):
        if dt is None:
            return None
        return self._offset(dt) - self._WINTER

    def tzname(self, dt):
        if dt is None:
            return None
        return "EEST" if self.dst(dt) else "EET"

    def fromutc(self, dt):
        if dt.tzinfo is not self:
            raise ValueError("fromutc: dt.tzinfo is not self")
        naive = dt.replace(tzinfo=None)
        start = _eu_transition(naive.year, 3, 1)     # 01:00 UTC
        end = _eu_transition(naive.year, 10, 1)      # 01:00 UTC
        if start <= naive < end:
            return (naive + self._SUMMER).replace(tzinfo=self, fold=0)
        # Перша година після осіннього переходу: локальний час 03:xx вдруге → fold=1.
        fold = 1 if end <= naive < end + self._HOUR else 0
        return (naive + self._WINTER).replace(tzinfo=self, fold=fold)


def _load_kyiv_tz() -> tzinfo:
    if ZoneInfo is not None:
        for name in ("Europe/Kyiv", "Europe/Kiev"):
            try:
                return ZoneInfo(name)
            except Exception:
                continue
    return _FallbackKyiv()


KYIV_TZ = _load_kyiv_tz()


def kyiv_now() -> datetime:
    return datetime.now(KYIV_TZ)


class RedactingFormatter(logging.Formatter):
    """Замінює секрети (токен бота) у будь-яких записах, зокрема в traceback."""

    secrets: list[str] = []

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, "<BOT_TOKEN>")
        return text


def setup_logging() -> None:
    log.setLevel(logging.INFO)
    if log.handlers:
        return
    try:
        handler = RotatingFileHandler(
            LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
        handler.setFormatter(
            RedactingFormatter("%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s")
        )
        log.addHandler(handler)
    except OSError:
        log.addHandler(logging.NullHandler())
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def show_message(title: str, text: str, error: bool = False) -> None:
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(0, text, title, 0x10 if error else 0x40)
            return
        except Exception:
            log.exception("Не вдалося показати вікно повідомлення")
    log.info("%s: %s", title, text)


_mutex_handle = None


def acquire_single_instance() -> bool:
    """Не дає запустити дві копії програми одночасно (іменований mutex Windows)."""
    global _mutex_handle
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        _mutex_handle = kernel32.CreateMutexW(None, False, "Local\\LoeOutageMonitor_SingleInstance")
        return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
    except Exception:
        return True


def _write_json_atomic(path: str, data, sort_keys: bool = True) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=sort_keys)
    os.replace(tmp, path)


def url_origin(url: str) -> str:
    """`https://host[:port]` з повного URL; для некоректного URL — DEFAULT_API_BASE."""
    parts = urlsplit(url)
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return DEFAULT_API_BASE
