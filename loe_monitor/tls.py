"""TLS: постійна копія кореневих сертифікатів (cacert.pem) і сесії requests.

У режимі --onefile PyInstaller розпаковує certifi у %TEMP%\\_MEIxxxxxx. Якщо програма
працює днями, Windows (Storage Sense / очищення диска / антивірус) може видалити цю
теку, і requests падає з «OSError: Could not find a suitable TLS CA certificate
bundle». Тому копіюємо cacert.pem в постійне місце й щоразу перевіряємо, що він є.
"""
from __future__ import annotations

import os
import shutil
import threading

import requests
from requests.adapters import HTTPAdapter

from .constants import DATA_DIR
from .utils import log, resource_path

_CA_LOCK = threading.Lock()
_CA_PATH: str | None = None


def _ca_source_candidates() -> list[str]:
    paths: list[str] = []
    try:
        import certifi
        paths.append(certifi.where())
    except Exception:
        pass
    paths.append(resource_path(os.path.join("certifi", "cacert.pem")))
    return [p for p in paths if p and os.path.isfile(p)]


def _ca_target_dirs() -> list[str]:
    dirs = [DATA_DIR]
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    dirs.append(os.path.join(local, "LoeOutageMonitor"))
    return dirs


def ensure_ca_bundle() -> str | None:
    """Повертає шлях до існуючого cacert.pem у постійному каталозі (відновлює його
    за потреби). None — якщо відновити не вдалося (тоді requests спробує стандартний)."""
    global _CA_PATH
    with _CA_LOCK:
        if _CA_PATH and os.path.isfile(_CA_PATH):
            return _CA_PATH
        sources = _ca_source_candidates()
        for folder in _ca_target_dirs():
            target = os.path.join(folder, "cacert.pem")
            try:
                if sources:
                    src = sources[0]
                    need_copy = (not os.path.isfile(target)
                                 or os.path.getsize(target) != os.path.getsize(src))
                    if need_copy:
                        os.makedirs(folder, exist_ok=True)
                        tmp = target + ".tmp"
                        shutil.copyfile(src, tmp)
                        os.replace(tmp, target)
                if os.path.isfile(target) and os.path.getsize(target) > 0:
                    _CA_PATH = target
                    return target
            except OSError as exc:
                log.warning("Не вдалося підготувати cacert.pem у %s: %s", folder, exc)
        if sources:                      # крайній варіант — використати джерело як є
            _CA_PATH = sources[0]
            return _CA_PATH
        return None


class SafeTlsAdapter(HTTPAdapter):
    """HTTPAdapter, який перед кожним запитом гарантує наявність файлу cacert.pem."""

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        if verify is True and str(request.url).lower().startswith("https"):
            path = ensure_ca_bundle()
            if path:
                verify = path
        return super().send(request, stream=stream, timeout=timeout, verify=verify,
                            cert=cert, proxies=proxies)


def make_session(max_retries=None) -> requests.Session:
    session = requests.Session()
    adapter = SafeTlsAdapter(max_retries=max_retries) if max_retries is not None else SafeTlsAdapter()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session
