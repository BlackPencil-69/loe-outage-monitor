"""Системний трей Windows, фоновий потік перевірок та іконка програми."""
from __future__ import annotations

import os
import threading
import time
import webbrowser

import requests
from PIL import Image, ImageDraw

from . import autostart
from .api_client import LoeApiClient
from .bot_controller import BotController
from .broadcaster import BroadcastNotifier
from .config import Config, ConfigError, save_config_updates
from .constants import (
    ACCESS_PATH, APP_DIR, APP_NAME, HISTORY_PATH, MIN_INTERVAL_SECONDS, NEW_BADGE_SECONDS,
    STATE_PATH,
)
from .history import HistoryStore
from .monitor import OutageMonitor
from .reminders import ReminderWorker
from .storage import AccessRegistry, StateStore
from .telegram_client import TelegramClient, TelegramError
from .utils import kyiv_now, log, resource_path

# Колір статус-бейджа в правому нижньому куті іконки.
BADGE_COLORS = {
    "ok": (0x2E, 0xCC, 0x71, 255),      # 🟢 API відповідає, помилок немає
    "new": (0xF1, 0xC4, 0x0F, 255),     # 🟡 щойно розіслано новий/оновлений графік
    "error": (0xE7, 0x4C, 0x3C, 255),   # 🔴 помилка мережі, API ЛОЕ або Telegram
}
BADGE_OUTLINE = (20, 22, 28, 255)


def make_fallback_icon(size: int = 64) -> Image.Image:
    """Жовта блискавка на темному фоні."""
    k = size / 64.0
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([0, 0, size - 1, size - 1], radius=int(12 * k), fill=(28, 30, 38, 255))
    bolt = [(30, 4), (46, 4), (37, 24), (50, 24), (22, 60), (29, 34), (16, 34)]
    draw.polygon([(x * k, y * k) for x, y in bolt], fill=(255, 205, 0, 255))
    return img


def load_icon_image() -> Image.Image:
    for path in (resource_path("icon.ico"), os.path.join(APP_DIR, "icon.ico")):
        if os.path.isfile(path):
            try:
                with Image.open(path) as im:
                    im.load()
                    return im.convert("RGBA")
            except Exception as exc:
                log.warning("Не вдалося прочитати %s: %s", path, exc)
    log.info("icon.ico не знайдено — використовую згенеровану іконку")
    return make_fallback_icon(64)


def make_status_icon(base: Image.Image, state: str, size: int = 64) -> Image.Image:
    """Базова іконка + круглий статус-бейдж із темною обводкою (правий нижній кут).
    Малюємо в 4× розмірі й зменшуємо — краї бейджа виходять гладкими навіть у 16×16."""
    scale = 4
    big = base.convert("RGBA").resize((size * scale, size * scale), Image.LANCZOS)
    draw = ImageDraw.Draw(big)
    radius = int(size * 0.23 * scale)
    outline = max(scale, int(size * 0.05 * scale))
    margin = int(size * 0.02 * scale)
    cx = cy = size * scale - radius - outline - margin
    draw.ellipse([cx - radius - outline, cy - radius - outline,
                  cx + radius + outline, cy + radius + outline], fill=BADGE_OUTLINE)
    draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius],
                 fill=BADGE_COLORS.get(state, BADGE_COLORS["ok"]))
    return big.resize((size, size), Image.LANCZOS)


def make_icon_file(path: str) -> None:
    make_fallback_icon(256).save(
        path, format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )


class TrayApp:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()        # будить _worker_loop (зміна інтервалу, вихід)
        self._check_lock = threading.Lock()
        self.status = "Запуск…"
        self.icon = None
        self.worker: threading.Thread | None = None
        self.poller: threading.Thread | None = None
        self.reminder_thread: threading.Thread | None = None

        # Стан іконки: «здоров'я» останньої перевірки + таймер жовтого бейджа.
        self._health = "ok"
        self._new_until = 0.0                      # time.monotonic() до якого бейдж жовтий
        self._badge_timer: threading.Timer | None = None
        self._base_icon: Image.Image | None = None
        self._icon_cache: dict = {}

        api = LoeApiClient(cfg.api_url, cfg.site_url, cfg.user_agent)
        tg = TelegramClient(cfg.bot_token, cfg.chat_id)
        self.registry = AccessRegistry(ACCESS_PATH, cfg.admin_id, cfg.chat_id)
        self.history = HistoryStore(HISTORY_PATH)
        self.state = StateStore(STATE_PATH, cfg.state_retention_days)
        self.broadcaster = BroadcastNotifier(tg, api, self.registry)
        self.monitor = OutageMonitor(api, self.broadcaster, self.state,
                                     media_base=cfg.media_base, history=self.history,
                                     watermark=cfg.watermark_text)
        self.reminders = ReminderWorker(self.registry, self.state, tg, self.stop_event)
        self.controller = BotController(tg, self.registry, cfg.interval, self.stop_event,
                                        check_now=self.on_check_now, api=api,
                                        schedule_provider=self.monitor.current_schedule,
                                        monitor=self.monitor, history=self.history,
                                        broadcaster=self.broadcaster,
                                        interval_setter=self.set_interval)

    # ---- іконка зі статус-бейджем ----
    def _badge_state(self) -> str:
        if self._health == "error":
            return "error"
        return "new" if time.monotonic() < self._new_until else "ok"

    def _icon_for(self, state: str) -> Image.Image:
        img = self._icon_cache.get(state)
        if img is None:
            if self._base_icon is None:
                self._base_icon = load_icon_image()
            img = self._icon_cache[state] = make_status_icon(self._base_icon, state)
        return img

    def _refresh_icon(self) -> None:
        icon = self.icon
        if icon is None:
            return
        try:
            icon.icon = self._icon_for(self._badge_state())
        except Exception:
            log.debug("Не вдалося оновити іконку трею", exc_info=True)

    def _arm_badge_timer(self) -> None:
        """Через NEW_BADGE_SECONDS повертає жовтий бейдж у зелений (навіть без нових перевірок)."""
        if self._badge_timer is not None:
            self._badge_timer.cancel()
        timer = threading.Timer(NEW_BADGE_SECONDS + 1, self._refresh_icon)
        timer.daemon = True
        timer.start()
        self._badge_timer = timer

    # ---- статус ----
    @staticmethod
    def _hhmm() -> str:
        return kyiv_now().strftime("%H:%M")

    def set_status(self, text: str) -> None:
        self.status = text
        icon = self.icon
        if icon is None:
            return
        try:
            icon.title = f"{APP_NAME}: {text}"[:127]
            icon.update_menu()
        except Exception:
            pass
        self._refresh_icon()

    def _toast_new_schedule(self) -> None:
        """Локальне сповіщення Windows про новий/оновлений графік. Збій shell-сповіщень
        ніколи не впливає на основний потік."""
        if not self.cfg.desktop_notifications:
            return
        try:
            icon = self.icon
            if icon is None:
                return
            days = ", ".join(d.strftime("%d.%m") for d in self.monitor.last_sent)
            message = f"Опубліковано новий графік на {days}" if days else "Графік відключень оновлено"
            icon.notify(message, APP_NAME)
        except Exception:
            log.debug("Не вдалося показати сповіщення на робочому столі", exc_info=True)

    # ---- перевірка ----
    def run_check(self) -> None:
        if not self._check_lock.acquire(blocking=False):
            log.info("Перевірка вже виконується — пропускаю")
            return
        try:
            self.set_status("Перевіряю…")
            try:
                result = self.monitor.check_once()
                self._health = "ok"
                if result == "sent":
                    self._new_until = time.monotonic() + NEW_BADGE_SECONDS
                    self._arm_badge_timer()
                    self._toast_new_schedule()
                self.set_status(f"Працює, перевірено о {self._hhmm()}")
            except requests.RequestException as exc:
                log.error("Мережева помилка: %s", exc)
                self._health = "error"
                self.set_status(f"Помилка мережі, спроба о {self._hhmm()}")
            except TelegramError as exc:
                log.error("Помилка Telegram: %s", exc)
                self._health = "error"
                self.set_status(f"Помилка Telegram, спроба о {self._hhmm()}")
            except Exception:
                log.exception("Неочікувана помилка під час перевірки")
                self._health = "error"
                self.set_status(f"Помилка (див. bot.log), спроба о {self._hhmm()}")
        finally:
            self._check_lock.release()

    def _worker_loop(self) -> None:
        log.info("Фоновий потік запущено (інтервал %s с)", self.cfg.interval)
        while not self.stop_event.is_set():
            started = time.monotonic()
            self.run_check()
            # Чекаємо до наступної перевірки, але прокидаємось, щойно змінили інтервал
            # (Адмін-панель → ⏱ Інтервал) або вийшли з програми; залишок перераховуємо.
            while not self.stop_event.is_set():
                self.wake_event.clear()
                if self.stop_event.is_set():        # вихід, що спрацював до clear()
                    break
                left = started + self.cfg.interval - time.monotonic()
                if left <= 0:
                    break
                self.wake_event.wait(left)
        log.info("Фоновий потік зупинено")

    def set_interval(self, seconds: int) -> None:
        """Викликається з Адмін-панелі: пише config.json і будить фоновий цикл.
        ConfigError (не вдалося записати файл) піднімається до контролера."""
        seconds = max(MIN_INTERVAL_SECONDS, int(seconds))
        save_config_updates({"CHECK_INTERVAL_SECONDS": seconds})
        self.cfg.interval = seconds
        self.controller.interval = seconds
        log.info("Інтервал перевірки змінено на %s с (з Адмін-панелі)", seconds)
        self.wake_event.set()

    # ---- меню ----
    def on_check_now(self, icon=None, item=None) -> None:
        threading.Thread(target=self.run_check, daemon=True, name="manual-check").start()

    def on_open_site(self, icon=None, item=None) -> None:
        try:
            webbrowser.open(self.cfg.site_url)
        except Exception:
            log.exception("Не вдалося відкрити браузер")

    def _update_menu(self) -> None:
        try:
            if self.icon is not None:
                self.icon.update_menu()
        except Exception:
            pass

    def on_toggle_desktop(self, icon=None, item=None) -> None:
        value = not self.cfg.desktop_notifications
        try:
            save_config_updates({"DESKTOP_NOTIFICATIONS": value})
        except ConfigError as exc:
            log.warning("Не вдалося зберегти DESKTOP_NOTIFICATIONS: %s", exc)
            return
        self.cfg.desktop_notifications = value
        self._update_menu()

    def on_toggle_autostart(self, icon=None, item=None) -> None:
        try:
            autostart.set_enabled(not autostart.is_enabled())
        except OSError as exc:
            log.warning("Не вдалося змінити автозапуск: %s", exc)
        self._update_menu()

    def on_quit(self, icon=None, item=None) -> None:
        log.info("Вихід за запитом користувача")
        self.stop_event.set()
        self.wake_event.set()
        if self._badge_timer is not None:
            self._badge_timer.cancel()
        if self.icon is not None:
            self.icon.stop()

    def _setup(self, icon) -> None:
        icon.visible = True
        self.worker = threading.Thread(target=self._worker_loop, daemon=True, name="monitor-worker")
        self.worker.start()
        self.poller = threading.Thread(target=self.controller.run, daemon=True, name="bot-commands")
        self.poller.start()
        self.reminder_thread = threading.Thread(target=self.reminders.run, daemon=True,
                                                name="reminders")
        self.reminder_thread.start()

    def run(self) -> None:
        import pystray  # імпорт тут, щоб модуль можна було тестувати без GUI

        try:                              # .exe перенесли → запис автозапуску вказував би в нікуди
            if autostart.refresh():
                log.info("Автозапуск: шлях у реєстрі оновлено")
        except Exception:
            log.debug("Не вдалося перевірити автозапуск", exc_info=True)

        items = [
            pystray.MenuItem(lambda item: self.status, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Перевірити зараз", self.on_check_now),
            pystray.MenuItem("Відкрити сайт", self.on_open_site),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Сповіщення на робочому столі", self.on_toggle_desktop,
                             checked=lambda item: self.cfg.desktop_notifications),
        ]
        if autostart.is_supported():
            items.append(pystray.MenuItem("Запускати разом із Windows", self.on_toggle_autostart,
                                          checked=lambda item: autostart.is_enabled()))
        items += [pystray.Menu.SEPARATOR, pystray.MenuItem("Вихід", self.on_quit)]

        self.icon = pystray.Icon("loe_outage_monitor", self._icon_for(self._badge_state()),
                                 APP_NAME, pystray.Menu(*items))
        self.icon.run(self._setup)       # блокує головний потік до виходу
        self.stop_event.set()
        self.wake_event.set()
        if self.worker is not None and self.worker.is_alive():
            self.worker.join(timeout=3)

