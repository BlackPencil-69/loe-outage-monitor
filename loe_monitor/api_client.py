"""Клієнт API Львівобленерго."""
from __future__ import annotations

import copy
import threading
import time
from collections import OrderedDict

from urllib3.util.retry import Retry

from .constants import (
    DEFAULT_API_URL, DEFAULT_SITE_URL, DEFAULT_USER_AGENT, IMAGE_CACHE_SIZE, IMAGE_CACHE_TTL,
    MENU_CACHE_TTL,
)
from .parser import extract_menu_items
from .tls import make_session
from .utils import url_origin


class LoeApiClient:
    def __init__(self, api_url: str = DEFAULT_API_URL, site_url: str = DEFAULT_SITE_URL,
                 user_agent: str = DEFAULT_USER_AGENT) -> None:
        self.api_url = api_url
        retry = Retry(
            total=3, backoff_factor=1.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["GET"]),
        )
        self.session = make_session(max_retries=retry)
        self.session.headers.update({
            "User-Agent": user_agent,
            "Referer": site_url,
            "Origin": url_origin(site_url),
            "Accept": "application/ld+json, application/json;q=0.9, */*;q=0.8",
            "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.5",
        })

        self._cache_lock = threading.Lock()
        self._cache: tuple[float, list[dict]] | None = None   # (момент отримання, menuItems)
        self._img_lock = threading.Lock()
        self._img_cache: OrderedDict = OrderedDict()          # url → (момент, bytes)

    def fetch_menu_items(self, use_cache: bool = True) -> list[dict]:
        """menuItems з API. З `use_cache=True` повторні виклики протягом MENU_CACHE_TTL
        отримують копію попередньої відповіді; `use_cache=False` завжди йде в мережу
        (і оновлює кеш). Блокування на час запиту не дає потокам завантажувати одне й те саме."""
        with self._cache_lock:
            now = time.monotonic()
            if use_cache and self._cache is not None and now - self._cache[0] < MENU_CACHE_TTL:
                return copy.deepcopy(self._cache[1])
            resp = self.session.get(self.api_url, timeout=(10, 30))
            resp.raise_for_status()
            items = extract_menu_items(resp.json())
            self._cache = (time.monotonic(), items)
            return copy.deepcopy(items)

    def fetch_menu_item(self) -> dict:
        """Зворотна сумісність: лише перший елемент."""
        return self.fetch_menu_items()[0]

    def download_image(self, url: str) -> bytes:
        """Офіційна картинка графіка (`*_GPV-mobile.png`). Потокобезпечний кеш за URL:
        розсилка, кнопки /grafik і малювання змін беруть ОДНІ й ті самі байти (а Telegram-клієнт
        за їхнім sha1 шле вже відомий file_id) — файл тягнеться з сайту раз на IMAGE_CACHE_TTL.
        Ім'я файлу на сервері містить унікальний префікс, тож нова картинка = новий URL."""
        with self._img_lock:                     # інші потоки чекають на перше завантаження
            hit = self._img_cache.get(url)
            if hit is not None and time.monotonic() - hit[0] < IMAGE_CACHE_TTL:
                self._img_cache.move_to_end(url)
                return hit[1]
            resp = self.session.get(
                url, timeout=(10, 60),
                headers={"Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8"},
            )
            resp.raise_for_status()
            if not resp.content:
                raise ValueError("Порожня відповідь при завантаженні зображення")
            self._img_cache[url] = (time.monotonic(), resp.content)
            self._img_cache.move_to_end(url)
            while len(self._img_cache) > IMAGE_CACHE_SIZE:
                self._img_cache.popitem(last=False)
            return resp.content

