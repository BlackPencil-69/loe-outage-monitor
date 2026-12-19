"""Персональні нагадування перед вимкненням/увімкненням світла (/reminders).

ReminderWorker — окремий daemon-потік: кожні REMINDER_TICK_SECONDS звіряє kyiv_now() із
графіками зі state.json і шле користувачам, які підписались на свої черги, повідомлення
за N хвилин до початку відключення та до появи світла.

Логіка подій (`build_events`) — чиста функція без мережі: її легко перевірити окремо."""
from __future__ import annotations

import html
import math
from datetime import date, datetime, timedelta
from typing import NamedTuple

from .broadcaster import is_chat_gone
from .constants import REMINDER_TICK_SECONDS
from .intervals import fmt_minutes, merge_intervals, parse_hhmm
from .storage import AccessRegistry, StateStore
from .telegram_client import TelegramClient, TelegramError
from .utils import kyiv_now, log

DAY = 24 * 60
MAX_SEND_FAILS = 3        # скільки невдалих спроб підряд, перш ніж облишити нагадування


class Event(NamedTuple):
    kind: str        # "off" — світло зникає, "on" — з'являється
    at: int          # хвилина події відносно 00:00 «сьогодні» (може бути <0 або ≥1440)
    start: int       # початок усього неперервного відключення (абс. хв)
    end: int         # його кінець (абс. хв)


def _to_minute(value) -> int:
    """«08:30» (так parsed_groups лежить у state.json) або вже число хвилин → хвилини доби."""
    if isinstance(value, str):
        return parse_hhmm(value.strip())
    return int(value)


def _pairs(value) -> list:
    """parsed_groups[група] → [(початок, кінець), …] у хвилинах; усе некоректне ігнорується.
    Реальний формат — [["08:00", "12:00"], …]; числа хвилин теж приймаються."""
    out = []
    if not isinstance(value, (list, tuple)):
        return out
    for item in value:
        try:
            s, e = _to_minute(item[0]), _to_minute(item[1])
        except (TypeError, ValueError, IndexError, KeyError, AttributeError):
            continue
        s, e = max(0, s), min(DAY, e)
        if e > s:
            out.append((s, e))
    return out


def build_events(state: dict, group: str, today: date) -> list:
    """Події «світло зникло/з'явилось» для черги `group` на вчора–сьогодні–завтра.

    Інтервали трьох діб зшиваються в одну вісь часу, тож відключення 22:00–24:00 + 00:00–02:00
    наступної доби — одне відключення (22:00–02:00): ні «світло з'явиться о 00:00», ні
    «відключення о 00:00» не буде. Якщо графіка сусідньої доби немає (не опублікований),
    подію на межі доби пропускаємо — невідомо, що там далі."""
    known: set = set()
    absolute: list = []
    for offset in (-1, 0, 1):
        entry = state.get((today + timedelta(days=offset)).isoformat())
        groups = entry.get("parsed_groups") if isinstance(entry, dict) else None
        if not groups:                       # немає запису або це текстове оголошення без груп
            continue
        known.add(offset)
        absolute += [(s + offset * DAY, e + offset * DAY) for s, e in _pairs(groups.get(group))]

    events = []
    for s, e in merge_intervals(absolute):
        # «Вимкнення» на півночі достовірне, лише коли відома попередня доба (інакше світла
        # могло не бути й раніше); «увімкнення» — лише коли відома наступна доба.
        if not (s % DAY == 0 and (s // DAY - 1) not in known):
            events.append(Event("off", s, s, e))
        if not (e % DAY == 0 and (e // DAY) not in known):
            events.append(Event("on", e, s, e))
    return events


def in_quiet(prefs: dict, now: datetime) -> bool:
    """Чи діє зараз нічний режим користувача (інтервал може переходити через північ)."""
    if not prefs.get("quiet_enabled"):
        return False
    try:
        start, end = parse_hhmm(prefs["quiet_start"]), parse_hhmm(prefs["quiet_end"])
    except (KeyError, ValueError):
        return False
    cur = now.hour * 60 + now.minute
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def fmt_duration(minutes: int) -> str:
    h, m = divmod(max(0, int(minutes)), 60)
    if h and m:
        return f"{h} год {m} хв"
    return f"{h} год" if h else f"{m} хв"


def reminder_key(uid, ev_date: date, group: str, kind: str, target_min: int, lead: int) -> str:
    return f"{uid}:{ev_date.isoformat()}:{group}:{kind}:{target_min}:{lead}"


def build_text(ev: Event, group: str, remaining: int) -> str:
    g = html.escape(group)
    at = fmt_minutes(ev.at % DAY)
    if ev.kind == "off":
        return (f"⚡️ Через {remaining} хв (о {at}) планове відключення у групі {g} "
                f"(тривалістю {fmt_duration(ev.end - ev.start)}).")
    return f"💡 За графіком світло у групі {g} має з'явитися о {at} (через {remaining} хв)."


class ReminderWorker:
    def __init__(self, registry: AccessRegistry, state: StateStore, tg: TelegramClient,
                 stop_event, clock=kyiv_now, tick: int = REMINDER_TICK_SECONDS) -> None:
        self.registry, self.state, self.tg = registry, state, tg
        self.stop_event, self.clock, self.tick_seconds = stop_event, clock, tick
        self._fails: dict = {}                  # ключ нагадування → кількість невдалих відправок

    def run(self) -> None:
        log.info("Планувальник нагадувань запущено (крок %s с)", self.tick_seconds)
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("Помилка планувальника нагадувань")
            if self.stop_event.wait(self.tick_seconds):
                break
        log.info("Планувальник нагадувань зупинено")

    def tick(self, now: datetime | None = None) -> int:
        """Один прохід: повертає кількість надісланих нагадувань."""
        now = now or self.clock()
        today = now.date()
        subscribers = self.registry.reminder_subscribers()
        if not subscribers:
            return 0
        snapshot = self.state.snapshot()
        now_abs = now.hour * 60 + now.minute + now.second / 60
        sent_total, newly_sent = 0, {}
        cache: dict = {}                        # (черга) → події: однакові для всіх підписників

        for uid, prefs in subscribers:
            if in_quiet(prefs, now):
                continue                        # не позначаємо як надіслані: після нічного режиму
            for group in prefs["groups"]:       # ще актуальне нагадування (якщо подія попереду)
                events = cache.get(group)
                if events is None:
                    events = cache[group] = build_events(snapshot, group, today)
                for ev in events:
                    leads = prefs["before_off_min"] if ev.kind == "off" else prefs["before_on_min"]
                    sent_total += self._handle_event(uid, group, ev, leads, now_abs, today,
                                                     newly_sent)
        if newly_sent:
            self.state.mark_reminders_sent(newly_sent)
        return sent_total

    def _handle_event(self, uid: str, group: str, ev: Event, leads: list, now_abs: float,
                      today: date, newly_sent: dict) -> int:
        if not leads or now_abs >= ev.at:       # подія вже минула
            return 0
        ev_date = today + timedelta(days=ev.at // DAY)
        due = []                                # ключі «настала пора» й ще не надіслані
        for lead in sorted(leads):
            if now_abs >= ev.at - lead:
                key = reminder_key(uid, ev_date, group, ev.kind, ev.at % DAY, lead)
                if not self.state.reminder_sent(key) and key not in newly_sent:
                    due.append((lead, key))
        if not due:
            return 0
        # Кілька проміжків пропущено (ПК був вимкнений) — шлемо одне нагадування з реальним
        # залишком часу, а решту позначаємо надісланими, щоб не засипати повідомленнями.
        remaining = min(math.ceil(ev.at - now_abs), min(lead for lead, _ in due))
        marks = {key: ev_date.isoformat() for _, key in due}
        lead_key = due[0][1]
        try:
            self.tg.send_message(build_text(ev, group, max(1, remaining)), chat_id=uid)
        except TelegramError as exc:
            if is_chat_gone(exc):               # бот заблокований — більше не намагаємось
                self.registry.drop_recipient(uid)
                newly_sent.update(marks)
                log.warning("Нагадування: чат %s недоступний (%s)", uid, exc)
                return 0
            return self._on_send_failure(lead_key, marks, newly_sent, exc)
        except Exception as exc:                # мережа тощо
            return self._on_send_failure(lead_key, marks, newly_sent, exc)
        self._fails.pop(lead_key, None)
        newly_sent.update(marks)
        log.info("Нагадування надіслано: %s", lead_key)
        return 1

    def _on_send_failure(self, key: str, marks: dict, newly_sent: dict, exc: Exception) -> int:
        n = self._fails[key] = self._fails.get(key, 0) + 1
        if n >= MAX_SEND_FAILS:
            log.error("Нагадування %s: %d невдалих спроб — відмовляюсь: %s", key, n, exc)
            newly_sent.update(marks)
            self._fails.pop(key, None)
        else:
            log.warning("Нагадування %s не надіслано (спроба %d): %s", key, n, exc)
        return 0

