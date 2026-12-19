"""Константи, шляхи та налаштування за замовчуванням."""
from __future__ import annotations

import os
import sys

APP_NAME = "LOE Outage Monitor"
# Усе нижче з префіксом DEFAULT_ можна перевизначити в config.json (див. load_config).
ENV_PREFIX = "LOE_"           # змінні середовища: LOE_BOT_TOKEN, LOE_ADMIN_ID, …
DEFAULT_API_URL = "https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic"
DEFAULT_API_BASE = "https://api.loe.lviv.ua"
DEFAULT_SITE_URL = "https://poweron.loe.lviv.ua/"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
CAPTION_LIMIT = 1024          # ліміт підпису до фото в Telegram
MESSAGE_LIMIT = 4000          # безпечний ліміт для sendMessage (максимум 4096)
FALLBACK_TEXT_LIMIT = 3000      # макс. довжина тексту rawHtml у сповіщенні без груп
MIN_INTERVAL_SECONDS = 30
DEFAULT_INTERVAL_SECONDS = 60
LEGACY_DEFAULT_INTERVAL = 600  # старе значення за замовчуванням (до CONFIG_VERSION 2)
CONFIG_VERSION = 2
DEFAULT_STATE_RETENTION_DAYS = 7
POLL_TIMEOUT = 25              # long polling getUpdates, с
MAX_RECIPIENT_ATTEMPTS = 5     # скільки циклів повторювати доставку одному одержувачу
BROADCAST_WORKERS = 5          # паралельні відправки (після першого одержувача)
SCHEDULE_COMMAND = "grafik"  # команда в меню Telegram: /schedule — поточний графік
SCHEDULE_ALIASES = ("grafik",)  # додаткові назви команди (у меню не показуються)
SCHEDULE_COOLDOWN = 5          # мінімум секунд між запитами /schedule з одного чату
IMAGE_CACHE_TTL = 900            # с: кеш завантажених офіційних картинок графіка (LoeApiClient)
IMAGE_CACHE_SIZE = 8            # скільки картинок тримати (сьогодні + завтра + запас)
ANONYMOUS_ADMIN_ID = 1087968824    # «анонімний адмін» групи (GroupAnonymousBot) — теж лише запит до адміна
GRAFIK_POOL_WORKERS = 4        # паралельних обробок кнопок gr:* (API + рендер PNG)
GRAFIK_QUEUE_LIMIT = 16        # скільки gr:* може чекати в черзі, далі — «забагато запитів»
GRAFIK_REFRESH_COOLDOWN = 10   # мінімум секунд між натисканнями «🔄 Оновити» в одному чаті
STATS_COMMAND = "stats"        # /stats — статистика відключень за період
STATS_COOLDOWN = 3             # мінімум секунд між запитами /stats з одного чату
STATS_PERIODS = (7, 30)        # дозволені періоди статистики (callback st:7 / st:30), днів
BROADCAST_COMMAND = "broadcast"   # /broadcast — лише для адміна (у меню лише його чату)
REMINDERS_COMMAND = "reminders"   # /reminders — персональні нагадування перед вимкненням/увімкненням
BOT_COMMANDS = [                # кнопка «Menu» біля поля вводу (для всіх)
    (SCHEDULE_COMMAND, "Поточний графік відключень"),
    (STATS_COMMAND, "Статистика відключень"),
    (REMINDERS_COMMAND, "Нагадування про світло"),
]
ADMIN_COMMANDS = [*BOT_COMMANDS, (BROADCAST_COMMAND, "Розсилка оголошення")]   # меню адміна
HISTORY_RETENTION_DAYS = 45    # скільки діб зберігати history.json (мінімум 35–45)
MENU_CACHE_TTL = 35            # TTL кешу відповіді API меню, с
PANEL_LIST_LIMIT = 30          # скільки рядків/кнопок показувати в одному екрані панелі
ALL_GROUPS = tuple(f"{a}.{b}" for a in range(1, 7) for b in (1, 2))   # 12 стандартних підгруп

# ---- Сесія 4: нагадування, автозакріплення, інтервал, трей ----
REMINDER_TICK_SECONDS = 20     # як часто ReminderWorker звіряє час із графіком
REMINDER_OFF_CHOICES = (15, 30, 60)    # «за скільки хвилин до відключення» (мультивибір)
REMINDER_ON_CHOICES = (10, 15)         # «за скільки хвилин до появи світла» (порожньо = вимк)
REMINDER_QUIET_PRESETS = (("22:00", "07:00"), ("23:00", "07:00"), ("00:00", "08:00"))
REMINDER_DEFAULTS = {                  # значення за замовчуванням для старих записів access.json
    "enabled": False,
    "groups": [],
    "before_off_min": [15],
    "before_on_min": [15],
    "quiet_enabled": True,
    "quiet_start": "23:00",
    "quiet_end": "07:00",
}
SENT_REMINDERS_KEY = "_sent_reminders"  # секція state.json із ключами вже надісланих нагадувань
INTERVAL_CHOICES = (30, 60, 120, 300)   # швидкий вибір інтервалу перевірки в Адмін-панелі, с
NEW_BADGE_SECONDS = 15 * 60             # скільки трей-іконка лишається жовтою після нового графіка
AUTOSTART_VALUE_NAME = "LoeOutageMonitor"   # значення в HKCU\...\Run


def app_dir() -> str:
    """Каталог з .exe (або з loe_outage_monitor.py при запуску з вихідного коду;
    __file__ лежить у пакеті loe_monitor/, тож піднімаємось на рівень вище)."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def data_dir() -> str:
    """Де лежать config.json, state.json, access.json, history.json і bot.log: каталог із
    LOE_MONITOR_DIR (якщо задано й доступний), інакше — поруч із програмою."""
    custom = os.environ.get(ENV_PREFIX + "MONITOR_DIR", "").strip()
    if custom:
        path = os.path.abspath(os.path.expanduser(custom))
        try:
            os.makedirs(path, exist_ok=True)
            return path
        except OSError:
            pass
    return app_dir()


APP_DIR = app_dir()                  # ресурси (icon.ico) шукаємо поруч із програмою
DATA_DIR = data_dir()
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
LOG_PATH = os.path.join(DATA_DIR, "bot.log")
ACCESS_PATH = os.path.join(DATA_DIR, "access.json")
HISTORY_PATH = os.path.join(DATA_DIR, "history.json")

