"""Клієнт Telegram Bot API та відправник сповіщень в один чат."""
from __future__ import annotations

import hashlib
import html
import io
import json
import os
import threading
import time

import requests
from PIL import Image

from .api_client import LoeApiClient
from .constants import CAPTION_LIMIT, POLL_TIMEOUT
from .diff_engine import split_message, visible_len
from .parser import is_gpv_image
from .tls import make_session
from .utils import log


class TelegramError(Exception):
    def __init__(self, method: str, status: int, description: str,
                 migrate_to: int | None = None) -> None:
        super().__init__(f"{method}: HTTP {status}: {description}")
        self.method, self.status, self.description = method, status, description
        self.migrate_to = migrate_to      # група стала супергрупою → новий chat_id


class TelegramClient:
    API = "https://api.telegram.org/bot{token}/{method}"
    FILE_CACHE_SIZE = 16

    def __init__(self, token: str, chat_id: str = "") -> None:
        self.token, self.chat_id = token, str(chat_id or "")
        self.session = make_session()
        self.poll_session = make_session()         # окремо від відправки: long polling тримає з'єднання
        self._file_ids: dict = {}                  # (тип, sha1 зображення) → file_id у Telegram
        # Розсилка йде з пулу потоків, а кнопки /grafik — з іншого: без замка вилучення
        # «найстарішого» ключа могло кинути RuntimeError (dict changed size during iteration).
        # Мережеві виклики під замком НЕ виконуються — лише операції зі словником.
        self._file_ids_lock = threading.Lock()

    def _call(self, method: str, data: dict, files: dict | None = None, _retry: bool = True,
              timeout=(10, 90), session: requests.Session | None = None) -> dict:
        url = self.API.format(token=self.token, method=method)
        resp = (session or self.session).post(url, data=data, files=files, timeout=timeout)
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if resp.status_code == 200 and payload.get("ok"):
            return payload
        params = payload.get("parameters") or {}
        if resp.status_code == 429 and _retry:
            wait = min(int(params.get("retry_after", 5)), 30) + 1
            log.warning("Telegram просить зачекати %s с (429)", wait)
            time.sleep(wait)
            return self._call(method, data, files, _retry=False, timeout=timeout, session=session)
        raise TelegramError(method, resp.status_code,
                            payload.get("description") or resp.text[:200],
                            migrate_to=params.get("migrate_to_chat_id"))

    def _cid(self, chat_id) -> str:
        return str(chat_id) if chat_id is not None else self.chat_id

    def bind(self, chat_id) -> "BoundTelegram":
        """Той самий інтерфейс відправки, але жорстко прив'язаний до одного чату."""
        return BoundTelegram(self, chat_id)

    # ---- відправка ----
    def send_message(self, text: str, chat_id=None, reply_markup: dict | None = None,
                     silent: bool = False) -> dict:
        data = {
            "chat_id": self._cid(chat_id), "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
        if silent:
            data["disable_notification"] = "true"
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        return self._call("sendMessage", data)

    @staticmethod
    def _extract_file_id(payload: dict, kind: str):
        try:
            result = payload.get("result") or {}
            if kind == "photo":
                return result["photo"][-1]["file_id"]
            return result["document"]["file_id"]
        except (KeyError, IndexError, TypeError, AttributeError):
            return None

    def _send_media(self, method: str, field: str, kind: str, image: bytes, filename: str,
                    caption: str, chat_id, reply_markup: dict | None = None,
                    silent: bool = False) -> dict:
        """Перший раз завантажує файл, далі для інших чатів шле лише file_id — це
        в рази швидше й не навантажує канал, коли одержувачів багато."""
        base = {"chat_id": self._cid(chat_id), "caption": caption, "parse_mode": "HTML"}
        if silent:
            base["disable_notification"] = "true"
        if reply_markup:
            base["reply_markup"] = json.dumps(reply_markup)
        key = (kind, hashlib.sha1(image).hexdigest())
        with self._file_ids_lock:
            file_id = self._file_ids.get(key)
        if file_id:
            try:
                return self._call(method, {**base, field: file_id})
            except TelegramError as exc:
                if exc.status != 400 or "file" not in exc.description.lower():
                    raise
                with self._file_ids_lock:
                    self._file_ids.pop(key, None)      # file_id недійсний — завантажимо заново
        payload = self._call(method, base, files={field: (filename, image)})
        new_id = self._extract_file_id(payload, kind)
        if new_id:
            with self._file_ids_lock:
                if key not in self._file_ids and len(self._file_ids) >= self.FILE_CACHE_SIZE:
                    self._file_ids.pop(next(iter(self._file_ids)), None)
                self._file_ids[key] = new_id
        return payload

    def send_photo(self, image: bytes, filename: str, caption: str, chat_id=None,
                   reply_markup: dict | None = None, silent: bool = False) -> dict:
        return self._send_media("sendPhoto", "photo", "photo", image, filename, caption,
                                chat_id, reply_markup, silent)

    def send_document(self, image: bytes, filename: str, caption: str, chat_id=None,
                      reply_markup: dict | None = None, silent: bool = False) -> dict:
        return self._send_media("sendDocument", "document", "document", image, filename,
                                caption, chat_id, reply_markup, silent)

    def send_photo_url(self, url: str, caption: str, chat_id=None,
                       reply_markup: dict | None = None, silent: bool = False) -> dict:
        data = {"chat_id": self._cid(chat_id), "photo": url, "caption": caption,
                "parse_mode": "HTML"}
        if silent:
            data["disable_notification"] = "true"
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        return self._call("sendPhoto", data)

    def send_photo_id(self, file_id: str, caption: str, chat_id=None,
                      reply_markup: dict | None = None) -> dict:
        """Фото, яке вже лежить на серверах Telegram (file_id із вхідного повідомлення):
        без завантаження й без повторного аплоаду для кожного одержувача розсилки."""
        return self.send_photo_url(file_id, caption, chat_id, reply_markup)

    def edit_message_media(self, message_id: int, image: bytes, filename: str, caption: str,
                           chat_id=None, reply_markup: dict | None = None) -> dict:
        """Замінює фото та підпис наявного повідомлення (editMessageMedia).
        Без `reply_markup` Telegram прибирає клавіатуру — тож її передають щоразу."""
        media = {"type": "photo", "media": "attach://photo", "caption": caption,
                 "parse_mode": "HTML"}
        data = {"chat_id": self._cid(chat_id), "message_id": message_id,
                "media": json.dumps(media, ensure_ascii=False)}
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        return self._call("editMessageMedia", data, files={"photo": (filename, image)})

    def edit_message_caption(self, chat_id, message_id: int, caption: str,
                             reply_markup: dict | None = None) -> dict:
        """Змінює лише підпис медіа-повідомлення (фото лишається)."""
        data = {"chat_id": str(chat_id), "message_id": message_id, "caption": caption,
                "parse_mode": "HTML"}
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        return self._call("editMessageCaption", data)

    def edit_message_reply_markup(self, chat_id, message_id: int,
                                  reply_markup: dict | None = None) -> dict:
        """Замінює інлайн-клавіатуру повідомлення; без `reply_markup` — прибирає її."""
        data = {"chat_id": str(chat_id), "message_id": message_id,
                "reply_markup": json.dumps(reply_markup or {"inline_keyboard": []})}
        return self._call("editMessageReplyMarkup", data)

    # ---- керування ботом ----
    def get_updates(self, offset: int | None = None, timeout: int = POLL_TIMEOUT) -> list:
        data = {
            "timeout": timeout,
            "allowed_updates": json.dumps(["message", "callback_query", "my_chat_member"]),
        }
        if offset is not None:
            data["offset"] = offset
        payload = self._call("getUpdates", data, timeout=(10, timeout + 20),
                             session=self.poll_session)
        return payload.get("result") or []

    def answer_callback(self, callback_id: str, text: str = "", alert: bool = False) -> dict:
        data = {"callback_query_id": callback_id}
        if text:
            data["text"] = text
        if alert:
            data["show_alert"] = "true"
        return self._call("answerCallbackQuery", data)

    def edit_message_text(self, chat_id, message_id: int, text: str,
                          reply_markup: dict | None = None) -> dict:
        data = {
            "chat_id": str(chat_id), "message_id": message_id, "text": text,
            "parse_mode": "HTML", "disable_web_page_preview": "true",
        }
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        return self._call("editMessageText", data)

    def leave_chat(self, chat_id) -> dict:
        return self._call("leaveChat", {"chat_id": str(chat_id)})

    def delete_webhook(self) -> dict:
        return self._call("deleteWebhook", {"drop_pending_updates": "false"})

    def set_my_commands(self, commands: list, scope: dict | None = None) -> dict:
        """Меню команд (кнопка «Menu» біля поля введення). commands: [(команда, опис), …]."""
        data = {"commands": json.dumps(
            [{"command": c, "description": d} for c, d in commands], ensure_ascii=False)}
        if scope:
            data["scope"] = json.dumps(scope)
        return self._call("setMyCommands", data)

    def get_me(self) -> dict:
        return self._call("getMe", {})


class BoundTelegram:
    """Обгортка TelegramClient для одного чату (інтерфейс, який очікує TelegramNotifier)."""

    def __init__(self, client: TelegramClient, chat_id) -> None:
        self.client, self.chat_id = client, str(chat_id)

    def send_message(self, text: str, reply_markup: dict | None = None,
                     silent: bool = False) -> dict:
        return self.client.send_message(text, chat_id=self.chat_id, reply_markup=reply_markup,
                                        silent=silent)

    def send_photo(self, image: bytes, filename: str, caption: str,
                   reply_markup: dict | None = None, silent: bool = False) -> dict:
        return self.client.send_photo(image, filename, caption, chat_id=self.chat_id,
                                      reply_markup=reply_markup, silent=silent)

    def send_document(self, image: bytes, filename: str, caption: str,
                      reply_markup: dict | None = None, silent: bool = False) -> dict:
        return self.client.send_document(image, filename, caption, chat_id=self.chat_id,
                                         reply_markup=reply_markup, silent=silent)

    def send_photo_url(self, url: str, caption: str, reply_markup: dict | None = None,
                       silent: bool = False) -> dict:
        return self.client.send_photo_url(url, caption, chat_id=self.chat_id,
                                          reply_markup=reply_markup, silent=silent)

    def edit_message_media(self, message_id: int, image: bytes, filename: str, caption: str) -> dict:
        return self.client.edit_message_media(message_id, image, filename, caption,
                                              chat_id=self.chat_id)


def photo_fits_telegram(image: bytes) -> bool:
    """sendPhoto: ≤10 МБ, ширина+висота ≤10000, співвідношення сторін ≤20."""
    if len(image) > 10 * 1024 * 1024:
        return False
    try:
        with Image.open(io.BytesIO(image)) as im:
            w, h = im.size
    except Exception:
        return False
    return w + h <= 10000 and max(w, h) / max(1, min(w, h)) <= 20


def _message_id(payload) -> int | None:
    """message_id із відповіді Telegram (`result.message_id`); None, якщо його немає."""
    try:
        value = payload["result"]["message_id"]
    except (KeyError, TypeError):
        return None
    return value if isinstance(value, int) else None


class TelegramNotifier:
    def __init__(self, tg: TelegramClient, api: LoeApiClient) -> None:
        self.tg, self.api = tg, api

    def send(self, image_url: str | None, title: str, details: str,
             image: bytes | None = None, reply_markup: dict | None = None,
             silent: bool = False) -> int | None:
        """Фото з підписом; якщо підпис задовгий — фото із заголовком + деталі окремо.
        `reply_markup` (інлайн-клавіатура) отримує лише основне повідомлення.

        `image` — готові байти (офіційна картинка з доклеєним блоком змін): Telegram-клієнт сам кешує його
        file_id, тож при масовій розсилці файл завантажується лише раз. Без `image`
        працює стара логіка: фото з сайту за `image_url` (лише з `_GPV`), інакше — текст.
        Повертає message_id основного повідомлення (None, якщо Telegram його не повернув)."""
        has_gpv = is_gpv_image(image_url)
        if image is None and not has_gpv:
            return self._send_text_only(title, details, reply_markup, silent)
        mk = {"reply_markup": reply_markup} if reply_markup else {}
        if silent:                              # без звуку (повторне закріплення о 00:00)
            mk["silent"] = True

        caption = f"{title}\n\n{details}" if details else title
        too_long = visible_len(caption) > CAPTION_LIMIT
        if too_long:
            caption = title

        if image is not None:
            filename = "grafik.png"
        else:
            filename = os.path.basename(image_url.split("?")[0]) or "schedule.png"
            try:
                image = self.api.download_image(image_url)
            except Exception as exc:
                log.warning("Не вдалося завантажити зображення %s: %s", image_url, exc)

        attempts = []
        if image:
            if photo_fits_telegram(image):
                attempts.append(("sendPhoto",
                                 lambda: self.tg.send_photo(image, filename, caption, **mk)))
            attempts.append(("sendDocument",
                             lambda: self.tg.send_document(image, filename, caption, **mk)))
        if has_gpv:
            link = f'<a href="{html.escape(image_url, quote=True)}">Відкрити зображення графіка</a>'
            attempts.append(("sendPhoto(URL)",
                             lambda: self.tg.send_photo_url(image_url, caption, **mk)))
            attempts.append(("sendMessage",
                             lambda: self.tg.send_message(f"{caption}\n\n{link}", **mk)))
        else:                                   # байти без зовнішнього посилання (немає _GPV у URL)
            attempts.append(("sendMessage", lambda: self.tg.send_message(caption, **mk)))

        last_error: Exception | None = None
        message_id: int | None = None
        for name, action in attempts:
            try:
                message_id = _message_id(action())
                log.info("Сповіщення надіслано через %s", name)
                break
            except (TelegramError, requests.RequestException) as exc:
                last_error = exc
                log.warning("Спроба %s не вдалася: %s", name, exc)
        else:
            raise last_error  # type: ignore[misc]

        if too_long and details:
            self._send_chunks(details, silent=silent)
        return message_id

    def _send_text_only(self, title: str, details: str,
                        reply_markup: dict | None = None, silent: bool = False) -> int | None:
        """Сповіщення без зображення: заголовок + деталі однією або кількома sendMessage.
        Клавіатура — на першій частині. Повертає message_id першої частини."""
        text = f"{title}\n\n{details}" if details else title
        message_id = self._send_chunks(text, reply_markup, silent)
        log.info("Сповіщення надіслано текстом (без зображення)")
        return message_id

    def _send_chunks(self, text: str, reply_markup: dict | None = None,
                     silent: bool = False) -> int | None:
        """Шле текст частинами; повертає message_id першої. Якщо хоч одну не вдалося
        надіслати — кидає TelegramError, щоб OutageMonitor не зберіг новий хеш і
        повторив спробу в наступному циклі."""
        chunks = split_message(text)
        first_id: int | None = None
        for i, chunk in enumerate(chunks, 1):
            ok, message_id = self._send_text_attempts(
                chunk, reply_markup=reply_markup if i == 1 else None, silent=silent)
            if not ok:
                raise TelegramError(
                    "sendMessage", 0,
                    f"не вдалося надіслати частину {i}/{len(chunks)} після всіх спроб",
                )
            if i == 1:
                first_id = message_id
        return first_id

    def _send_text_attempts(self, text: str, attempts: int = 3,
                            reply_markup: dict | None = None,
                            silent: bool = False) -> tuple[bool, int | None]:
        mk = {"reply_markup": reply_markup} if reply_markup else {}
        if silent:
            mk["silent"] = True
        for n in range(1, attempts + 1):
            try:
                payload = self.tg.send_message(text, **mk)
                return True, _message_id(payload)
            except (TelegramError, requests.RequestException) as exc:
                log.warning("sendMessage (спроба %s/%s): %s", n, attempts, exc)
                if n < attempts:
                    time.sleep(2)
        log.error("Не вдалося надіслати деталі змін у Telegram")
        return False, None

    def _send_text_with_retry(self, text: str, attempts: int = 3) -> bool:
        return self._send_text_attempts(text, attempts)[0]

