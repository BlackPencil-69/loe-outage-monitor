"""Керування ботом у Telegram: запити доступу, адмін-панель, групи, /grafik, /stats, /broadcast."""
from __future__ import annotations

import html
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import requests

from .constants import (
    ADMIN_COMMANDS, ALL_GROUPS, BOT_COMMANDS, BROADCAST_COMMAND, CAPTION_LIMIT,
    ANONYMOUS_ADMIN_ID, GRAFIK_POOL_WORKERS, GRAFIK_QUEUE_LIMIT, GRAFIK_REFRESH_COOLDOWN, INTERVAL_CHOICES, MESSAGE_LIMIT,
    PANEL_LIST_LIMIT, REMINDER_OFF_CHOICES, REMINDER_ON_CHOICES, REMINDER_QUIET_PRESETS,
    REMINDERS_COMMAND, SCHEDULE_ALIASES, SCHEDULE_COMMAND, SCHEDULE_COOLDOWN, STATS_COMMAND,
    STATS_COOLDOWN, STATS_PERIODS,
)
from .diff_engine import build_schedule_text, visible_len
from .history import outage_minutes_by_group
from .parser import is_gpv_image
from .reports import build_balance_text, build_stats_text, ua_plural
from .storage import AccessRegistry, display_name, fmt_person
from .telegram_client import TelegramClient, TelegramError, TelegramNotifier, photo_fits_telegram
from .utils import kyiv_now, log

PUBLIC_CALLBACKS = ("gr", "st")      # кнопки /grafik та /stats: доступні всім схваленим і групам


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _kb(*rows) -> dict:
    return {"inline_keyboard": [list(r) for r in rows]}


class BotController:
    """Long polling getUpdates у власному потоці.

    Приватні чати: запит доступу (/start) для нових, адмін-панель для ADMIN_ID,
    /grafik — поточний графік (офіційна мобільна картинка ЛОЕ + «Заплановані відключення:») з інлайн-кнопками
    (Сьогодні / Завтра / Баланс годин / Оновити), /stats — статистика відключень за 7/30 днів;
    обидві — для користувачів з доступом. /broadcast (і кнопка «📢 Оголошення») — розсилка
    оголошення адміном: текст/фото → прев'ю → підтвердження → фонова розсилка.
    Групи/канали: хто б не додав бота (користувач, адмін чи анонімний адмін групи), він НЕ виходить
    і НЕ підключається сам — чат потрапляє в `access.json["pending_groups"]`, а адмін отримує
    запит з кнопками ✅ Прийняти (`okg:`) / ❌ Відхилити (`nog:`; бот виходить із чату). Поки
    запит не схвалено, у чат нічого не розсилається, а команди ігноруються. У підключених
    групах і каналах працюють ЛИШЕ автоматична розсилка графіків та команда /grafik
    (з кнопками Сьогодні / Завтра / Баланс годин / Оновити); /stats, /reminders тощо — лише в приваті.

    /reminders — персональні нагадування перед вимкненням/увімкненням світла (меню кнопок,
    префікс callback `rem:`), доступні всім, хто має доступ (адмін теж).
    Адмін-панель: запити та картки груп, швидка зміна інтервалу перевірки.

    Необов'язкові залежності: `monitor` (OutageMonitor — кнопки /grafik), `history`
    (HistoryStore — /stats), `broadcaster` (BroadcastNotifier — /broadcast),
    `interval_setter(секунди)` (TrayApp.set_interval — кнопка «⏱ Інтервал»)."""

    def __init__(self, tg: TelegramClient, registry: AccessRegistry, interval: int,
                 stop_event: threading.Event, check_now=None,
                 api=None, schedule_provider=None, monitor=None, history=None,
                 broadcaster=None, interval_setter=None, clock=kyiv_now) -> None:
        self.tg, self.registry, self.interval = tg, registry, interval
        self.interval_setter = interval_setter
        self.stop_event, self.check_now = stop_event, check_now
        self.api, self.schedule_provider = api, schedule_provider
        self.monitor, self.history, self.broadcaster, self.clock = monitor, history, broadcaster, clock
        self._offset: int | None = None
        self._awaiting_id = False
        self._username = ""                       # @username бота (з getMe), малими літерами
        self._sched_lock = threading.Lock()
        self._sched_last: dict = {}               # chat_id → час останнього /grafik (monotonic)
        self._cd_last: dict = {}                  # ключ → час останньої дії з кулдауном (Оновити, /stats)
        self._split_msgs: dict = {}               # (chat_id, message_id) → фото, чиї деталі пішли окремо
        # Кнопки gr:* виконуються в обмеженому пулі (а не «потік на кожне натискання»):
        # серія кліків у великій групі не породжує десятків потоків і паралельних рендерів.
        self._gr_pool = ThreadPoolExecutor(max_workers=GRAFIK_POOL_WORKERS,
                                           thread_name_prefix="grafik-callback")
        self._gr_pending = 0                      # завдань у черзі + у роботі (під _sched_lock)
        # FSM розсилки: None | "await" (чекаємо текст/фото) | "preview" (чекаємо підтвердження)
        self._bc_lock = threading.Lock()
        self._bc_state: str | None = None
        self._bc_draft: dict | None = None
        self._bc_seq = 0
        self._bc_sending = False

    # ---- цикл опитування ----
    def run(self) -> None:
        log.info("Прийом команд Telegram запущено (адмін ID %s)", self.registry.admin_id)
        try:
            self.tg.delete_webhook()      # webhook блокує getUpdates (409)
        except Exception as exc:
            log.warning("deleteWebhook: %s", exc)
        self._register_commands()
        delay = 0
        while not self.stop_event.is_set():
            try:
                updates = self.tg.get_updates(self._offset)
                delay = 0
            except TelegramError as exc:
                log.warning("getUpdates: %s", exc)
                delay = 10 if exc.status == 409 else min(max(delay * 2, 5), 60)
                if self.stop_event.wait(delay):
                    break
                continue
            except requests.RequestException as exc:
                log.warning("getUpdates (мережа): %s", exc)
                delay = min(max(delay * 2, 5), 60)
                if self.stop_event.wait(delay):
                    break
                continue
            except Exception:
                log.exception("Неочікувана помилка getUpdates")
                if self.stop_event.wait(10):
                    break
                continue
            for upd in updates:
                self._offset = upd["update_id"] + 1
                try:
                    self.handle_update(upd)
                except Exception:
                    log.exception("Помилка обробки оновлення Telegram")
        self._gr_pool.shutdown(wait=False, cancel_futures=True)
        log.info("Прийом команд Telegram зупинено")

    def handle_update(self, upd: dict) -> None:
        if upd.get("message"):
            self._on_message(upd["message"])
        elif upd.get("callback_query"):
            self._on_callback(upd["callback_query"])
        elif upd.get("my_chat_member"):
            self._on_my_chat_member(upd["my_chat_member"])

    def _register_commands(self) -> None:
        """Реєструє меню команд (кнопка «Menu» біля поля введення) і запам'ятовує @username бота.
        Помилки не критичні — бот працює й без меню."""
        try:
            self.tg.set_my_commands(BOT_COMMANDS)
            log.info("Меню команд оновлено: %s", ", ".join("/" + c for c, _ in BOT_COMMANDS))
        except (TelegramError, requests.RequestException) as exc:
            log.warning("setMyCommands: %s", exc)
        try:                                      # /broadcast — лише в меню чату адміна
            self.tg.set_my_commands(ADMIN_COMMANDS, scope={
                "type": "chat", "chat_id": self.registry.admin_id})
        except Exception as exc:
            log.info("setMyCommands (адмін): %s", exc)
        try:
            me = self.tg.get_me().get("result") or {}
            self._username = str(me.get("username") or "").lower()
        except (TelegramError, requests.RequestException) as exc:
            log.info("getMe: %s", exc)

    # ---- допоміжне ----
    def _safe_send(self, chat_id, text: str, markup: dict | None = None) -> bool:
        try:
            self.tg.send_message(text, chat_id=chat_id, reply_markup=markup)
            return True
        except (TelegramError, requests.RequestException) as exc:
            log.warning("Не вдалося надіслати повідомлення в %s: %s", chat_id, exc)
            return False

    def _notify_admin(self, text: str, markup: dict | None = None) -> bool:
        return self._safe_send(self.registry.admin_id, text, markup)

    def _show(self, chat_id, message_id, text: str, markup: dict | None = None) -> None:
        """Оновлює повідомлення панелі на місці (або шле нове, якщо не вийшло)."""
        if message_id is not None:
            try:
                self.tg.edit_message_text(chat_id, message_id, text, reply_markup=markup)
                return
            except TelegramError as exc:
                if "not modified" in exc.description.lower():
                    return
                log.info("editMessageText не вдалося (%s) — надсилаю нове повідомлення", exc)
            except requests.RequestException as exc:
                log.info("editMessageText (мережа): %s", exc)
        self._safe_send(chat_id, text, markup)

    # ---- екрани адмін-панелі ----
    def _main_screen(self) -> tuple:
        c = self.registry.counts()
        notify_on = self.registry.admin_notify
        text = (
            "🛠 <b>Адмін-панель</b>\n\n"
            f"👤 Користувачів з доступом: <b>{c['users']}</b>\n"
            f"📨 Запитів на доступ: <b>{c['pending']}</b>\n"
            f"💬 Груп/каналів: <b>{c['groups']}</b>"
            + (f" · 📨 запитів від груп: <b>{c['pending_groups']}</b>" if c["pending_groups"] else "") + "\n"
            f"🔔 Мої сповіщення: <b>{'увімкнено' if notify_on else 'вимкнено'}</b>\n"
            f"⏱ Перевірка графіка кожні <b>{self.interval} с</b>"
        )
        rows = [
            [_btn(f"📨 Запити ({c['pending']})", "pend"),
             _btn(f"👤 Користувачі ({c['users']})", "users")],
            [_btn(f"💬 Групи ({c['groups']})" + (f" · 📨 {c['pending_groups']}" if c["pending_groups"] else ""),
                   "groups"), _btn("➕ Додати за ID", "add")],
            [_btn("📢 Оголошення", "bc")],
        ]
        if self.interval_setter is not None:
            rows.append([_btn(f"⏱ Інтервал ({self.interval} с)", "iv")])
        rows.append([_btn("🔕 Вимкнути мої сповіщення" if notify_on else "🔔 Увімкнути мої сповіщення",
                          "tgl")])
        if self.check_now is not None:
            rows.append([_btn("🔄 Перевірити графік зараз", "chk")])
        return text, _kb(*rows)

    def _pending_screen(self) -> tuple:
        pending = self.registry.data["pending"]
        back = [_btn("⬅️ Назад", "main")]
        if not pending:
            return "📨 <b>Запити на доступ</b>\n\nНових запитів немає.", _kb(back)
        lines, rows = ["📨 <b>Запити на доступ</b>\n"], []
        for uid, rec in list(pending.items())[:PANEL_LIST_LIMIT]:
            lines.append(f"• {fmt_person(uid, rec)}")
            label = str(rec.get("name") or uid)[:18]
            rows.append([_btn(f"✅ {label}", f"ok:{uid}"), _btn(f"❌ {label}", f"no:{uid}")])
        if len(pending) > PANEL_LIST_LIMIT:
            lines.append(f"\n…та ще {len(pending) - PANEL_LIST_LIMIT}")
        rows.append(back)
        return "\n".join(lines), _kb(*rows)

    def _users_screen(self) -> tuple:
        users = self.registry.data["users"]
        back = [_btn("⬅️ Назад", "main")]
        if not users:
            return ("👤 <b>Користувачі з доступом</b>\n\nПоки нікого. Додайте за ID або "
                    "схваліть запит.", _kb(back))
        lines, rows = ["👤 <b>Користувачі з доступом</b>\n"], []
        for uid, rec in list(users.items())[:PANEL_LIST_LIMIT]:
            mark = " ⚠️ неактивний" if rec.get("inactive") else ""
            lines.append(f"• {fmt_person(uid, rec)}{mark}")
            rows.append([_btn(f"🗑 {str(rec.get('name') or uid)[:28]}", f"rm:{uid}")])
        if len(users) > PANEL_LIST_LIMIT:
            lines.append(f"\n…та ще {len(users) - PANEL_LIST_LIMIT}")
        lines.append("\n⚠️ — бот заблоковано або користувач не натискав /start; "
                     "сповіщення відновляться після його /start.")
        rows.append(back)
        return "\n".join(lines), _kb(*rows)

    @staticmethod
    def _chat_kind(rec: dict) -> str:
        return {"channel": "канал", "supergroup": "супергрупа", "group": "група"}.get(
            rec.get("type"), "чат")

    @staticmethod
    def _added_by_text(rec: dict) -> str:
        uid = rec.get("added_by")
        if uid == ANONYMOUS_ADMIN_ID:
            return "анонімний адміністратор групи"
        name = html.escape(str(rec.get("added_by_name") or "")).strip()
        who = f"{name} " if name else ""
        return f"{who}<code>{uid}</code>" if uid else "невідомо"

    def _group_request_text(self, cid, rec: dict) -> str:
        title = html.escape(str(rec.get("title") or cid))
        return (f"📨 <b>Запит на підключення {self._chat_kind(rec)}</b>\n\n"
                f"«{title}»\nID: <code>{cid}</code>\nДодав бота: {self._added_by_text(rec)}\n\n"
                "Поки ви не підтвердите, бот нічого туди не надсилає й ігнорує команди.")

    def _groups_screen(self) -> tuple:
        groups = self.registry.data["groups"]
        pending = self.registry.data["pending_groups"]
        back = [_btn("⬅️ Назад", "main")]
        lines = ["💬 <b>Групи та канали</b>\n"]
        rows = []
        if pending:
            lines.append(f"📨 <b>Запити на підключення ({len(pending)}):</b>")
            for cid, rec in list(pending.items())[:PANEL_LIST_LIMIT]:
                title = html.escape(str(rec.get("title") or cid))
                lines.append(f"• {title} — <code>{cid}</code> · {self._chat_kind(rec)}\n"
                             f"   додав: {self._added_by_text(rec)}")
                label = str(rec.get("title") or cid)[:14]
                rows.append([_btn(f"✅ {label}", f"okg:{cid}"), _btn(f"❌ {label}", f"nog:{cid}")])
            if len(pending) > PANEL_LIST_LIMIT:
                lines.append(f"…та ще {len(pending) - PANEL_LIST_LIMIT}")
            lines.append("")
        lines.append("<b>Підключені:</b>")
        if groups:
            for cid, rec in list(groups.items())[:PANEL_LIST_LIMIT]:
                title = html.escape(str(rec.get("title") or cid))
                lines.append(f"• {title} — <code>{cid}</code>")
                rows.append([_btn(f"💬 {str(rec.get('title') or cid)[:28]}", f"gc:{cid}")])
        else:
            lines.append("Жодної групи не підключено.")
        lines.append("\nЩоб підключити групу чи канал, додайте туди бота (для каналу — як "
                     "адміністратора з правом публікації). Бот нічого не робитиме, доки ви не "
                     "натиснете ✅ Прийняти у запиті. У підключених чатах працюють лише "
                     "автоматична розсилка графіків і команда /grafik.")
        rows.append(back)
        return "\n".join(lines), _kb(*rows)

    def _group_card_screen(self, cid: str) -> tuple:
        back = [_btn("⬅️ Назад", "groups")]
        rec = self.registry.data["groups"].get(cid)
        if rec is None:
            return "Групу вже прибрано.", _kb(back)
        title = html.escape(str(rec.get("title") or cid))
        text = (f"💬 <b>{title}</b>\nID: <code>{cid}</code> · {self._chat_kind(rec)}\n"
                f"Додав: {self._added_by_text(rec)}\n\n"
                "Сюди надходять нові й оновлені графіки; працює команда /grafik з кнопками.")
        return text, _kb([_btn("🗑 Відключити групу", f"rg:{cid}")], back)

    def _interval_screen(self) -> tuple:
        text = (f"⏱ <b>Інтервал перевірки</b>\n\nЗараз: <b>{self.interval} с</b>. Нове значення "
                f"зберігається в config.json і діє одразу, без перезапуску.")
        row = [_btn(("✅ " if v == self.interval else "") + f"{v} с", f"ivs:{v}")
               for v in INTERVAL_CHOICES]
        return text, _kb(row, [_btn("⬅️ Назад", "main")])

    def _set_interval(self, arg: str, chat_id, message_id) -> str:
        try:
            value = int(arg)
        except ValueError:
            return ""
        if value not in INTERVAL_CHOICES or self.interval_setter is None:
            return ""
        try:
            self.interval_setter(value)
        except Exception as exc:
            log.warning("Не вдалося змінити інтервал: %s", exc)
            return "⚠️ Не вдалося зберегти config.json"
        self.interval = value
        self._show(chat_id, message_id, *self._interval_screen())
        return f"⏱ {value} с"

    def _send_panel(self, chat_id) -> None:
        text, markup = self._main_screen()
        self._safe_send(chat_id, text, markup)

    # ---- повідомлення ----
    def _on_message(self, msg: dict) -> None:
        chat = msg.get("chat") or {}
        if msg.get("migrate_to_chat_id"):
            self.registry.migrate_chat(chat.get("id"), msg["migrate_to_chat_id"])
            return
        text = (msg.get("text") or "").strip()
        raw_cmd, _, arg = text.partition(" ")
        cmd, bot_name = "", ""
        if raw_cmd.startswith("/"):
            cmd, _, bot_name = raw_cmd.lower().partition("@")
        is_schedule = cmd in ("/" + SCHEDULE_COMMAND, *("/" + a for a in SCHEDULE_ALIASES))
        is_stats = cmd == "/" + STATS_COMMAND
        is_reminders = cmd == "/" + REMINDERS_COMMAND
        if chat.get("type") != "private":
            # У групах бот лише розсилає графіки; єдина команда — /grafik, і лише в ПІДКЛЮЧЕНИХ
            # чатах (запит у pending_groups ігнорується повністю). Не для команди, адресованої
            # іншому боту: /grafik@other_bot.
            if (is_schedule and self.registry.has_group(chat.get("id"))
                    and (not bot_name or not self._username or bot_name == self._username)):
                self._request_schedule(chat["id"])
            return
        user = msg.get("from") or {}
        if not user.get("id") or user.get("is_bot"):
            return
        if cmd and cmd != "/" + BROADCAST_COMMAND and self.registry.is_admin(user["id"]):
            # Будь-яка інша команда (/grafik, /stats, /reminders …) виходить зі станів
            # «чекаю ID» і «чекаю текст оголошення» — наступне повідомлення не стане чернеткою.
            self._awaiting_id = False
            self._bc_reset()
        if is_schedule:
            self._schedule_message(chat["id"], user)
            return
        if is_stats:
            self._stats_message(chat["id"], user)
            return
        if is_reminders:
            self._reminders_message(chat["id"], user)
            return
        if self.registry.is_admin(user["id"]):
            self._admin_message(chat["id"], cmd, arg.strip(), text, msg)
        else:
            self._user_message(chat["id"], user, cmd)

    # ---- /schedule: поточний графік ----
    def _schedule_message(self, chat_id, user: dict) -> None:
        uid = user["id"]
        if not self.registry.is_allowed(uid):
            self._safe_send(chat_id, "Щоб отримати доступ до графіка, натисніть /start.")
            return
        if not self.registry.is_admin(uid):
            self.registry.touch_user(uid, display_name(user), user.get("username") or "")
        self._request_schedule(chat_id)

    def _request_schedule(self, chat_id) -> None:
        """Запускає відповідь у окремому потоці (запит до API та завантаження фото не
        мають блокувати прийом команд). Захист від спаму: не частіше за SCHEDULE_COOLDOWN."""
        key, now = str(chat_id), time.monotonic()
        with self._sched_lock:
            last = self._sched_last.get(key)
            if last is not None and now - last < SCHEDULE_COOLDOWN:
                return
            self._sched_last[key] = now
        threading.Thread(target=self._send_schedule, args=(chat_id,), daemon=True,
                         name="schedule-reply").start()

    def _send_schedule(self, chat_id) -> None:
        provider = self.schedule_provider or (
            self.monitor.current_schedule if self.monitor is not None else None)
        if provider is None or self.api is None:
            self._safe_send(chat_id, "ℹ️ Команда зараз недоступна.")
            return
        try:
            p = provider()
        except (requests.RequestException, ValueError) as exc:
            log.warning("/grafik: не вдалося отримати графік: %s", exc)
            self._safe_send(chat_id, "⚠️ Не вдалося отримати графік із сайту Львівобленерго. "
                                     "Спробуйте трохи пізніше.")
            return
        except Exception:
            log.exception("/grafik: неочікувана помилка")
            self._safe_send(chat_id, "⚠️ Не вдалося отримати графік. Спробуйте трохи пізніше.")
            return
        if not p:
            self._safe_send(chat_id, "ℹ️ Опублікованого графіка відключень зараз немає.")
            return
        title, details = build_schedule_text(p["date"], p["groups"],
                                             p["text"] if not p["groups"] else "")
        # Кнопки навігації є лише коли підключено monitor (інакше — як раніше, без клавіатури).
        extra = {"reply_markup": self._grafik_keyboard(p["date"])} if self.monitor is not None else {}
        try:
            message_id = TelegramNotifier(self.tg.bind(chat_id), self.api).send(
                p["image_url"], title, details, image=p.get("png"), **extra)
        except (TelegramError, requests.RequestException) as exc:
            log.warning("/grafik: не вдалося надіслати відповідь у %s: %s", chat_id, exc)
            return
        if extra and message_id is not None and self._split_caption(p, title, details):
            self._mark_split(chat_id, message_id)

    # ---- /grafik: інтерактивна навігація (кнопки gr:*) ----
    @staticmethod
    def _grafik_keyboard(day: date) -> dict:
        iso = day.isoformat()
        return _kb(
            [_btn("📅 Сьогодні", "gr:today"), _btn("📆 Завтра", "gr:tomorrow")],
            [_btn("📊 Баланс годин", f"gr:bal:{iso}"), _btn("🔄 Оновити", f"gr:ref:{iso}")],
        )

    @staticmethod
    def _has_photo(p: dict) -> bool:
        return p.get("png") is not None or is_gpv_image(p.get("image_url"))

    def _split_caption(self, p: dict, title: str, details: str) -> bool:
        """True — підпис не влізе в фото, тож деталі підуть окремим повідомленням."""
        caption = f"{title}\n\n{details}" if details else title
        return self._has_photo(p) and visible_len(caption) > CAPTION_LIMIT

    def _mark_split(self, chat_id, message_id: int) -> None:
        with self._sched_lock:
            self._split_msgs[(str(chat_id), message_id)] = True
            while len(self._split_msgs) > 300:
                self._split_msgs.pop(next(iter(self._split_msgs)))

    def _is_split(self, chat_id, message_id) -> bool:
        with self._sched_lock:
            return (str(chat_id), message_id) in self._split_msgs

    def _cooldown_left(self, key: str, seconds: float) -> int:
        """0 — дію дозволено (і час зафіксовано); інакше скільки секунд лишилось чекати."""
        now = time.monotonic()
        with self._sched_lock:
            last = self._cd_last.get(key)
            if last is not None and now - last < seconds:
                return max(1, int(seconds - (now - last) + 0.999))
            self._cd_last[key] = now
            return 0

    def _today(self) -> date:
        return self.monitor.today() if self.monitor is not None else self.clock().date()

    def _strip_keyboard(self, chat_id, message_id) -> None:
        try:
            self.tg.edit_message_reply_markup(chat_id, message_id)
        except (TelegramError, requests.RequestException) as exc:
            log.info("Не вдалося прибрати клавіатуру (%s/%s): %s", chat_id, message_id, exc)

    def _start_grafik_callback(self, cb_id: str, chat_id, msg: dict, arg: str) -> None:
        """Кнопки gr:*. Callback закривається ОДРАЗУ (зникає «годинник» на кнопці), а запит до
        API та рендер PNG виконуються в пулі `_gr_pool` — long polling не блокується.
        Синхронно (без мережі) відсікаються лише «Оновити» під кулдауном і переповнена черга:
        для них toast ще можна показати. Решта повідомлень («графік не опубліковано», помилки)
        після відповіді на callback доставляються коротким повідомленням у чат."""
        check_cooldown = True
        if arg.startswith("ref:"):
            wait = self._cooldown_left(f"ref:{chat_id}", GRAFIK_REFRESH_COOLDOWN)
            if wait:
                self._answer(cb_id, f"⏳ Оновлювати можна раз на {GRAFIK_REFRESH_COOLDOWN} с — "
                                    f"зачекайте {wait} с.")
                return
            check_cooldown = False                # кулдаун уже зафіксовано тут
        with self._sched_lock:
            if self._gr_pending >= GRAFIK_QUEUE_LIMIT:
                busy = True
            else:
                busy = False
                self._gr_pending += 1
        if busy:
            self._answer(cb_id, "⏳ Забагато запитів. Спробуйте за кілька секунд.")
            return
        self._answer(cb_id)                       # одразу, ДО генерації графіка
        try:
            self._gr_pool.submit(self._grafik_worker, chat_id, msg, arg, check_cooldown)
        except RuntimeError:                      # пул зупинено (вимкнення програми)
            with self._sched_lock:
                self._gr_pending -= 1

    def _grafik_worker(self, chat_id, msg: dict, arg: str, check_cooldown: bool = True) -> None:
        notice = ""
        try:
            toast, _alert = self._grafik_action(chat_id, msg, arg, check_cooldown)
            if toast and toast != "🔄 Оновлено":
                notice = toast
        except (requests.RequestException, ValueError) as exc:
            log.warning("gr:%s: не вдалося отримати графік: %s", arg, exc)
            notice = "⚠️ Не вдалося отримати графік. Спробуйте трохи пізніше."
        except Exception:
            log.exception("gr:%s: неочікувана помилка", arg)
            notice = "⚠️ Сталася помилка. Спробуйте трохи пізніше."
        finally:
            with self._sched_lock:
                self._gr_pending -= 1
        # Той самий відлуній не частіше ніж раз на 10 с на чат: щоб серія кліків не спамила групу.
        if notice and not self._cooldown_left(f"grn:{chat_id}:{notice}", 10):
            self._safe_send(chat_id, notice)

    def _grafik_action(self, chat_id, msg: dict, arg: str, check_cooldown: bool = True) -> tuple:
        """→ (текст toast, show_alert). Дії: today | tomorrow | bal:ДАТА | ref:ДАТА.
        `check_cooldown=False` — кулдаун «Оновити» вже перевірено в `_start_grafik_callback`."""
        if self.monitor is None or self.api is None:
            return "ℹ️ Кнопки зараз недоступні.", False
        mode, _, param = arg.partition(":")
        today = self._today()
        if mode == "today":
            target, force = today, False
        elif mode == "tomorrow":
            target, force = today + timedelta(days=1), False
        elif mode in ("bal", "ref"):
            try:
                target = date.fromisoformat(param)
            except ValueError:
                return "⚠️ Некоректна дата в кнопці.", False
            force = mode == "ref"
        else:
            return "", False

        if mode == "ref" and check_cooldown:       # захист API від флуду: 1 раз / 10 с на чат
            wait = self._cooldown_left(f"ref:{chat_id}", GRAFIK_REFRESH_COOLDOWN)
            if wait:
                return f"⏳ Оновлювати можна раз на {GRAFIK_REFRESH_COOLDOWN} с — зачекайте {wait} с.", False

        p = self.monitor.schedule_for_date(target, force=force, render=mode != "bal")
        if p is None:
            if mode == "tomorrow":
                return "ℹ️ Графік на завтра ще не опубліковано.", False
            if mode == "today":
                return "ℹ️ Графік на сьогодні ще не опубліковано.", False
            return f"ℹ️ Графіка на {target:%d.%m.%Y} в API вже немає.", False

        if mode == "bal":
            if not p["groups"]:
                return "ℹ️ Для цієї дати немає даних по групах.", False
            self._present_balance(chat_id, msg, p)
            return "", False
        self._present_schedule(chat_id, msg, p)
        return ("🔄 Оновлено", False) if mode == "ref" else ("", False)

    def _present_schedule(self, chat_id, msg: dict, p: dict) -> None:
        """Показує графік `p`: редагує поточне фото на місці (editMessageMedia), а якщо
        це неможливо (повідомлення текстове/документ, підпис задовгий, деталі раніше пішли
        окремо) — надсилає нове й прибирає кнопки зі старого, щоб не було двох клавіатур."""
        title, details = build_schedule_text(p["date"], p["groups"],
                                             p["text"] if not p["groups"] else "")
        kb = self._grafik_keyboard(p["date"])
        png, old_id = p.get("png"), msg.get("message_id")
        caption = f"{title}\n\n{details}" if details else title

        if (old_id is not None and msg.get("photo") and png is not None
                and visible_len(caption) <= CAPTION_LIMIT
                and not self._is_split(chat_id, old_id) and photo_fits_telegram(png)):
            try:
                self.tg.edit_message_media(old_id, png, "grafik.png", caption,
                                           chat_id=chat_id, reply_markup=kb)
                return
            except TelegramError as exc:
                if "not modified" in exc.description.lower():
                    return
                log.info("editMessageMedia не вдалося (%s) — надсилаю нове повідомлення", exc)
            except requests.RequestException as exc:
                log.info("editMessageMedia (мережа): %s", exc)
        elif (old_id is not None and not msg.get("photo") and not msg.get("document")
                and not self._has_photo(p) and visible_len(caption) <= MESSAGE_LIMIT):
            self._show(chat_id, old_id, caption, kb)          # текст → текст, на місці
            return

        new_id = TelegramNotifier(self.tg.bind(chat_id), self.api).send(
            p["image_url"], title, details, image=png, reply_markup=kb)
        if new_id is not None and self._split_caption(p, title, details):
            self._mark_split(chat_id, new_id)
        if old_id is not None:
            self._strip_keyboard(chat_id, old_id)

    def _present_balance(self, chat_id, msg: dict, p: dict) -> None:
        """«Баланс годин»: підпис фото замінюється компактним зведенням (графік лишається),
        для текстового повідомлення редагується текст. «Сьогодні»/«Завтра»/«Оновити»
        повертають звичайний вигляд."""
        text = build_balance_text(p["date"], outage_minutes_by_group(p["groups"]))
        kb = self._grafik_keyboard(p["date"])
        old_id = msg.get("message_id")
        if old_id is not None and (msg.get("photo") or msg.get("document")):
            if visible_len(text) <= CAPTION_LIMIT:
                try:
                    self.tg.edit_message_caption(chat_id, old_id, text, reply_markup=kb)
                    return
                except TelegramError as exc:
                    if "not modified" in exc.description.lower():
                        return
                    log.info("editMessageCaption не вдалося (%s) — надсилаю окремо", exc)
                except requests.RequestException as exc:
                    log.info("editMessageCaption (мережа): %s", exc)
            self._safe_send(chat_id, text, kb)
            return
        self._show(chat_id, old_id, text, kb)

    # ---- /stats: статистика відключень ----
    @staticmethod
    def _stats_keyboard() -> dict:
        return _kb([_btn("📊 За 7 днів", "st:7"), _btn("📈 За 30 днів", "st:30")])

    def _stats_screen(self, days: int) -> tuple:
        window = self.history.window(days, self._today())
        return build_stats_text(days, window), self._stats_keyboard()

    def _stats_message(self, chat_id, user: dict) -> None:
        uid = user["id"]
        if not self.registry.is_allowed(uid):
            self._safe_send(chat_id, "Щоб отримати доступ до статистики, натисніть /start.")
            return
        if not self.registry.is_admin(uid):
            self.registry.touch_user(uid, display_name(user), user.get("username") or "")
        self._request_stats(chat_id)

    def _request_stats(self, chat_id) -> None:
        if self.history is None:
            self._safe_send(chat_id, "ℹ️ Статистика зараз недоступна.")
            return
        if self._cooldown_left(f"stats:{chat_id}", STATS_COOLDOWN):
            return
        self._safe_send(chat_id, *self._stats_screen(STATS_PERIODS[0]))

    def _stats_callback(self, chat_id, message_id, arg: str) -> str:
        if self.history is None:
            return "ℹ️ Статистика недоступна."
        try:
            days = int(arg)
        except ValueError:
            return ""
        if days not in STATS_PERIODS:
            return ""
        self._show(chat_id, message_id, *self._stats_screen(days))
        return ""

    # ---- /reminders: персональні нагадування (кнопки rem:*) ----
    @staticmethod
    def _fmt_mins(values, empty: str = "вимк") -> str:
        return ", ".join(f"{v} хв" for v in values) if values else empty

    def _reminders_message(self, chat_id, user: dict) -> None:
        uid = user["id"]
        if not self.registry.is_allowed(uid):
            self._safe_send(chat_id, "Щоб користуватись нагадуваннями, натисніть /start.")
            return
        if not self.registry.is_admin(uid):
            self.registry.touch_user(uid, display_name(user), user.get("username") or "")
        self._safe_send(chat_id, *self._rem_main_screen(uid))

    def _rem_main_screen(self, uid) -> tuple:
        p = self.registry.get_reminders(uid)
        night = f"{p['quiet_start']}–{p['quiet_end']}"
        text = (
            "🔔 <b>Нагадування про світло</b>\n\n"
            f"Статус: <b>{'увімкнено' if p['enabled'] else 'вимкнено'}</b>\n"
            f"Черги: <b>{', '.join(p['groups']) if p['groups'] else 'не обрано'}</b>\n"
            f"До відключення: <b>{self._fmt_mins(p['before_off_min'])}</b>\n"
            f"До появи світла: <b>{self._fmt_mins(p['before_on_min'])}</b>\n"
            f"Нічний режим: <b>{night if p['quiet_enabled'] else 'вимкнено'}</b>"
        )
        if p["enabled"] and not p["groups"]:
            text += "\n\n⚠️ Оберіть хоча б одну чергу — інакше нагадувань не буде."
        rows = [
            [_btn(f"🔔 Нагадування: {'Увімк' if p['enabled'] else 'Вимк'}", "rem:tgl")],
            [_btn("⚡ Обрати черги (1.1–6.2)", "rem:grp")],
            [_btn(f"⏰ До відключення: {self._fmt_mins(p['before_off_min'])}", "rem:off")],
            [_btn(f"💡 До появи світла: {self._fmt_mins(p['before_on_min'])}", "rem:on")],
            [_btn(f"🌙 Нічний режим ({night}): {'Увімк' if p['quiet_enabled'] else 'Вимк'}",
                  "rem:qt")],
        ]
        return text, _kb(*rows)

    def _rem_screen(self, uid, name: str) -> tuple:
        back = [_btn("⬅️ Назад", "rem:main")]
        p = self.registry.get_reminders(uid)
        if name == "grp":                       # сітка 4×3 з мультивибором черг
            chosen = set(p["groups"])
            btns = [_btn(("✅ " if g in chosen else "") + g, f"rem:g:{g}") for g in ALL_GROUPS]
            rows = [btns[i:i + 4] for i in range(0, len(btns), 4)]
            text = ("⚡ <b>Ваші черги</b>\n\nНатискайте, щоб додати чи прибрати чергу. Можна "
                    "кілька, наприклад 3.1 (дім) і 5.2 (робота).")
            return text, _kb(*rows, back)
        if name == "off":                       # мультивибір
            chosen = set(p["before_off_min"])
            row = [_btn(("✅ " if v in chosen else "") + f"{v} хв", f"rem:o:{v}")
                   for v in REMINDER_OFF_CHOICES]
            text = ("⏰ <b>Нагадування перед відключенням</b>\n\nЗа скільки хвилин попереджати. "
                    "Можна обрати кілька значень.")
            return text, _kb(row, back)
        if name == "on":                        # один варіант: Вимк / 10 / 15
            cur = p["before_on_min"]
            row = [_btn(("✅ " if not cur else "") + "Вимк", "rem:n:0")]
            row += [_btn(("✅ " if cur == [v] else "") + f"{v} хв", f"rem:n:{v}")
                    for v in REMINDER_ON_CHOICES]
            text = "💡 <b>Нагадування перед появою світла</b>\n\nЗа скільки хвилин попереджати."
            return text, _kb(row, back)
        # name == "qt": нічний режим
        night = f"{p['quiet_start']}–{p['quiet_end']}"
        text = (f"🌙 <b>Нічний режим</b>\n\nЗараз: <b>{night if p['quiet_enabled'] else 'вимкнено'}"
                f"</b>\nУ цей час нагадування не надсилаються. Сповіщення про самі графіки "
                f"приходять як завжди.")
        presets = [_btn(("✅ " if (a, b) == (p["quiet_start"], p["quiet_end"]) else "") + f"{a}–{b}",
                        f"rem:qp:{i}") for i, (a, b) in enumerate(REMINDER_QUIET_PRESETS)]
        toggle = [_btn(f"🌙 Нічний режим: {'Увімк' if p['quiet_enabled'] else 'Вимк'}", "rem:qtgl")]
        return text, _kb(toggle, presets, back)

    def _reminders_callback(self, chat_id, message_id, uid, arg: str) -> str:
        reg = self.registry
        action, _, param = arg.partition(":")
        p = reg.get_reminders(uid)
        toast, screen = "", "main"
        if action == "tgl":
            if reg.update_reminders(uid, {"enabled": not p["enabled"]}) is None:
                return "⛔ Немає доступу"
            if p["enabled"]:
                toast = "🔕 Нагадування вимкнено"
            else:
                toast = "ℹ️ Тепер оберіть хоча б одну чергу" if not p["groups"] \
                    else "🔔 Нагадування увімкнено"
        elif action == "g" and param in ALL_GROUPS:
            reg.update_reminders(uid, {"groups": list(set(p["groups"]) ^ {param})})
            screen = "grp"
        elif action == "o" and param.isdigit() and int(param) in REMINDER_OFF_CHOICES:
            reg.update_reminders(uid, {"before_off_min": list(set(p["before_off_min"]) ^ {int(param)})})
            screen = "off"
        elif action == "n" and param.isdigit() and (param == "0" or int(param) in REMINDER_ON_CHOICES):
            reg.update_reminders(uid, {"before_on_min": [] if param == "0" else [int(param)]})
            screen = "on"
        elif action == "qtgl":
            reg.update_reminders(uid, {"quiet_enabled": not p["quiet_enabled"]})
            screen = "qt"
        elif action == "qp" and param.isdigit() and int(param) < len(REMINDER_QUIET_PRESETS):
            start, end = REMINDER_QUIET_PRESETS[int(param)]
            reg.update_reminders(uid, {"quiet_start": start, "quiet_end": end})
            screen = "qt"
        elif action in ("grp", "off", "on", "qt"):
            screen = action
        if screen == "main":
            self._show(chat_id, message_id, *self._rem_main_screen(uid))
        else:
            self._show(chat_id, message_id, *self._rem_screen(uid, screen))
        return toast

    def _user_message(self, chat_id, user: dict, cmd: str) -> None:
        uid, name, username = user["id"], display_name(user), user.get("username") or ""
        if self.registry.is_allowed(uid):
            self.registry.touch_user(uid, name, username)
            self._safe_send(chat_id, "✅ У вас є доступ. Ви отримуватимете сповіщення про "
                                     "графіки відключень світла.")
            return
        if cmd != "/start":
            self._safe_send(chat_id, "Щоб отримати доступ до сповіщень, натисніть /start.")
            return
        status = self.registry.request_access(uid, name, username)
        if status == "denied":
            self._safe_send(chat_id, "⛔ Адміністратор відхилив запит на доступ.")
        elif status == "pending":
            self._safe_send(chat_id, "⏳ Ваш запит уже надіслано адміністратору. Очікуйте.")
        else:                             # 'new'
            self._safe_send(chat_id, "⏳ Запит на доступ надіслано адміністратору. Ви "
                                     "отримаєте повідомлення, щойно його розглянуть.")
            rec = self.registry.pending_record(uid) or {}
            sent = self._notify_admin(
                f"🆕 <b>Запит на доступ</b>\n\n{fmt_person(uid, rec)}",
                _kb([_btn("✅ Надати", f"ok:{uid}"), _btn("❌ Відхилити", f"no:{uid}")]),
            )
            if not sent:
                log.warning("Запит від %s збережено, але адміну не доставлено — адміністратор "
                            "має спершу написати боту /start", uid)

    def _admin_message(self, chat_id, cmd: str, arg: str, text: str, msg: dict | None = None) -> None:
        if cmd == "/" + BROADCAST_COMMAND:
            self._bc_start(chat_id)
        elif cmd in ("/adduser", "/removeuser"):
            self._awaiting_id = False
            self._bc_reset()
            if not arg:
                self._safe_send(chat_id, f"Використання: <code>{cmd} 123456789</code>")
            elif cmd == "/adduser":
                self._add_user_by_id(chat_id, arg)
            else:
                self._remove_user_by_id(chat_id, arg)
        elif cmd == "/cancel":
            self._awaiting_id = False
            self._bc_reset()
            self._safe_send(chat_id, "Скасовано.")
        elif self._bc_state == "await" and not cmd:
            self._bc_receive(chat_id, msg or {"text": text})
        elif self._bc_state == "preview" and not cmd:
            self._safe_send(chat_id, "ℹ️ Спершу підтвердіть або скасуйте оголошення в попередньому "
                                     "перегляді вище (або /cancel).")
        elif self._awaiting_id and not cmd:
            self._add_user_by_id(chat_id, text)
        else:                             # /start, /admin, /help або будь-який інший текст
            self._awaiting_id = False
            self._bc_reset()
            self._send_panel(chat_id)

    # ---- /broadcast: оголошення від адміна (FSM: await → preview → відправка) ----
    def _bc_reset(self) -> bool:
        """Скидає чернетку (розсилка, що вже триває, не переривається). True — щось було."""
        with self._bc_lock:
            active = self._bc_state is not None
            self._bc_state, self._bc_draft = None, None
        return active

    def _bc_start(self, chat_id, message_id=None) -> None:
        """Крок 1: просимо текст або фото з підписом."""
        if self.broadcaster is None:
            self._safe_send(chat_id, "⚠️ Розсилку не налаштовано (немає BroadcastNotifier).")
            return
        if self._bc_sending:
            self._safe_send(chat_id, "⏳ Попередня розсилка ще триває — дочекайтесь звіту.")
            return
        self._awaiting_id = False
        with self._bc_lock:
            self._bc_state, self._bc_draft = "await", None
        text = ("📢 <b>Оголошення</b>\n\n"
                "Надішліть текст оголошення або фото з підписом — воно піде всім активним "
                "одержувачам.\n\n"
                "Можна використовувати HTML: <code>&lt;b&gt;жирний&lt;/b&gt;</code>, "
                "<code>&lt;i&gt;курсив&lt;/i&gt;</code>, "
                "<code>&lt;a href=\"https://…\"&gt;посилання&lt;/a&gt;</code>. Якщо розмітка "
                "некоректна, текст піде як є (екранований).")
        markup = _kb([_btn("↩️ Скасувати", "bcx")])
        if message_id is not None:
            self._show(chat_id, message_id, text, markup)
        else:
            self._safe_send(chat_id, text, markup)

    def _bc_receive(self, chat_id, msg: dict) -> None:
        """Крок 2: приймаємо чернетку й показуємо точне прев'ю з кнопками."""
        photos = msg.get("photo") or []
        if photos:
            photo_id = (photos[-1] or {}).get("file_id")           # найбільший розмір
            text, limit, what = (msg.get("caption") or "").strip(), CAPTION_LIMIT, "Підпис"
        else:
            photo_id = None
            text, limit, what = (msg.get("text") or "").strip(), MESSAGE_LIMIT, "Текст"
        if (photos and not photo_id) or (not photos and not text):
            self._safe_send(chat_id, "❗ Надішліть текст оголошення або фото з підписом "
                                     "(інші типи вкладень не підтримуються). /cancel — скасувати.")
            return
        size = visible_len(text)
        if size > limit:
            self._safe_send(chat_id, f"❗ {what} задовгий: {size} із {limit} символів. "
                                     f"Скоротіть і надішліть ще раз або /cancel.")
            return

        with self._bc_lock:
            self._bc_seq += 1
            draft = {"id": self._bc_seq, "text": text, "photo": photo_id, "escaped": False}
        n = len(self.registry.recipients())
        rows = []
        if n:
            label = f"✅ Надіслати всім ({n} {ua_plural(n, 'одержувач', 'одержувачі', 'одержувачів')})"
            rows.append([_btn(label, f"bcs:{draft['id']}")])
        rows.append([_btn("❌ Скасувати", "bcx")])
        self._safe_send(chat_id, "👁 <b>Попередній перегляд</b> — саме так оголошення побачать "
                                 "одержувачі:")
        if not self._bc_send_preview(chat_id, draft, _kb(*rows)):
            self._safe_send(chat_id, "⚠️ Не вдалося показати попередній перегляд (див. bot.log). "
                                     "Надішліть оголошення ще раз або /cancel.")
            return
        with self._bc_lock:
            self._bc_state, self._bc_draft = "preview", draft
        if draft["escaped"]:
            self._safe_send(chat_id, "ℹ️ HTML-розмітку не розпізнано — оголошення піде як звичайний "
                                     "текст (спецсимволи екрановано).")
        if not n:
            self._safe_send(chat_id, "ℹ️ Зараз немає жодного одержувача — розсилати нікому.")

    def _bc_send_preview(self, chat_id, draft: dict, markup: dict) -> bool:
        """Надсилає адміну саме те, що піде одержувачам. Некоректний HTML → одна
        повторна спроба з екранованим текстом (draft["text"] замінюється на нього)."""
        for attempt in (0, 1):
            try:
                if draft["photo"]:
                    self.tg.send_photo_id(draft["photo"], draft["text"], chat_id=chat_id,
                                          reply_markup=markup)
                else:
                    self.tg.send_message(draft["text"], chat_id=chat_id, reply_markup=markup)
                return True
            except TelegramError as exc:
                if attempt == 0 and "parse entities" in exc.description.lower():
                    draft["text"] = html.escape(draft["text"], quote=False)
                    draft["escaped"] = True
                    continue
                log.warning("Прев'ю оголошення: %s", exc)
                return False
            except requests.RequestException as exc:
                log.warning("Прев'ю оголошення (мережа): %s", exc)
                return False
        return False

    def _bc_cancel(self, chat_id, message_id, msg: dict | None) -> str:
        self._bc_reset()
        if msg and msg.get("photo"):               # прев'ю-фото: текст не відредагуєш
            self._strip_keyboard(chat_id, message_id)
            self._send_panel(chat_id)
        else:
            self._show_main(chat_id, message_id)
        return "❌ Скасовано"

    def _bc_confirm(self, arg: str, chat_id, message_id) -> str:
        """Крок 3: підтвердження → розсилка у фоновому потоці."""
        if self.broadcaster is None:
            return "⚠️ Розсилку не налаштовано"
        with self._bc_lock:
            draft = self._bc_draft
            if self._bc_sending:
                return "⏳ Розсилка вже триває"
            if self._bc_state != "preview" or draft is None or str(draft["id"]) != arg:
                return "⚠️ Чернетка застаріла — почніть заново"
            self._bc_sending = True
            self._bc_state, self._bc_draft = None, None
        self._strip_keyboard(chat_id, message_id)
        n = len(self.registry.recipients())
        self._safe_send(chat_id, f"📤 Розсилку запущено ({n} "
                                 f"{ua_plural(n, 'одержувач', 'одержувачі', 'одержувачів')}). "
                                 f"Надішлю звіт, щойно завершу.")
        threading.Thread(target=self._bc_run, args=(chat_id, draft), daemon=True,
                         name="broadcast").start()
        return "📤 Розсилку запущено"

    def _bc_run(self, chat_id, draft: dict) -> None:
        try:
            res = self.broadcaster.send_announcement(draft["text"], draft["photo"])
        except Exception:
            log.exception("Розсилка оголошення перервалась")
            self._safe_send(chat_id, "⚠️ Розсилка перервалась через помилку (деталі в bot.log). "
                                     "Частина одержувачів могла її отримати.")
        else:
            lines = ["📢 <b>Розсилку завершено</b>",
                     f"✅ Доставлено: <b>{res['delivered']}</b> із {res['total']}"]
            if res["gone"]:
                lines.append(f"🚫 Недоступні (прибрано зі списку / позначено неактивними): "
                             f"{len(res['gone'])}")
            if res["failed"]:
                lines.append(f"⚠️ Не вдалося доставити: {len(res['failed'])}")
                for cid, why in res["failed"][:10]:
                    lines.append(f"• <code>{html.escape(str(cid))}</code> — {html.escape(why)}")
                if len(res["failed"]) > 10:
                    lines.append(f"…та ще {len(res['failed']) - 10}")
            self._safe_send(chat_id, "\n".join(lines))
        finally:
            with self._bc_lock:
                self._bc_sending = False

    def _parse_uid(self, text: str):
        try:
            uid = int(text.strip())
        except ValueError:
            return None
        return uid if uid > 0 else None

    def _add_user_by_id(self, chat_id, text: str) -> None:
        uid = self._parse_uid(text)
        if uid is None:
            self._safe_send(chat_id, "❗ ID має бути додатним числом, наприклад "
                                     "<code>123456789</code>. Надішліть його ще раз або /cancel.")
            return
        self._awaiting_id = False
        if self.registry.is_admin(uid):
            self._safe_send(chat_id, "Це ваш власний ID — ви вже адміністратор.")
            return
        existed = self.registry.is_allowed(uid)
        self.registry.add_user(uid, by=self.registry.admin_id)
        told = self._safe_send(uid, "✅ <b>Вам надано доступ.</b> Тепер ви отримуватимете "
                                    "сповіщення про графіки відключень світла.")
        note = ("Користувача сповіщено." if told else
                "Бот поки не може йому писати — нехай натисне /start у боті.")
        self._safe_send(chat_id, f"✅ Доступ {'вже був' if existed else 'надано'} "
                                 f"користувачу <code>{uid}</code>. {note}")
        self._send_panel(chat_id)

    def _remove_user_by_id(self, chat_id, text: str) -> None:
        uid = self._parse_uid(text)
        if uid is None:
            self._safe_send(chat_id, "❗ ID має бути додатним числом.")
            return
        if self.registry.remove_user(uid) is None:
            self._safe_send(chat_id, f"Користувача <code>{uid}</code> немає в списку.")
        else:
            self._safe_send(chat_id, f"🗑 Доступ користувача <code>{uid}</code> скасовано.")

    # ---- кнопки ----
    def _on_callback(self, cb: dict) -> None:
        cb_id = cb.get("id", "")
        user = cb.get("from") or {}
        msg = cb.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id", user.get("id"))
        message_id = msg.get("message_id")
        data = cb.get("data") or ""
        action, _, arg = data.partition(":")

        chat_type = (msg.get("chat") or {}).get("type")
        in_group = chat_type in ("group", "supergroup", "channel") or (
            chat_type is None and isinstance(chat_id, int) and chat_id < 0)
        if in_group:
            # У групах і каналах працюють ЛИШЕ кнопки /grafik (gr) і лише в підключеному чаті:
            # /stats, /reminders та адмін-панель там недоступні, запит у pending_groups не обслуговується.
            if action != "gr":
                self._answer(cb_id, "⛔ У групах доступна лише команда /grafik.", alert=True)
                return
            if not self.registry.has_group(chat_id):
                self._answer(cb_id, "⛔ Чат не підключено адміністратором.", alert=True)
                return
            self._start_grafik_callback(cb_id, chat_id, msg, arg)       # відповідає на cb одразу
            return

        if action in PUBLIC_CALLBACKS:
            # Кнопки /grafik (gr) та /stats (st) у ПРИВАТІ — схваленим користувачам.
            if not self.registry.is_allowed(user.get("id")):
                self._answer(cb_id, "⛔ Немає доступу. Натисніть /start у боті.", alert=True)
                return
            if action == "gr":
                self._start_grafik_callback(cb_id, chat_id, msg, arg)   # відповідає на cb одразу
                return
            toast = ""
            try:
                toast = self._stats_callback(chat_id, message_id, arg)
            finally:
                self._answer(cb_id, toast)
            return

        if action == "rem":
            # Нагадування — особисті налаштування кожного, хто має доступ (адмін теж).
            uid = user.get("id")
            if not self.registry.is_allowed(uid):
                self._answer(cb_id, "⛔ Немає доступу. Натисніть /start у боті.", alert=True)
                return
            toast = ""
            try:
                toast = self._reminders_callback(chat_id, message_id, uid, arg)
            finally:
                self._answer(cb_id, toast)
            return

        if not self.registry.is_admin(user.get("id")):
            self._answer(cb_id, "⛔ Лише для адміністратора", alert=True)
            return
        toast = ""
        try:
            toast = self._dispatch(data, chat_id, message_id, msg) or ""
        finally:
            self._answer(cb_id, toast)

    def _answer(self, cb_id: str, text: str = "", alert: bool = False) -> None:
        try:
            self.tg.answer_callback(cb_id, text, alert=alert)
        except (TelegramError, requests.RequestException) as exc:
            log.info("answerCallbackQuery: %s", exc)

    def _show_main(self, chat_id, message_id) -> None:
        self._show(chat_id, message_id, *self._main_screen())

    def _dispatch(self, data: str, chat_id, message_id, msg: dict | None = None) -> str:
        action, _, arg = data.partition(":")
        if action == "main":
            self._awaiting_id = False
            self._bc_reset()
            self._show_main(chat_id, message_id)
        elif action == "bc":
            self._bc_start(chat_id, message_id)
        elif action == "bcx":
            return self._bc_cancel(chat_id, message_id, msg)
        elif action == "bcs":
            return self._bc_confirm(arg, chat_id, message_id)
        elif action == "pend":
            self._show(chat_id, message_id, *self._pending_screen())
        elif action == "users":
            self._show(chat_id, message_id, *self._users_screen())
        elif action == "groups":
            self._show(chat_id, message_id, *self._groups_screen())
        elif action == "gc":
            self._show(chat_id, message_id, *self._group_card_screen(arg))
        elif action in ("okg", "nog"):
            return self._group_request_action(action, arg, chat_id, message_id)
        elif action == "iv":
            if self.interval_setter is None:
                return "Недоступно"
            self._show(chat_id, message_id, *self._interval_screen())
        elif action == "ivs":
            return self._set_interval(arg, chat_id, message_id)
        elif action == "add":
            self._awaiting_id = True
            self._bc_reset()
            self._show(chat_id, message_id,
                       "➕ <b>Додати користувача</b>\n\nНадішліть числовий Telegram-ID "
                       "користувача. Щоб бот міг йому писати, користувач має один раз "
                       "натиснути /start у боті.",
                       _kb([_btn("↩️ Скасувати", "main")]))
        elif action == "tgl":
            self.registry.set_admin_notify(not self.registry.admin_notify)
            self._show_main(chat_id, message_id)
            return "🔔 Увімкнено" if self.registry.admin_notify else "🔕 Вимкнено"
        elif action == "chk":
            if self.check_now is None:
                return "Недоступно"
            self.check_now()
            return "🔄 Перевірку запущено"
        elif action in ("rg", "rgy"):
            return self._group_action(action, arg, chat_id, message_id)
        elif action in ("ok", "no", "rm", "rmy"):
            uid = self._parse_uid(arg)
            if uid is None:
                return "Некоректний ID"
            return self._user_action(action, uid, chat_id, message_id)
        return ""

    def _user_action(self, action: str, uid: int, chat_id, message_id) -> str:
        if action == "ok":
            self.registry.add_user(uid, by=self.registry.admin_id)
            told = self._safe_send(uid, "✅ <b>Доступ надано!</b> Тепер ви отримуватимете "
                                        "сповіщення про графіки відключень світла.")
            self._show(chat_id, message_id, *self._pending_screen())
            return "✅ Доступ надано" if told else "✅ Надано, але користувач недоступний"
        if action == "no":
            if self.registry.deny(uid) is None:
                self._show(chat_id, message_id, *self._pending_screen())
                return "Запит уже оброблено"
            self._safe_send(uid, "⛔ Адміністратор відхилив запит на доступ.")
            self._show(chat_id, message_id, *self._pending_screen())
            return "❌ Відхилено"
        if action == "rm":
            rec = self.registry.data["users"].get(str(uid))
            if rec is None:
                self._show(chat_id, message_id, *self._users_screen())
                return "Користувача вже немає"
            self._show(chat_id, message_id,
                       f"Скасувати доступ користувачу?\n\n{fmt_person(uid, rec)}",
                       _kb([_btn("✅ Так, скасувати", f"rmy:{uid}"),
                            _btn("↩️ Ні", "users")]))
            return ""
        # rmy
        if self.registry.remove_user(uid) is not None:
            self._safe_send(uid, "🚫 Ваш доступ до сповіщень скасовано адміністратором.")
        self._show(chat_id, message_id, *self._users_screen())
        return "🗑 Доступ скасовано"

    def _group_request_action(self, action: str, cid: str, chat_id, message_id) -> str:
        """✅ Прийняти / ❌ Відхилити запит на підключення групи."""
        if action == "okg":
            rec = self.registry.approve_group(cid)
            if rec is None:
                self._show(chat_id, message_id, *self._groups_screen())
                return "Запит уже оброблено"
            told = self._safe_send(cid, "✅ Сповіщення про графіки відключень світла підключено "
                                        "до цього чату.")
            log.info("Групу %s (%s) підключено адміністратором", cid, rec.get("title"))
            self._show(chat_id, message_id, *self._groups_screen())
            return "✅ Групу підключено" if told else "✅ Підключено, але бот не може писати в чат"
        rec = self.registry.reject_group(cid)
        if rec is None:
            self._show(chat_id, message_id, *self._groups_screen())
            return "Запит уже оброблено"
        try:
            self.tg.leave_chat(cid)
        except (TelegramError, requests.RequestException) as exc:
            log.info("leaveChat %s: %s", cid, exc)
        log.info("Запит групи %s (%s) відхилено — бот вийшов", cid, rec.get("title"))
        self._show(chat_id, message_id, *self._groups_screen())
        return "❌ Відхилено, бот вийшов із чату"

    def _group_action(self, action: str, cid: str, chat_id, message_id) -> str:
        rec = self.registry.data["groups"].get(cid)
        if rec is None:
            self._show(chat_id, message_id, *self._groups_screen())
            return "Групу вже прибрано"
        if action == "rg":
            title = html.escape(str(rec.get("title") or cid))
            self._show(chat_id, message_id,
                       f"Відключити «{title}» і вийти з чату?",
                       _kb([_btn("✅ Так, вийти", f"rgy:{cid}"), _btn("↩️ Ні", f"gc:{cid}")]))
            return ""
        self.registry.remove_group(cid)
        try:
            self.tg.leave_chat(cid)
        except (TelegramError, requests.RequestException) as exc:
            log.info("leaveChat %s: %s", cid, exc)
        self._show(chat_id, message_id, *self._groups_screen())
        return "🗑 Групу прибрано"

    # ---- зміни статусу бота в чатах ----
    def _on_my_chat_member(self, upd: dict) -> None:
        chat = upd.get("chat") or {}
        actor = upd.get("from") or {}
        new_status = (upd.get("new_chat_member") or {}).get("status")
        cid = chat.get("id")
        if cid is None:
            return
        if chat.get("type") == "private":
            if new_status in ("kicked", "left"):
                if self.registry.mark_user_inactive(cid):
                    log.info("Користувач %s заблокував бота — позначено неактивним", cid)
            elif new_status == "member":
                self.registry.touch_user(cid)
            return

        title = chat.get("title") or str(cid)
        if new_status in ("member", "administrator"):
            if self.registry.has_group(cid):
                return                    # лише зміна прав бота в уже підключеному чаті
            # Бота додав будь-хто (користувач, адмін, анонімний адмін групи): не виходимо й не
            # підключаємо розсилку, а просимо рішення в адміна. Повторні події — без дублів.
            state = self.registry.add_pending_group(
                cid, title, chat.get("type", "group"), actor.get("id"),
                display_name(actor) if actor else "")
            if state == "new":
                rec = self.registry.data["pending_groups"].get(str(cid), {})
                self._notify_admin(self._group_request_text(cid, rec), _kb(
                    [_btn("✅ Прийняти", f"okg:{cid}"), _btn("❌ Відхилити", f"nog:{cid}")]))
                log.info("Запит на підключення чату %s (%s) від %s", cid, title, actor.get("id"))
        elif new_status in ("left", "kicked"):
            if self.registry.remove_group(cid) is not None:
                self._notify_admin(f"ℹ️ Бота прибрано з чату «{html.escape(title)}» "
                                   f"(<code>{cid}</code>) — розсилку туди вимкнено.")
            elif self.registry.reject_group(cid) is not None:
                self._notify_admin(f"ℹ️ Бота прибрано з чату «{html.escape(title)}» "
                                   f"(<code>{cid}</code>) — запит на підключення скасовано.")
