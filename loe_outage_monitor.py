# -*- coding: utf-8 -*-
"""
LOE Outage Monitor — моніторинг графіків відключень електроенергії «Львівобленерго».

Працює у фоні в системному треї Windows, відстежує зміни графіків (diff по групах
і годинах) та надсилає сповіщення в Telegram. Уся логіка — у пакеті `loe_monitor/`;
цей файл лише точка входу (python loe_outage_monitor.py, PyInstaller --onefile).

Встановлення, налаштування, збірка в .exe та адмін-панель — див. README.md.
Мінімум для запуску: BOT_TOKEN та ADMIN_ID у config.json (або у змінних середовища
LOE_BOT_TOKEN та LOE_ADMIN_ID).
"""
from __future__ import annotations

import os
import sys

from loe_monitor.utils import (
    RedactingFormatter, acquire_single_instance, log, setup_logging, show_message,
)
from loe_monitor.config import ConfigError, load_config
from loe_monitor.constants import APP_DIR, APP_NAME
from loe_monitor.tls import ensure_ca_bundle
from loe_monitor.tray import TrayApp, make_icon_file


def main() -> int:
    if "--make-icon" in sys.argv:
        target = os.path.join(APP_DIR, "icon.ico")
        make_icon_file(target)
        print(f"Створено {target}")
        return 0

    setup_logging()
    if not acquire_single_instance():
        show_message(APP_NAME, "Програма вже запущена (шукайте іконку в системному треї).")
        return 0
    try:
        cfg = load_config()
    except ConfigError as exc:
        log.warning("Конфігурація: %s", exc)
        show_message(APP_NAME, str(exc), error=True)
        return 1

    RedactingFormatter.secrets.append(cfg.bot_token)
    log.info("TLS-сертифікати: %s", ensure_ca_bundle() or "стандартний certifi")
    log.info("=== %s запущено (інтервал %s с, адмін ID %s) ===", APP_NAME, cfg.interval, cfg.admin_id)
    try:
        TrayApp(cfg).run()
    except Exception:
        log.exception("Критична помилка")
        show_message(APP_NAME, "Критична помилка. Деталі — у файлі bot.log.", error=True)
        return 1
    log.info("=== %s зупинено ===", APP_NAME)
    return 0


if __name__ == "__main__":
    sys.exit(main())
