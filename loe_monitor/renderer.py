"""Візуальний Diff ПРЯМО НА офіційній мобільній картинці ЛОЕ (`*_GPV-mobile.png`), Pillow.

Бот не малює графік сам. Коли графік ОНОВЛЮЄТЬСЯ і в групах є зміни, на офіційній картинці
розпізнається сітка 12 карток (6 рядів × 2 колонки) і змінені картки отримують:
  • зелену рамку + плажку «-2 год»   — відключень стало менше;
  • червону рамку + плажку «+1,5 год» — відключень стало більше;
  • бурштинову рамку + плажку «Змінено» — години змістились без зміни тривалості;
  • знизу картки — рядок «Було: HH:MM-HH:MM» (або «Було: електроенергія є»).

Розпізнавання сітки — за пікселями (без жорстких координат, бо висота картинки залежить від
кількості інтервалів): ряди шукаються за профілем «не білого» на білому фоні, колонки й межі
карток — за кольором сірої картки. Рядок «Було» ставиться ОДРАЗУ під поточними годинами своєї
картки (невеликий зазор CLEAN_GAP), а висота змінного ряду підганяється рівно під нього:
  • місця бракує → ряд розрізається горизонтально над нижнім заокругленням, у розріз вставляється
    смужка (білий фон зовні, колір картки всередині — розтягнутий «чистий» піксельний рядок),
    а нижня частина зсувається вниз;
  • місця забагато (у ЛОЕ картки мають запас знизу) → зайві «чисті» рядки під текстом
    вирізаються, а нижня частина підтягується вгору — без порожнього проміжку між поточними
    годинами та «Було».
Заокруглені кути та тіні ЛОЕ лишаються недоторканими.

Не вдалося розпізнати сітку (формат картинки змінився) → `GridNotFound`: викликач
надсилає оригінал, а зміни лишаються у текстовому підписі. Усі розміри масштабуються
за шириною картинки (еталон 710 px). Публічний API: `draw_diff_overlay(bytes, diff)`.
"""
from __future__ import annotations

import io
import math
import os
import threading
from dataclasses import dataclass
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw, ImageFont

from .intervals import fmt_delta, fmt_minutes, group_sort_key
from .utils import log, resource_path

__all__ = ["draw_diff_overlay", "GridNotFound", "fmt_delta"]

# ──────────────────────────────────────────────────────────────────────────────
# Параметри для ЕТАЛОННОЇ ширини 710 px (далі × ширина/710)
# ──────────────────────────────────────────────────────────────────────────────
REF_W = 710
MIN_SCALE = 0.4
BORDER = 4.5                    # товщина кольорової рамки
PILL_H, PILL_R = 26, 10         # плажка-пігулка (висота, радіус)
PILL_FONT = 16
PILL_PAD_X = 10                 # горизонтальний відступ тексту в плажці
PILL_TOP, PILL_RIGHT = 11, 12   # відступи плажки від верхнього/правого краю картки
WAS_FONT, WAS_LINE = 16, 21     # рядок «Було: …»
WAS_PAD_X, WAS_PAD_BOTTOM = 14, 12
CLEAN_GAP = 10                  # зазор між поточними годинами (низом тексту) й рядком «Було»
SS = 4                          # супер-семплінг масок кутів/рамок
PNG_COMPRESS = 3

# розпізнавання сітки
NONWHITE_BELOW = 246            # піксель «не білий», якщо min(R,G,B) < 246
CARD_TOL = 6                    # допуск кольору картки (оригінал — рівний колір)
ROW_THRESHOLDS = (0.6, 0.5, 0.7, 0.4)
CLEAN_FRACTION = 0.997          # частка пікселів кольору картки в «чистому» рядку (≈ жодного стороннього
                                # пікселя: навіть крапка над «ї» робить рядок «не чистим»)

# ──────────────────────────────────────────────────────────────────────────────
# Кольори
# ──────────────────────────────────────────────────────────────────────────────
WHITE = (255, 255, 255)
GREEN, RED, AMBER = "#1E8449", "#C0392B", "#D68910"
_MODE_COLOR = {"less": GREEN, "more": RED, "shift": AMBER}


class GridNotFound(ValueError):
    """На картинці не знайдено сітку 2×6 карток підгруп 1.1–6.2."""


# ──────────────────────────────────────────────────────────────────────────────
# Шрифти
# ──────────────────────────────────────────────────────────────────────────────
_WIN_FONTS = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
_FONT_CANDIDATES = {
    True: [                                         # жирний
        resource_path("fonts/bold.ttf"), resource_path("fonts/segoeuib.ttf"),
        resource_path("fonts/arialbd.ttf"), resource_path("fonts/calibrib.ttf"),
        *(os.path.join(_WIN_FONTS, n) for n in ("segoeuib.ttf", "arialbd.ttf", "calibrib.ttf")),
        # запасні шляхи для запуску з вихідного коду на Linux/macOS
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/Library/Fonts/Arial Bold.ttf",
    ],
    False: [                                        # звичайний
        resource_path("fonts/regular.ttf"), resource_path("fonts/segoeui.ttf"),
        resource_path("fonts/arial.ttf"), resource_path("fonts/calibri.ttf"),
        *(os.path.join(_WIN_FONTS, n) for n in ("segoeui.ttf", "arial.ttf", "calibri.ttf")),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/Library/Fonts/Arial.ttf",
    ],
}


@lru_cache(maxsize=None)
def _font_path(bold: bool) -> str | None:
    for path in _FONT_CANDIDATES[bold]:
        try:
            if os.path.isfile(path):
                ImageFont.truetype(path, 12)            # перевірка, що файл придатний
                return path
        except Exception:
            continue
    log.warning("Не знайдено TrueType-шрифт із кирилицею (%s) — використовую вбудований "
                "шрифт Pillow; покладіть fonts/bold.ttf і fonts/regular.ttf поруч із програмою",
                "жирний" if bold else "звичайний")
    return None


_FONT_CACHE: dict = {}
_FONT_LOCK = threading.Lock()


def _font(bold: bool, size: int):
    """Шрифт (жирний/звичайний, розмір) з кешем. Резервний `load_default()` у кеш НЕ
    потрапляє: у --onefile бандл розпаковується в %TEMP%\\_MEIxxxx, який Windows може
    прибрати посеред роботи. Тоді шлях скидається й шукається наново (системні шрифти
    Windows) — інакше кирилиця на PNG назавжди перетворилась би на «квадратики»."""
    key = (bold, size)
    with _FONT_LOCK:
        cached = _FONT_CACHE.get(key)
        if cached is not None:
            return cached
        for _ in (0, 1):
            path = _font_path(bold)
            if not path:
                break
            try:
                font = ImageFont.truetype(path, size)
            except Exception:
                _font_path.cache_clear()                # файл зник — шукаємо інший
                continue
            _FONT_CACHE[key] = font
            return font
        try:
            return ImageFont.load_default(size)         # Pillow ≥ 10.1
        except Exception:
            return ImageFont.load_default()


def _tw(font, text: str) -> float:
    try:
        return font.getlength(text)
    except AttributeError:                              # дуже старий Pillow / bitmap-шрифт
        return font.getsize(text)[0]


def _fit(text: str, bold: bool, size: int, max_w: float, min_size: int = 12):
    """Шрифт найбільшого розміру ≤ size, у якому `text` вміщується в max_w."""
    while size > min_size:
        font = _font(bold, size)
        if _tw(font, text) <= max_w:
            return font
        size -= 2
    return _font(bold, min_size)


def _text(d: ImageDraw.ImageDraw, xy, text: str, font, fill, anchor: str = "lm") -> None:
    """Текст із прив'язкою (l/m/r + m). Для bitmap-шрифту (без anchor) — ручне вирівнювання."""
    try:
        d.text(xy, text, font=font, fill=fill, anchor=anchor)
    except (ValueError, TypeError):
        x, y = xy
        w = _tw(font, text)
        if anchor[0] == "m":
            x -= w / 2
        elif anchor[0] == "r":
            x -= w
        d.text((x, y - getattr(font, "size", 11) / 2), text, font=font, fill=fill)


def _wrap(text: str, font, max_w: float) -> list:
    lines, cur = [], ""
    for word in text.split(" "):
        trial = f"{cur} {word}" if cur else word
        if cur and _tw(font, trial) > max_w:
            lines.append(cur)
            cur = word
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines


def _ellipsize(text: str, font, max_w: float) -> str:
    if _tw(font, text) <= max_w:
        return text
    while len(text) > 1 and _tw(font, text + "…") > max_w:
        text = text[:-1]
    return text.rstrip() + "…"


# ──────────────────────────────────────────────────────────────────────────────
# Примітиви малювання (згладжені заокруглені прямокутники)
# ──────────────────────────────────────────────────────────────────────────────
@lru_cache(maxsize=32)
def _corners(r: int) -> tuple:
    """Згладжені маски чвертей кола радіуса r: (tl, tr, bl, br)."""
    big = Image.new("L", (2 * r * SS, 2 * r * SS), 0)
    ImageDraw.Draw(big).ellipse((0, 0, 2 * r * SS - 1, 2 * r * SS - 1), fill=255)
    full = big.reduce(SS)                               # 2r × 2r
    return (full.crop((0, 0, r, r)), full.crop((r, 0, 2 * r, r)),
            full.crop((0, r, r, 2 * r)), full.crop((r, r, 2 * r, 2 * r)))


def _rrect(canvas: Image.Image, d: ImageDraw.ImageDraw, box, r: int, fill: str) -> None:
    x0, y0, x1, y1 = (int(round(v)) for v in box)
    r = max(0, min(r, (x1 - x0) // 2, (y1 - y0) // 2))
    if r == 0:
        d.rectangle((x0, y0, x1 - 1, y1 - 1), fill=fill)
        return
    if x1 - x0 > 2 * r:
        d.rectangle((x0 + r, y0, x1 - r - 1, y1 - 1), fill=fill)
    if y1 - y0 > 2 * r:
        d.rectangle((x0, y0 + r, x0 + r - 1, y1 - r - 1), fill=fill)
        d.rectangle((x1 - r, y0 + r, x1 - 1, y1 - r - 1), fill=fill)
    tl, tr, bl, br = _corners(r)
    canvas.paste(fill, (x0, y0, x0 + r, y0 + r), tl)
    canvas.paste(fill, (x1 - r, y0, x1, y0 + r), tr)
    canvas.paste(fill, (x0, y1 - r, x0 + r, y1), bl)
    canvas.paste(fill, (x1 - r, y1 - r, x1, y1), br)


# ──────────────────────────────────────────────────────────────────────────────
# Дані: що малювати
# ──────────────────────────────────────────────────────────────────────────────
@dataclass
class _Card:
    group: str
    mode: str                   # less | more | shift
    badge: str                  # «-2 год» / «+1,5 год» / «Змінено»
    was_text: str               # «Було: 18:00-20:00» або «Було: електроенергія є»


def _cards_from_diff(diff) -> list:
    """Лише ЗМІНЕНІ групи → що намалювати (режим, плажка, рядок «Було»)."""
    cards = []
    for group in sorted(diff.changed_groups(), key=group_sort_key):
        old, _new = diff.intervals_for(group)
        delta = diff.delta_minutes(group)
        if delta < 0:
            mode, badge = "less", fmt_delta(delta)
        elif delta > 0:
            mode, badge = "more", fmt_delta(delta)
        else:
            mode, badge = "shift", "Змінено"
        was = ("електроенергія є" if not old else
               ", ".join(f"{fmt_minutes(s)}-{fmt_minutes(e)}" for s, e in old))
        cards.append(_Card(group, mode, badge, f"Було: {was}"))
    return cards


def _flatten(im: Image.Image) -> Image.Image:
    """Будь-який режим (P, RGBA, LA …) → RGB на білому тлі."""
    if im.mode == "RGB":
        return im.copy()
    rgba = im.convert("RGBA")
    bg = Image.new("RGB", rgba.size, WHITE)
    bg.paste(rgba, mask=rgba.getchannel("A"))
    return bg


def _parse_group(group: str):
    """«3.2» → (ряд 0-based, колонка 0-based); None, якщо це не клітинка сітки 6×2."""
    try:
        a, b = (int(p) for p in group.split("."))
    except ValueError:
        return None
    return (a - 1, b - 1) if 1 <= a <= 6 and 1 <= b <= 2 else None


# ──────────────────────────────────────────────────────────────────────────────
# Розпізнавання сітки 2×6 за пікселями
# ──────────────────────────────────────────────────────────────────────────────
@dataclass
class _Rect:
    x1: int
    y1: int
    x2: int
    y2: int

    @property
    def w(self) -> int:
        return self.x2 - self.x1

    @property
    def h(self) -> int:
        return self.y2 - self.y1


@dataclass
class _Grid:
    cells: list                 # [ряд 0..5][колонка 0..1] → _Rect (піксельні межі картки)
    mask: Image.Image           # маска кольору картки (L: 255 — піксель кольору картки)
    radius: int                 # радіус заокруглення кутів, px


def _runs(profile: bytes, thr: float, min_len: int = 1, merge_gap: int = 0) -> list:
    """Неперервні відрізки [a, b), де profile[i] >= thr; близькі (зазор ≤ merge_gap) зливаються."""
    out: list = []
    start = None
    for i, v in enumerate(profile):
        if v >= thr:
            if start is None:
                start = i
        elif start is not None:
            out.append([start, i])
            start = None
    if start is not None:
        out.append([start, len(profile)])
    merged: list = []
    for seg in out:
        if merged and seg[0] - merged[-1][1] <= merge_gap:
            merged[-1][1] = seg[1]
        else:
            merged.append(seg)
    return [tuple(s) for s in merged if s[1] - s[0] >= min_len]


def _card_color(rgb: Image.Image) -> tuple:
    """Найчастіший неколірний (сірий) відтінок, що не є білим тлом, — колір карток."""
    probe = rgb
    if rgb.width * rgb.height > 1_500_000:                       # не рахуємо мільйони кольорів
        probe = rgb.resize((max(1, rgb.width // 2), max(1, rgb.height // 2)), Image.NEAREST)
    colors = probe.getcolors(maxcolors=probe.width * probe.height) or []
    for _count, c in sorted(colors, reverse=True)[:400]:
        if min(c) < 248 and max(c) - min(c) <= 14 and 190 <= sum(c) / 3 <= 250:
            return c
    raise GridNotFound("не знайдено сірий колір карток")


def _near_mask(rgb: Image.Image, color: tuple, tol: int) -> Image.Image:
    diff = ImageChops.difference(rgb, Image.new("RGB", rgb.size, color))
    r, g, b = diff.split()
    return ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v <= tol else 0)


def _nonwhite_mask(rgb: Image.Image) -> Image.Image:
    r, g, b = rgb.split()
    return ImageChops.darker(ImageChops.darker(r, g), b).point(
        lambda v: 255 if v < NONWHITE_BELOW else 0)


def _estimate_radius(mask: Image.Image, rect: _Rect) -> int:
    """Скільки верхніх рядків картки лівий край маски ще «з'їдений» заокругленням."""
    limit = max(6, int(0.1 * rect.w))
    for k in range(limit):
        row = mask.crop((rect.x1 - 2, rect.y1 + k, rect.x1 + limit, rect.y1 + k + 1)).tobytes()
        first = next((i for i, v in enumerate(row) if v), None)
        if first is not None and first <= 1:
            return max(3, k)
    return max(4, round(0.045 * rect.w))


def _find_grid(img: Image.Image) -> _Grid:
    W, H = img.size
    card = _card_color(img)
    mask = _near_mask(img, card, CARD_TOL)
    nonwhite = _nonwhite_mask(img)
    profile = nonwhite.resize((1, H), Image.BOX).tobytes()

    rows = None
    for thr in ROW_THRESHOLDS:
        cand = _runs(profile, thr * 255, min_len=max(6, int(0.05 * W)), merge_gap=3)
        if len(cand) == 6:
            rows = cand
            break
    if rows is None:
        raise GridNotFound("не знайдено 6 горизонтальних рядів карток")

    cells: list = []
    for y0, y1 in rows:
        # «найчистіший» рядок усередині ряду (без тексту) дає точні x-межі обох карток
        per_row = mask.crop((0, y0, W, y1)).resize((1, y1 - y0), Image.BOX).tobytes()
        y_clean = y0 + max(range(len(per_row)), key=per_row.__getitem__)
        line = mask.crop((0, y_clean, W, y_clean + 1)).tobytes()
        cols = _runs(line, 128, min_len=max(10, int(0.1 * W)), merge_gap=2)
        if len(cols) != 2:
            raise GridNotFound(f"у ряді {y0}–{y1} знайдено {len(cols)} колонок замість 2")
        # верх/низ ряду — крайні рядки кольору картки у кількох «безтекстових» стовпцях
        # (плажки чи бейджі перекривають лише частину з них); для обох карток ряду однакові
        ya, tops, bottoms = max(0, y0 - 4), [], []
        for x1, x2 in cols:
            for frac in (0.35, 0.6, 0.9):
                xc = x1 + int(frac * (x2 - x1))
                col = mask.crop((xc, ya, xc + 1, min(H, y1 + 4))).tobytes()
                on = [i for i, v in enumerate(col) if v]
                if on:
                    tops.append(ya + on[0])
                    bottoms.append(ya + on[-1] + 1)
        if not tops:
            raise GridNotFound("не вдалося визначити межі картки по вертикалі")
        top, bottom = min(tops), max(bottoms)
        cells.append([_Rect(x1, top, x2, bottom) for x1, x2 in cols])

    # колонки однакові в усіх рядах: беремо медіану (картки, що вже мають кольорову рамку,
    # «чистий» рядок вузить на товщину рамки — вирівнюємо їх за рештою)
    for col in (0, 1):
        for attr in ("x1", "x2"):
            vals = sorted(getattr(pair[col], attr) for pair in cells)
            median = vals[len(vals) // 2]
            for pair in cells:
                if abs(getattr(pair[col], attr) - median) <= max(6, int(0.02 * W)):
                    setattr(pair[col], attr, median)

    # перевірка правдоподібності: однакові колонки, схожі розміри, адекватні пропорції
    ref_w = cells[0][0].w
    for pair in cells:
        for c in pair:
            if abs(c.w - ref_w) > 0.08 * ref_w + 3 or c.h < 0.05 * W or c.h > 0.6 * W:
                raise GridNotFound("розміри карток не схожі на сітку ЛОЕ")
        if abs(pair[0].h - pair[1].h) > 0.12 * max(pair[0].h, pair[1].h) + 3:
            raise GridNotFound("картки одного ряду різної висоти")
        if abs(pair[0].x1 - cells[0][0].x1) > 0.02 * W or abs(pair[1].x1 - cells[0][1].x1) > 0.02 * W:
            raise GridNotFound("колонки не вирівняні між рядами")
    if cells[0][1].x1 <= cells[0][0].x2:
        raise GridNotFound("колонки перекриваються")
    return _Grid(cells, mask, _estimate_radius(mask, cells[0][0]))


def _find_cut(grid: _Grid, row: int) -> tuple:
    """(рядок розрізу, [початок «чистої» зони кожної картки ряду]) для ряду `row`.

    Розріз — найнижчий абсолютно «чистий» (лише колір картки, без тексту) піксельний рядок, спільний
    для обох карток ряду; саме його розтягуємо (або з-під нього вирізаємо зайве). Шукаємо від самого
    початку нижнього заокруглення (+ кілька рядків: на цій глибині дуга зсунута менш ніж на піксель,
    тож розтягування непомітне). Раніше пошук починався ВИЩЕ заокруглення — у низьких картках
    «Електроенергія є» текст сягає майже до дуги, пошук потрапляв усередину літер і розтягував
    їхні пікселі. Початок «чистої» зони шукається для КОЖНОЇ картки окремо — це перший рядок
    під її власним текстом, звідки й ставиться «Було»."""
    cards, mask, r = grid.cells[row], grid.mask, grid.radius
    y_bottom, y_top = max(c.y2 for c in cards), min(c.y1 for c in cards)
    height = y_bottom - y_top
    lo = y_top + int(0.5 * height)              # розріз не шукаємо вище середини ряду
    lo_top = y_top + int(0.25 * height)         # а початок «чистої» зони — не вище чверті

    def clean(card: _Rect, y: int) -> bool:
        xa, xb = card.x1 + r, card.x2 - r
        if xb - xa < 8:
            return False
        seg = mask.crop((xa, y, xb, y + 1)).tobytes()
        return seg.count(255) >= CLEAN_FRACTION * len(seg)

    y = min(y_bottom - r + int(math.sqrt(r)), y_bottom - 2)
    while y >= lo and not all(clean(c, y) for c in cards):
        y -= 1
    if y < lo:
        raise GridNotFound("під текстом картки немає чистого місця для рядка «Було»")
    tops = []
    for card in cards:
        top = y
        while top - 1 >= lo_top and clean(card, top - 1):
            top -= 1
        tops.append(top)
    return y, tops


# ──────────────────────────────────────────────────────────────────────────────
# Малювання на офіційній картинці
# ──────────────────────────────────────────────────────────────────────────────
def _draw_ring(canvas: Image.Image, rect: _Rect, radius: int, width: int, color: str) -> None:
    """Заокруглена рамка по краю картки (суцільне тло всередині не зачіпається)."""
    x1, y1, x2, y2 = rect.x1 - 1, rect.y1 - 1, rect.x2 + 1, rect.y2 + 1     # перекриває AA-край ЛОЕ
    w, h, r = x2 - x1, y2 - y1, radius + 1
    ring = Image.new("L", (w * SS, h * SS), 0)
    d = ImageDraw.Draw(ring)
    d.rounded_rectangle((0, 0, w * SS - 1, h * SS - 1), radius=r * SS, fill=255)
    inset = width * SS
    d.rounded_rectangle((inset, inset, w * SS - 1 - inset, h * SS - 1 - inset),
                        radius=max(1, r - width) * SS, fill=0)
    canvas.paste(color, (x1, y1), ring.reduce(SS))


def draw_diff_overlay(base_image_bytes: bytes, diff) -> bytes:
    """Офіційна картинка ЛОЕ з кольоровими рамками/плажками на змінених картках.

    • Змін по групах немає (`diff.is_empty()`) або жодна змінена група не лежить у сітці 6×2 —
      повертає `base_image_bytes` без змін.
    • Не вдалося розпізнати сітку → `GridNotFound`; не картинка → виняток Pillow. Викликач
      відкочується на оригінал (зміни лишаються в текстовому підписі)."""
    cards = _cards_from_diff(diff)
    if not cards:
        return base_image_bytes
    with Image.open(io.BytesIO(base_image_bytes)) as im:
        img = _flatten(im)
    W = img.width
    scale = max(MIN_SCALE, W / REF_W)

    def S(v: float) -> int:
        return max(1, int(round(v * scale)))

    targets: dict = {}                                    # ряд → [(колонка, картка)]
    for card in cards:
        pos = _parse_group(card.group)
        if pos is not None:
            targets.setdefault(pos[0], []).append((pos[1], card))
    if not targets:
        return base_image_bytes

    grid = _find_grid(img)
    f_was, line_h = _font(True, S(WAS_FONT)), S(WAS_LINE)

    # 1) план: де розрізати кожен змінений ряд і на скільки змінити його висоту
    #    (delta > 0 — вставити смужку, delta < 0 — вирізати зайві «чисті» рядки)
    gap, pad = S(CLEAN_GAP), S(WAS_PAD_BOTTOM)
    plans: dict = {}                                      # ряд → (cut_y, delta, wrap-рядки, tops)
    for row, items in targets.items():
        cut, tops = _find_cut(grid, row)
        y_bottom = max(c.y2 for c in grid.cells[row])
        wrapped = {col: _wrap(card.was_text, f_was, grid.cells[row][col].w - 2 * S(WAS_PAD_X))
                   for col, card in items}
        # «Було» стоїть одразу під текстом СВОЄЇ картки; ряд має вміщати найнижчу з таких
        want_bottom = max(tops[col] + gap + len(lines) * line_h + pad
                          for col, lines in wrapped.items())
        delta = want_bottom - y_bottom
        # вирізати можна лише зі спільної «чистої» зони (під текстом ОБОХ карток ряду)
        max_cut = max(0, cut - max(tops) - gap)
        plans[row] = (cut, max(delta, -max_cut), wrapped, tops)

    # 2) складання: розріз → смужка / вирізка → зсунута нижня частина
    out_h = img.height + sum(p[1] for p in plans.values())
    canvas = Image.new("RGB", (W, out_h), WHITE)
    prev_cut, shift = 0, 0
    shift_before: dict = {}                               # ряд → зсув ДО його розрізу
    shift_after: dict = {}                                # ряд → зсув ПІСЛЯ нього
    for row in sorted(plans):
        cut, delta, _w, _t = plans[row]
        if delta >= 0:
            canvas.paste(img.crop((0, prev_cut, W, cut)), (0, prev_cut + shift))
            if delta:
                canvas.paste(img.crop((0, cut, W, cut + 1)).resize((W, delta), Image.NEAREST),
                             (0, cut + shift))
        else:                                             # прибираємо -delta чистих рядків
            canvas.paste(img.crop((0, prev_cut, W, cut + delta)), (0, prev_cut + shift))
        shift_before[row] = shift
        shift += delta
        shift_after[row] = shift
        prev_cut = cut
    canvas.paste(img.crop((0, prev_cut, W, img.height)), (0, prev_cut + shift))

    # 3) оформлення змінених карток
    d = ImageDraw.Draw(canvas)
    f_pill = _font(True, S(PILL_FONT))
    for row, items in targets.items():
        for col, card in items:
            src = grid.cells[row][col]
            rect = _Rect(src.x1, src.y1 + shift_before[row], src.x2, src.y2 + shift_after[row])
            accent = _MODE_COLOR[card.mode]
            _draw_ring(canvas, rect, grid.radius, max(2, S(BORDER)), accent)

            pw = int(_tw(f_pill, card.badge)) + 2 * S(PILL_PAD_X)
            px2, py1 = rect.x2 - S(PILL_RIGHT), rect.y1 + S(PILL_TOP)
            _rrect(canvas, d, (px2 - pw, py1, px2, py1 + S(PILL_H)), S(PILL_R), accent)
            _text(d, (px2 - pw / 2, py1 + S(PILL_H) / 2), card.badge, f_pill, "#FFFFFF", "mm")

            lines = plans[row][2][col]
            ty = plans[row][3][col] + shift_before[row] + gap          # одразу під поточними годинами
            for i, line in enumerate(lines):
                _text(d, (rect.x1 + S(WAS_PAD_X), ty + i * line_h + line_h / 2), line, f_was,
                      accent if card.mode != "shift" else "#B9770E", "lm")

    buf = io.BytesIO()
    canvas.save(buf, "PNG", compress_level=PNG_COMPRESS)
    return buf.getvalue()

