"""Ядро моніторингу: перевірка графіків, diff, сповіщення, збереження стану."""
from __future__ import annotations

import copy
import threading
import time
from datetime import date, datetime, timedelta

from .constants import DEFAULT_API_BASE
from .diff_engine import (
    KIND_NEW, KIND_TOMORROW_FIRST, KIND_TOMORROW_UPDATE, append_fallback_text,
    build_notification, diff_schedules,
)
from .parser import (
    absolute_media_url, extract_date_from_url, extract_schedule_date, has_no_outage_marker,
    html_to_text, is_archive_item, is_mobile_image, item_raw_html, parse_schedule_from_html,
    pick_gpv_image,
)
from .renderer import GridNotFound, draw_diff_overlay
from .storage import StateStore, compute_hash
from .utils import kyiv_now, log


class OutageMonitor:
    def __init__(self, api, notifier, state: StateStore, clock=kyiv_now,
                 media_base: str = DEFAULT_API_BASE, watermark: str = "",
                 history=None) -> None:
        self.api, self.notifier, self.state, self.clock = api, notifier, state, clock
        self.media_base = media_base
        self.watermark = watermark            # WATERMARK_TEXT: офіційна картинка вже має брендинг ЛОЕ — не малюється
        self.history = history                # HistoryStore (history.json) або None
        self._latest_lock = threading.Lock()
        self._latest: dict = {}           # дата → нормалізований запис останньої перевірки
        self.last_sent: list = []         # дати графіків, розіслані в останньому check_once (для toast)
        self.state.load()
        self._backfill_history()

    def latest_schedules(self) -> dict:
        """Знімок графіків з останнього check_once: {date: {"image_url", "text", "groups",
        "date"}}. Не робить HTTP-запитів; до першої перевірки порожній. Повертає копію."""
        with self._latest_lock:
            return copy.deepcopy(self._latest)

    def _official_image(self, image_url: str | None) -> bytes | None:
        """Байти офіційної картинки графіка (`*_GPV-mobile.png`) через кеш LoeApiClient.
        None — картинки немає або її не вдалося завантажити (тоді діє фолбек сповіщувача:
        Telegram сам візьме фото за URL, а за потреби — текст)."""
        if not image_url:
            return None
        try:
            return self.api.download_image(image_url)
        except Exception as exc:
            log.warning("Не вдалося завантажити офіційну картинку %s: %s", image_url, exc)
            return None

    def _build_overlay(self, image_url: str | None, diff) -> bytes | None:
        """Офіційна картинка з кольоровими рамками/плажками ПРЯМО на змінених картках.
        None — малювати нічого або не вдалося (змін по групах немає, картинки немає/не
        завантажилась, сітку 2×6 не розпізнано, збій Pillow): тоді йде ЧИСТА офіційна картинка,
        а зміни лишаються в текстовому підписі."""
        if diff is None or diff.is_empty() or not image_url:
            return None
        base = self._official_image(image_url)
        if base is None:
            return None
        try:
            started = time.perf_counter()
            png = draw_diff_overlay(base, diff)
            if png is base:
                return None                                # жодна змінена група не в сітці
            log.info("Зміни (%d груп) намальовано на офіційній картинці: %d КБ за %.0f мс",
                     len(diff.changed_groups()), len(png) // 1024,
                     (time.perf_counter() - started) * 1000)
            return png
        except GridNotFound as exc:
            log.warning("Сітку карток на картинці ЛОЕ не розпізнано (%s) — надсилаю оригінал "
                        "із текстовим описом змін", exc)
            return None
        except Exception:
            log.exception("Не вдалося намалювати зміни — надсилаю оригінальну картинку")
            return None

    def _prepare_item(self, item: dict, today: date) -> dict | None:
        """menuItem → нормалізований запис; None — архів, порожній елемент або елемент без
        тексту й без зображення ГПВ.

        Зображення: `slug` (офіційна мобільна `*_GPV-mobile.png`) → `imageUrl` (десктопна
        `*_GPV.png`) → None (аварійні ГАВ/СГАВ: працює текстовий fallback).
        Текст для парсингу груп: `rawHtml`, а якщо порожній — `rawMobileHtml`."""
        if is_archive_item(item):
            return None
        raw_html = item_raw_html(item)
        image_rel = pick_gpv_image(item)
        if image_rel is None and not raw_html.strip():
            return None                                   # порожній елемент / лише зображення без _GPV

        image_url = absolute_media_url(image_rel, self.media_base) if image_rel else None
        if image_url is None:
            log.info("Немає зображення _GPV (slug=%r, imageUrl=%r) — сповіщення буде текстовим",
                     item.get("slug"), item.get("imageUrl"))
        elif not is_mobile_image(image_url):
            log.info("Мобільної картинки (slug) немає — використовую десктопну %s", image_rel)

        text = html_to_text(raw_html)
        if image_url is None and not text:
            log.info("Елемент без зображення ГПВ і без тексту — пропускаю")
            return None

        groups = parse_schedule_from_html(raw_html)
        if not groups:
            log.warning("У rawHtml не знайдено груп із відключеннями (формат змінився або ГПВ скасовано?)")

        sched_date = (extract_schedule_date(text, today)
                      or (extract_date_from_url(image_url) if image_url else None))
        return {"image_url": image_url, "text": text, "groups": groups, "date": sched_date}

    def today(self) -> date:
        """Сьогоднішня дата за годинником монітора (Europe/Kyiv)."""
        return self.clock().date()

    def _index_by_date(self, prepared: list, today: date, warn: bool = True) -> dict:
        """Один запис на дату (ключ state.json). Спершу елементи з відомою датою (стабільне
        сортування зберігає порядок API); без дати — сьогоднішня, якщо вона не зайнята."""
        by_date: dict = {}
        for p in sorted(prepared, key=lambda x: x["date"] is None):
            if p["date"] is None:
                p["date"] = today
                if warn:
                    log.warning("Не вдалося визначити дату графіка — використовую сьогоднішню (%s)",
                                today)
            if p["date"] in by_date:
                if warn:
                    log.warning("Кілька елементів menuItems на %s — обробляю лише перший",
                                p["date"])
                continue
            by_date[p["date"]] = p
        return by_date

    def _collect(self, force: bool, today: date) -> dict:
        """{дата: нормалізований запис} з menuItems. Без `force` — через кеш LoeApiClient
        (TTL MENU_CACHE_TTL = 35 с, потокобезпечний); `force=True` скидає кеш і йде в мережу."""
        items = self.api.fetch_menu_items(use_cache=not force)
        prepared = [p for p in (self._prepare_item(it, today) for it in items) if p]
        return self._index_by_date(prepared, today, warn=False)

    def current_schedule(self, force: bool = False) -> dict | None:
        """Поточний графік для команди /grafik (без змін у state.json).

        Пріоритет: графік на сьогодні → найближчий майбутній → найновіший із застарілих.
        Повертає {"image_url", "text", "groups", "date", "png"} або None, якщо графіків немає;
        "png" — байти ОФІЦІЙНОЇ мобільної картинки ЛОЕ (з кешу LoeApiClient, без жодних змін)
        або None, якщо картинки немає / не завантажилась.
        `force=True` — оминути кеш API (кнопка «🔄 Оновити»)."""
        today = self.today()
        by_date = self._collect(force, today)
        if not by_date:
            return None
        upcoming = sorted(d for d in by_date if d > today)
        chosen_date = (today if today in by_date else upcoming[0] if upcoming
                       else max(by_date))
        chosen = by_date[chosen_date]
        chosen["png"] = self._official_image(chosen["image_url"])
        return chosen

    def schedule_for_date(self, target: date, force: bool = False,
                          render: bool = True) -> dict | None:
        """Графік саме на `target` (кнопки «Сьогодні»/«Завтра»/«Баланс»/«Оновити»).
        None — на цю дату в API нічого немає. `render=False` — без картинки (для текстових звітів)."""
        by_date = self._collect(force, self.today())
        chosen = by_date.get(target)
        if chosen is None:
            return None
        chosen["png"] = self._official_image(chosen["image_url"]) if render else None
        return chosen

    # ---- історія відключень (history.json) ----
    def _backfill_history(self) -> None:
        """Після оновлення програми: усі дати зі state.json потрапляють в історію одразу."""
        if self.history is None:
            return
        try:
            added = self.history.ensure_from_state(self.state.data)
            self.history.prune(self.clock().date())
            if added:
                log.info("history.json: додано %d діб зі state.json", added)
        except Exception:
            log.exception("Не вдалося заповнити history.json зі state.json")

    def _record_history(self, sched_date: date, groups: dict, updated_at: str,
                        only_if_missing: bool = False, allow_empty: bool = False) -> None:
        """Запис за дату ПЕРЕЗАПИСУЄТЬСЯ найсвіжішим станом. Помилка історії ніколи
        не ламає моніторинг."""
        if self.history is None:
            return
        try:
            self.history.record_schedule(sched_date, groups, updated_at, only_if_missing,
                                         allow_empty)
        except Exception:
            log.exception("Не вдалося оновити history.json за %s", sched_date)

    def _archive_expired(self, day: date, entry: dict) -> None:
        self.history.ensure_from_state({day.isoformat(): entry})

    def _prune_state(self, today: date) -> None:
        """state.json.prune: застарілі дати спершу гарантовано потрапляють в history.json."""
        if self.history is None:
            self.state.prune(today)
            return
        self.state.prune(today, on_expire=self._archive_expired)
        try:
            self.history.prune(today)
        except Exception:
            log.exception("Не вдалося почистити history.json")

    def check_once(self) -> str:
        """Один цикл перевірки ВСІХ menuItems (сьогодні, завтра …), кожна дата — незалежно.
        Повертає найвищий статус: 'sent' > 'stale' > 'unchanged'.
        Якщо обробка котроїсь дати впала — решту все одно обробляємо, а перша помилка
        піднімається в кінці (стан невдалої дати не зберігається → повтор у наступному циклі)."""
        items = self.api.fetch_menu_items(use_cache=False)
        now = self.clock()
        today = now.date()
        self.last_sent = []

        prepared = [p for p in (self._prepare_item(it, today) for it in items) if p]
        if not prepared:
            log.warning("У menuItems немає елементів з rawHtml чи зображенням ГПВ")
            return "unchanged"

        by_date = self._index_by_date(prepared, today)     # один запис на дату

        with self._latest_lock:
            self._latest = copy.deepcopy(by_date)

        results: list = []
        first_error: Exception | None = None
        for sched_date in sorted(by_date):
            try:
                results.append(self._process(by_date[sched_date], now))
            except Exception as exc:
                log.error("Не вдалося обробити графік на %s: %s", sched_date, exc)
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
        for status in ("sent", "stale"):
            if status in results:
                return status
        return "unchanged"

    @staticmethod
    def _is_variant_switch(prev: dict, image_url: str | None, groups: dict,
                           fallback_text: str) -> bool:
        """Єдина відмінність від збереженого запису — десктопна `_GPV.png` → мобільна
        `_GPV-mobile.png`: розпарсені групи/текст ті самі (старий хеш відтворюється
        з тих самих даних). Реальна зміна графіка чи файлу картинки сюди не потрапляє."""
        prev_url = prev.get("image_url")
        if not (prev_url and image_url and prev_url != image_url):
            return False
        if not is_mobile_image(image_url) or is_mobile_image(prev_url):
            return False
        return compute_hash(prev_url, groups, fallback_text) == prev.get("hash")

    def _process(self, p: dict, now: datetime) -> str:
        today = now.date()
        tomorrow = today + timedelta(days=1)
        sched_date, image_url, groups = p["date"], p["image_url"], p["groups"]
        fallback_text = p["text"] if not groups else ""   # без груп текст — єдина «суть» графіка
        # Явне «відключень немає» без груп — теж фінальний стан доби (нулі в /stats).
        no_outages = not groups and has_no_outage_marker(p["text"])

        key = sched_date.isoformat()
        digest = compute_hash(image_url, groups, fallback_text)
        prev = self.state.data.get(key)
        if prev and prev.get("hash") != digest and self._is_variant_switch(
                prev, image_url, groups, fallback_text):
            # Оновлення програми: раніше брали десктопну `_GPV.png`, тепер мобільну (`slug`).
            # Графік той самий — мовчки переписуємо запис, без повторної розсилки.
            log.info("Графік на %s: перехід на мобільну картинку без змін у графіку", key)
            with self.state.lock:
                self.state.data[key] = {**prev, "image_url": image_url, "hash": digest}
                self.state.save()
            prev = self.state.data[key]
        if prev and prev.get("hash") == digest:
            log.info("Без змін (графік на %s)", key)
            # Самовідновлення: якщо history.json загублено, а state.json живий — дописуємо дату.
            self._record_history(sched_date, groups,
                                 prev.get("updated_at") or now.isoformat(timespec="seconds"),
                                 only_if_missing=True, allow_empty=no_outages)
            return "unchanged"

        entry = {
            "image_url": image_url,
            "hash": digest,
            "parsed_groups": groups,
            "is_first_broadcast": prev is None,
            "updated_at": now.isoformat(timespec="seconds"),
        }

        if sched_date < today:
            log.info("Графік на %s застарів — зберігаю без сповіщення", key)
            with self.state.lock:                 # state.json читає й ReminderWorker
                self.state.data[key] = entry
                self._record_history(sched_date, groups, entry["updated_at"],
                                     allow_empty=no_outages)
                self._prune_state(today)
                self.state.save()
            return "stale"

        if sched_date == tomorrow:
            kind = KIND_TOMORROW_FIRST if prev is None else KIND_TOMORROW_UPDATE
        else:
            kind = KIND_NEW
        diff = diff_schedules(prev.get("parsed_groups") or {}, groups) if prev else None

        title, details = build_notification(kind, sched_date, groups, diff)
        details = append_fallback_text(details, fallback_text)

        # Новий графік (prev is None) або зміни лише в деталях без різниці в групах → ЧИСТА
        # офіційна мобільна картинка (png=None: сповіщувач бере її з кешу LoeApiClient).
        # Оновлення зі змінами в групах → та сама картинка з рамками/плажками на змінених картках. Збираємо ОДИН раз
        # на всю розсилку; file_id у TelegramClient кешується за sha1 байтів.
        png = self._build_overlay(image_url, diff)
        log.info("Новий/змінений графік на %s (%s) — надсилаю сповіщення", key, kind)
        send_kwargs = {"image": png} if png is not None else {}
        self.notifier.send(image_url, title, details, **send_kwargs)

        # Стан зберігаємо лише після успішної відправки — інакше повторимо в наступному циклі.
        with self.state.lock:                     # state.json читає й ReminderWorker
            self.state.data[key] = entry
            self._record_history(sched_date, groups, entry["updated_at"],
                                     allow_empty=no_outages)
            self._prune_state(today)
            self.state.save()
        self.last_sent.append(sched_date)
        return "sent"

