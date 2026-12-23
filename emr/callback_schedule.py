"""
emr/callback_schedule.py
Reads callback_booking.toml and proposes Tia phone-visit slots for results
callbacks: X days ahead, inside the configured weekly windows, in the
configured time zone, skipping busy times, skip dates and full days.
"""

import re
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CONFIG_PATH = Path(__file__).resolve().parent.parent / "callback_booking.toml"
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True)
class Window:
    days: frozenset[int]  # 0 = Monday
    start: time
    end: time


@dataclass(frozen=True)
class CallbackConfig:
    timezone: ZoneInfo          # the clinician's working-hours zone (windows are written in it)
    patient_timezone: ZoneInfo  # the zone Tia shows patients; bookings are typed in this zone
    days_ahead: int
    search_days: int
    slot_minutes: int
    max_per_day: int
    booking_mode: str
    appointment_text: str
    skip_dates: frozenset[date]
    windows: tuple[Window, ...]


class ConfigError(ValueError):
    """A problem in callback_booking.toml, worded for the person editing it."""


def _hhmm(value, where: str) -> time:
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,2}:\d{2}", value):
        raise ConfigError(f'{where} must be a 24-hour time like "13:30", got {value!r}')
    h, m = (int(x) for x in value.split(":"))
    if h > 23 or m > 59:
        raise ConfigError(f"{where} is not a valid time: {value!r}")
    return time(h, m)


def _int(raw: dict, key: str, low: int, high: int) -> int:
    value = raw.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ConfigError(f"{key} must be a whole number from {low} to {high}, got {value!r}")
    return value


def _zone(raw: dict, key: str, default: str | None = None) -> ZoneInfo:
    name = raw.get(key, default)
    try:
        return ZoneInfo(str(name or ""))
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f'{key} {name!r} is not recognised; use e.g. "America/Regina" or "America/Vancouver"')


def parse_config(raw: dict) -> CallbackConfig:
    tz = _zone(raw, "timezone")
    patient_tz = _zone(raw, "patient_timezone", raw.get("timezone"))
    mode = raw.get("booking_mode", "review")
    if mode not in ("review", "auto"):
        raise ConfigError('booking_mode must be "review" or "auto"')
    text = " ".join(str(raw.get("appointment_text", "")).split())
    if not 3 <= len(text) <= 200:
        raise ConfigError("appointment_text must be 3-200 characters")
    skip = set()
    for d in raw.get("skip_dates", []) or []:
        try:
            skip.add(date.fromisoformat(str(d)))
        except ValueError:
            raise ConfigError(f'skip_dates entry {d!r} must be "YYYY-MM-DD"')
    windows = []
    for i, w in enumerate(raw.get("windows", []) or [], 1):
        where = f"window {i}"
        days = w.get("days") or []
        bad = [x for x in days if x not in WEEKDAYS]
        if not days or bad:
            raise ConfigError(f"{where}: days must be a list of {', '.join(WEEKDAYS)}" + (f" (not {bad})" if bad else ""))
        start, end = _hhmm(w.get("start"), f"{where} start"), _hhmm(w.get("end"), f"{where} end")
        if end <= start:
            raise ConfigError(f"{where}: end must be after start")
        windows.append(Window(frozenset(WEEKDAYS.index(x) for x in days), start, end))
    if not windows:
        raise ConfigError("add at least one [[windows]] block")
    return CallbackConfig(
        timezone=tz,
        patient_timezone=patient_tz,
        days_ahead=_int(raw, "days_ahead", 0, 60),
        search_days=_int(raw, "search_days", 0, 90),
        slot_minutes=_int(raw, "slot_minutes", 5, 60),
        max_per_day=_int(raw, "max_per_day", 0, 100),
        booking_mode=mode,
        appointment_text=text,
        skip_dates=frozenset(skip),
        windows=tuple(sorted(windows, key=lambda w: w.start)),
    )


def load_config(path: Path = CONFIG_PATH) -> CallbackConfig:
    """Read and validate the file; raises ConfigError with an editable message."""
    try:
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"{path.name} not found next to main.py")
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path.name} has a formatting error: {exc}")
    return parse_config(raw)


def propose_slots(
    count: int,
    cfg: CallbackConfig,
    now: datetime,
    busy: list[tuple[datetime, datetime]] = (),
) -> list[datetime]:
    """
    Up to `count` free slot start times (timezone-aware, in cfg.timezone),
    earliest first. `now` and `busy` must be timezone-aware. A slot never
    starts in the past, never overlaps `busy`, and ends inside its window.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    tz, step = cfg.timezone, timedelta(minutes=cfg.slot_minutes)
    local_now = now.astimezone(tz)
    taken = [(a.astimezone(tz), b.astimezone(tz)) for a, b in busy]
    per_day: dict[date, int] = {}
    for a, _ in taken:
        per_day[a.date()] = per_day.get(a.date(), 0) + 1
    out: list[datetime] = []
    first = local_now.date() + timedelta(days=cfg.days_ahead)
    for offset in range(cfg.search_days + 1):
        day = first + timedelta(days=offset)
        if day in cfg.skip_dates:
            continue
        for w in cfg.windows:
            if day.weekday() not in w.days:
                continue
            slot = datetime.combine(day, w.start, tzinfo=tz)
            end = datetime.combine(day, w.end, tzinfo=tz)
            while slot + step <= end:
                if len(out) == count:
                    return out
                full = cfg.max_per_day and per_day.get(day, 0) >= cfg.max_per_day
                if full:
                    break
                clash = any(slot < b and a < slot + step for a, b in taken)
                if slot > local_now and not clash:
                    out.append(slot)
                    taken.append((slot, slot + step))
                    per_day[day] = per_day.get(day, 0) + 1
                slot += step
    return out


def describe(cfg: CallbackConfig) -> str:
    """One-line summary for the UI, e.g. 'Tue, Thu 12:00–13:00 (America/Vancouver), 2+ days ahead'."""
    parts = []
    for w in cfg.windows:
        days = ", ".join(WEEKDAYS[i] for i in sorted(w.days))
        parts.append(f"{days} {w.start:%H:%M}–{w.end:%H:%M}")
    shown = "" if cfg.patient_timezone.key == cfg.timezone.key else f"; patients see {cfg.patient_timezone.key}"
    return f"{'; '.join(parts)} ({cfg.timezone.key}{shown}), {cfg.days_ahead}+ days ahead, {cfg.slot_minutes}-min slots"


def patient_wall_clock(slot: datetime, cfg: CallbackConfig) -> datetime:
    """The same moment on the patient's clock: what gets typed into Tia while its tab runs in patient_timezone."""
    return slot.astimezone(cfg.patient_timezone)
