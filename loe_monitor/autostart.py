"""Автозапуск разом із Windows: значення в HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run.

Лише для Windows (`is_supported()`); на інших ОС модуль безпечно імпортується, але нічого не робить."""
from __future__ import annotations

import os
import sys

from .constants import APP_DIR, AUTOSTART_VALUE_NAME

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def is_supported() -> bool:
    return os.name == "nt"


def build_command() -> str:
    """Команда для запису в реєстр.
    • .exe (PyInstaller):  "C:\\path\\loe_outage_monitor.exe"
    • з вихідного коду:    "C:\\path\\pythonw.exe" "C:\\path\\loe_outage_monitor.py"
      (pythonw — без вікна консолі)."""
    if getattr(sys, "frozen", False):
        return f'"{os.path.abspath(sys.executable)}"'
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    pythonw = os.path.join(exe_dir, "pythonw.exe")
    interpreter = pythonw if os.path.isfile(pythonw) else os.path.abspath(sys.executable)
    script = os.path.join(APP_DIR, "loe_outage_monitor.py")
    if not os.path.isfile(script):
        script = os.path.abspath(sys.argv[0])
    return f'"{interpreter}" "{script}"'


def is_enabled() -> bool:
    """Реальна перевірка: чи є значення в розділі Run (а не прапорець у конфігу)."""
    if not is_supported():
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
        return True
    except OSError:                    # FileNotFoundError: ключа/значення немає
        return False


def refresh() -> bool:
    """Якщо автозапуск увімкнено, але команда в реєстрі застаріла (програму перенесли чи
    перевстановили Python) — перезаписує її. True — запис оновлено."""
    if not is_supported():
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            current, _ = winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
    except OSError:
        return False                   # автозапуск вимкнено — нічого не чіпаємо
    if current == build_command():
        return False
    set_enabled(True)
    return True


def set_enabled(enabled: bool) -> None:
    """Додає або прибирає автозапуск. OSError піднімається вище — його логує виклик."""
    if not is_supported():
        return
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, build_command())
        else:
            try:
                winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
            except FileNotFoundError:
                pass

