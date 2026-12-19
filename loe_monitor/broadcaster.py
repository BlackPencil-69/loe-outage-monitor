"""Розсилка сповіщень усім одержувачам із AccessRegistry."""
from __future__ import annotations

import hashlib
import html
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .constants import BROADCAST_WORKERS, MAX_RECIPIENT_ATTEMPTS
from .storage import AccessRegistry
from .telegram_client import TelegramClient, TelegramError, TelegramNotifier
from .utils import log


def is_chat_gone(exc: TelegramError) -> bool:
    """Помилка означає, що в цей чат бот більше не може писати (повторювати марно)."""
    if exc.status == 403:
        return True
    desc = exc.description.lower()
    return exc.status in (400, 404) and any(s in desc for s in (
        "chat not found", "peer_id_invalid", "user is deactivated", "bot was kicked",
        "not a member", "have no rights", "chat_write_forbidden", "channel_private",
    ))


class _CachingImageApi:
    """Завантажує зображення графіка один раз для всіх одержувачів розсилки."""

    def __init__(self, api) -> None:
        self.api = api
        self._cache: dict = {}
        self._lock = threading.Lock()

    def download_image(self, url: str) -> bytes:
        with self._lock:                  # інші потоки чекають на перше завантаження
            hit = self._cache.get(url)
            if hit is None:
                try:
                    hit = ("ok", self.api.download_image(url))
                except Exception as exc:
                    hit = ("err", exc)
                self._cache[url] = hit
        if hit[0] == "err":
            raise hit[1]
        return hit[1]


class BroadcastNotifier:
    """Надсилає одне сповіщення всім одержувачам з AccessRegistry.

    • Перший одержувач (адмін) — одразу; решта — паралельно (зображення качається один
      раз, у Telegram завантажується один раз, далі йде file_id).
    • Недоступні чати (403 тощо) не блокують решту: групу прибираємо зі списку,
      користувача позначаємо неактивним, адміна повідомляємо.
    • Тимчасова помилка в одного одержувача → виняток (OutageMonitor не збереже стан і
      повторить спробу), але повторно слатимемо лише тим, кому ще не дійшло."""

    def __init__(self, tg: TelegramClient, api, registry: AccessRegistry,
                 max_workers: int = BROADCAST_WORKERS) -> None:
        self.tg, self.api, self.registry, self.max_workers = tg, api, registry, max_workers
        self._lock = threading.Lock()
        self._delivery: dict = {}     # ключ сповіщення → {"done": set, "fails": dict}

    def _send_one(self, chat_id: str, api, image_url, title: str, details: str,
                  image: bytes | None = None) -> tuple:
        """→ (статус, виняток, фактичний chat_id, message_id); статус: 'ok' | 'gone' | 'error'."""
        for attempt in (1, 2):
            try:
                message_id = TelegramNotifier(self.tg.bind(chat_id), api).send(
                    image_url, title, details, image=image)
                return "ok", None, chat_id, message_id
            except TelegramError as exc:
                if exc.migrate_to and attempt == 1:
                    chat_id = self.registry.migrate_chat(chat_id, exc.migrate_to)
                    continue
                return ("gone" if is_chat_gone(exc) else "error"), exc, chat_id, None
            except Exception as exc:        # requests.RequestException та решта
                return "error", exc, chat_id, None
        return "error", RuntimeError("migrate loop"), chat_id, None  # pragma: no cover

    def _notify_admin(self, text: str) -> None:
        try:
            self.tg.send_message(text, chat_id=self.registry.admin_id)
        except Exception as exc:
            log.warning("Не вдалося повідомити адміна: %s", exc)

    def _handle_gone(self, chat_id: str, exc: TelegramError) -> None:
        kind = self.registry.drop_recipient(chat_id)
        reason = html.escape(exc.description)
        if kind == "group":
            self._notify_admin(f"⚠️ Чат <code>{chat_id}</code> прибрано зі списку розсилки: "
                               f"бот втратив доступ ({reason}).")
        elif kind == "user":
            self._notify_admin(f"⚠️ Користувач <code>{chat_id}</code> недоступний (бота "
                               f"заблоковано?) — позначено неактивним. Сповіщення "
                               f"поновляться після його /start.")
        else:
            log.warning("Чат %s недоступний: %s", chat_id, exc)

    # ---- оголошення адміна (/broadcast) ----
    def _send_announcement_one(self, chat_id: str, text: str, photo_id) -> tuple:
        """→ (статус, виняток, фактичний chat_id); статус: 'ok' | 'gone' | 'error'.
        До 3 спроб лише для тимчасових збоїв (мережа, 5xx, 429); міграцію групи в
        супергрупу враховуємо один раз."""
        migrated, last_exc = False, None
        for attempt in range(3):
            try:
                if photo_id:
                    self.tg.send_photo_id(photo_id, text, chat_id=chat_id)
                else:
                    self.tg.send_message(text, chat_id=chat_id)
                return "ok", None, chat_id
            except TelegramError as exc:
                if exc.migrate_to and not migrated:
                    chat_id, migrated = self.registry.migrate_chat(chat_id, exc.migrate_to), True
                    continue
                if is_chat_gone(exc):
                    return "gone", exc, chat_id
                last_exc = exc
                if 400 <= exc.status < 500 and exc.status != 429:
                    break                      # повтор безглуздий (напр., некоректна розмітка)
            except Exception as exc:           # requests.RequestException та решта
                last_exc = exc
            if attempt < 2:
                time.sleep(1.5)
        return "error", last_exc, chat_id

    def send_announcement(self, text: str, photo_id: str | None = None) -> dict:
        """Розсилає оголошення (HTML-текст або фото за file_id з підписом) усім активним
        одержувачам AccessRegistry.recipients(). Фото вже є на серверах Telegram, тож
        завантаження не потрібне — кожному йде лише file_id.

        → {"total": N, "delivered": K, "gone": [chat_id…], "failed": [(chat_id, опис)…]}.
        Недоступні чати обробляються так само, як у сповіщеннях (група прибирається,
        користувач стає неактивним, адмін отримує повідомлення)."""
        targets = self.registry.recipients()
        result: dict = {"total": len(targets), "delivered": 0, "gone": [], "failed": []}
        if not targets:
            return result
        with ThreadPoolExecutor(max_workers=min(self.max_workers, len(targets))) as pool:
            futures = {c: pool.submit(self._send_announcement_one, c, text, photo_id)
                       for c in targets}
            outcomes = {c: fut.result() for c, fut in futures.items()}
        for chat_id, (status, exc, effective) in outcomes.items():
            if status == "ok":
                result["delivered"] += 1
            elif status == "gone":
                result["gone"].append(effective)
                self._handle_gone(effective, exc)
            else:
                log.warning("Оголошення не доставлено в %s: %s", effective, exc)
                result["failed"].append((effective, str(exc)[:160]))
        log.info("Оголошення: доставлено %d із %d (недоступних %d, помилок %d)",
                 result["delivered"], result["total"], len(result["gone"]),
                 len(result["failed"]))
        return result

    def send(self, image_url, title: str, details: str, image: bytes | None = None) -> dict:
        """Розсилає сповіщення; повертає {chat_id: message_id} успішно надісланих
        основних повідомлень (разом із доставленими в попередніх спробах цього ж сповіщення).

        `image` — офіційна картинка ЛОЕ з намальованими змінами (рамки/плажки); без `image` —
        чиста офіційна мобільна картинка за `image_url` (завантажується один раз на всю розсилку)."""
        targets = self.registry.recipients()
        if not targets:
            log.warning("Немає жодного одержувача сповіщень — нікому надсилати")
            return {}
        img_sig = hashlib.sha1(image).hexdigest() if image else ""
        key = hashlib.sha1(json.dumps([image_url, title, details, img_sig],
                                      ensure_ascii=False).encode("utf-8")).hexdigest()
        with self._lock:
            rec = self._delivery.setdefault(key, {"done": set(), "fails": {}, "messages": {}})
            while len(self._delivery) > 20:
                self._delivery.pop(next(iter(self._delivery)))
        pending = [c for c in targets if c not in rec["done"]]
        api = _CachingImageApi(self.api)

        results: dict = {}
        if pending:
            results[pending[0]] = self._send_one(pending[0], api, image_url, title, details, image)
        rest = pending[1:]
        if rest:
            with ThreadPoolExecutor(max_workers=min(self.max_workers, len(rest))) as pool:
                futures = {c: pool.submit(self._send_one, c, api, image_url, title, details, image)
                           for c in rest}
                for chat_id, fut in futures.items():
                    results[chat_id] = fut.result()

        failed: list = []
        for chat_id, (status, exc, effective, message_id) in results.items():
            if status == "ok":
                rec["done"].update((chat_id, effective))
                if message_id is not None:
                    rec["messages"][effective] = message_id
            elif status == "gone":
                rec["done"].update((chat_id, effective))
                self._handle_gone(effective, exc)
            else:
                rec["fails"][chat_id] = rec["fails"].get(chat_id, 0) + 1
                if rec["fails"][chat_id] >= MAX_RECIPIENT_ATTEMPTS:
                    log.error("Чат %s: %s невдалих спроб підряд — припиняю повтори: %s",
                              chat_id, MAX_RECIPIENT_ATTEMPTS, exc)
                    rec["done"].update((chat_id, effective))
                else:
                    log.warning("Чат %s: сповіщення не доставлено (%s) — повторю", chat_id, exc)
                    failed.append(exc)
        if failed:
            raise failed[0]               # стан не зберігається → наступний цикл дошле решті
        with self._lock:
            self._delivery.pop(key, None)
        log.info("Розсилку завершено: %s одержувач(ів)", len(targets))
        return dict(rec["messages"])

