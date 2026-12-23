"""
emr/tia_availability.py
Keeps a rolling window of Tia self-booking availability, from tia_availability.toml.

Tia offers patients every slot from the weekly default schedule up to ~12 weeks ahead,
plus date-specific exceptions (its editor reaches ~1 month ahead). To let patients book
only the next N weeks, the weekly default is kept empty and each open date gets an
exception with the configured hours; every other date in the editable range is closed.

Writes go through Tia's own availability editor (clicks + its Save button), never through
hand-made requests. Booked appointments are separate records and are not touched.
"""

import re
import time as _time
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from emr.callback_schedule import WEEKDAYS, ConfigError, Window, _hhmm, _int, _zone

CONFIG_PATH = Path(__file__).resolve().parent.parent / "tia_availability.toml"
EDITABLE_DAYS = 30            # Tia's exception calendar stops at today + 1 month
INCREMENTS = (4, 5, 6, 7, 8, 9, 10, 15, 20, 30, 45, 60)
WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
SLOT_API = "https://services-prod.insighealth.com/v1/booking-availability/slot"
AVAILABILITY_LABEL = "Virtual Care"


@dataclass(frozen=True)
class PublicHours:
    timezone: ZoneInfo
    weeks_open: int
    increment_minutes: int
    clear_weekly_default: bool
    auto_daily: bool
    daily_at: time
    closed_dates: frozenset[date]
    windows: tuple[Window, ...]


def parse_public_hours(raw: dict) -> PublicHours:
    tz = _zone(raw, "timezone")
    weeks = _int(raw, "weeks_open", 1, 4)
    inc = raw.get("increment_minutes")
    if inc not in INCREMENTS:
        raise ConfigError(f"increment_minutes must be one of {', '.join(map(str, INCREMENTS))}, got {inc!r}")
    clear = raw.get("clear_weekly_default", True)
    if not isinstance(clear, bool):
        raise ConfigError("clear_weekly_default must be true or false")
    auto = raw.get("auto_daily", False)
    if not isinstance(auto, bool):
        raise ConfigError("auto_daily must be true or false")
    daily_at = _hhmm(raw.get("daily_at", "05:00"), "daily_at")
    closed = set()
    for d in raw.get("closed_dates", []) or []:
        try:
            closed.add(date.fromisoformat(str(d)))
        except ValueError:
            raise ConfigError(f'closed_dates entry {d!r} must be "YYYY-MM-DD"')
    windows = []
    for i, w in enumerate(raw.get("open", []) or [], 1):
        where = f"open block {i}"
        days = w.get("days") or []
        bad = [x for x in days if x not in WEEKDAYS]
        if not days or bad:
            raise ConfigError(f"{where}: days must be a list of {', '.join(WEEKDAYS)}" + (f" (not {bad})" if bad else ""))
        start, end = _hhmm(w.get("start"), f"{where} start"), _hhmm(w.get("end"), f"{where} end")
        if end <= start:
            raise ConfigError(f"{where}: end must be after start (no past-midnight hours)")
        if start.minute % 15 or end.minute % 15:
            raise ConfigError(f"{where}: Tia only offers start/end on the quarter hour (:00 :15 :30 :45)")
        windows.append(Window(frozenset(WEEKDAYS.index(x) for x in days), start, end))
    for wd in range(7):
        todays = sorted((w for w in windows if wd in w.days), key=lambda w: w.start)
        for a, b in zip(todays, todays[1:]):
            if b.start < a.end:
                raise ConfigError(f"open blocks overlap on {WEEKDAYS[wd]}")
    return PublicHours(tz, weeks, inc, clear, auto, daily_at, frozenset(closed), tuple(sorted(windows, key=lambda w: w.start)))


def load_public_hours(path: Path = CONFIG_PATH) -> PublicHours:
    try:
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"{path.name} not found next to main.py")
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path.name} has a formatting error: {exc}")
    return parse_public_hours(raw)


Segments = tuple[tuple[time, time], ...]


def plan(cfg: PublicHours, today: date) -> dict[date, Segments]:
    """Desired hours for every editable date: the open hours inside the rolling window, else closed."""
    horizon = today + timedelta(days=7 * cfg.weeks_open)
    out = {}
    for i in range(EDITABLE_DAYS):
        day = today + timedelta(days=i)
        segs: Segments = ()
        if day < horizon and day not in cfg.closed_dates:
            segs = tuple((w.start, w.end) for w in cfg.windows if day.weekday() in w.days)
        out[day] = segs
    return out


def tia_time(t: time) -> str:
    """Tia's option text, e.g. 7:00 PM."""
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def parse_tia_time(text: str) -> time:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*([AP]M)\s*", text or "")
    if not m:
        raise ValueError(f"not a Tia time: {text!r}")
    h = int(m.group(1)) % 12 + (12 if m.group(3) == "PM" else 0)
    return time(h, int(m.group(2)))


def describe_plan(p: dict[date, Segments]) -> list[str]:
    return [f"{d:%a %b %d}: " + ", ".join(f"{tia_time(a)}–{tia_time(b)}" for a, b in s) for d, s in p.items() if s]


def check_public_slots(cfg: PublicHours, today: date, slots: list[dict], booked_ok: bool = True) -> list[str]:
    """
    Compare Tia's public slot list with the plan. Returns problems (empty = as planned):
    a slot outside the planned hours, or any slot at all after the rolling window.
    Open dates with no slots are reported only when booked_ok is False (they may be fully booked).
    """
    p = plan(cfg, today)
    horizon = today + timedelta(days=7 * cfg.weeks_open)
    problems, seen = [], set()
    for s in slots:
        start = datetime.fromisoformat(s["startDateTime"]).replace(tzinfo=timezone.utc).astimezone(cfg.timezone)
        end = datetime.fromisoformat(s["endDateTime"]).replace(tzinfo=timezone.utc).astimezone(cfg.timezone)
        day = start.date()
        seen.add(day)
        if day >= horizon:
            problems.append(f"{day:%a %b %d} {start:%H:%M} is bookable but is past the {cfg.weeks_open}-week window")
            continue
        segs = p.get(day, ())
        if not any(a <= start.time() and end.time() <= b for a, b in segs):
            problems.append(f"{day:%a %b %d} {start:%H:%M} is bookable but outside your open hours")
    if not booked_ok:
        problems += [f"{d:%a %b %d} should be open but shows no slots" for d, s in p.items() if s and d not in seen and d < horizon]
    return problems


def fetch_public_slots(doctor_id: str, start: date, days: int, tz: ZoneInfo) -> list[dict]:
    """What patients see: Tia's public slot list (no login). Times come back in UTC."""
    import requests
    r = requests.get(SLOT_API, params={"startDate": (start - timedelta(days=1)).isoformat(),
                                       "endDate": (start + timedelta(days=days + 1)).isoformat(),
                                       "slotDuration": 15, "doctorId": doctor_id}, timeout=30)
    r.raise_for_status()
    out = []
    for s in r.json():
        local = datetime.fromisoformat(s["startDateTime"]).replace(tzinfo=timezone.utc).astimezone(tz).date()
        if start <= local < start + timedelta(days=days):
            out.append(s)
    return out


# ── Browser side ────────────────────────────────────────────────────────────

_STATE_JS = r"""
const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
const ea = document.querySelector('edit-availability');
if (!ea) return null;
const sw = [...ea.querySelectorAll('mat-slide-toggle button[role=switch]')].filter(vis)[0];
const sel = [...ea.querySelectorAll('mat-select')].filter(vis).map(s => (s.textContent || '').trim());
const heading = [...ea.querySelectorAll('h1,h2,h3,h4')].filter(vis).map(h => h.textContent.trim());
return {exception: sw ? sw.getAttribute('aria-checked') === 'true' : null, selects: sel, heading,
        text: ea.innerText};
"""


class AvailabilityEditor:
    """Drives Tia's Settings → AVAILABILITY editor in the bot's Brave (`d` is a Selenium driver)."""

    def __init__(self, d, cfg: PublicHours, log=print):
        self.d, self.cfg, self.log = d, cfg, log

    # small helpers
    def _ea(self):
        from selenium.webdriver.common.by import By
        return self.d.find_element(By.CSS_SELECTOR, "edit-availability")

    def _buttons(self, label_rx: str):
        from selenium.webdriver.common.by import By
        rx = re.compile(label_rx)
        return [b for b in self.d.find_elements(By.CSS_SELECTOR, "edit-availability button")
                if b.is_displayed() and rx.search((b.text or "").strip())]

    def _click(self, label_rx: str):
        btns = self._buttons(label_rx)
        if not btns:
            raise RuntimeError(f"Tia availability button not found: {label_rx}")
        self.d.execute_script("arguments[0].scrollIntoView({block:'center'}); arguments[0].click();", btns[0])
        _time.sleep(1.2)

    def state(self) -> dict:
        s = self.d.execute_script(_STATE_JS)
        if s is None:
            raise RuntimeError("Tia availability editor is not open")
        sel = s["selects"]
        if len(sel) < 2 or (len(sel) - 2) % 4:
            raise RuntimeError(f"unexpected availability editor layout ({len(sel)} drop-downs)")
        segs = []
        for i in range(2, len(sel), 4):
            segs.append((parse_tia_time(sel[i]), parse_tia_time(sel[i + 1]), sel[i + 2]))
        return {"exception": s["exception"], "increment": sel[0], "tz": sel[1], "segments": segs,
                "heading": s["heading"], "text": s["text"]}

    def _choose(self, index: int, option_text: str):
        """Pick option_text in the index-th visible drop-down of the editor."""
        from selenium.webdriver.common.by import By
        sels = [s for s in self.d.find_elements(By.CSS_SELECTOR, "edit-availability mat-select") if s.is_displayed()]
        if (sels[index].text or "").strip() == option_text:
            return
        # Scroll it clear of the toolbar/snackbar and open it from script: overlays can intercept real clicks.
        self.d.execute_script("arguments[0].scrollIntoView({block:'center'});"
                              "(arguments[0].querySelector('.mat-mdc-select-trigger') || arguments[0]).click();", sels[index])
        _time.sleep(0.8)
        opts = [o for o in self.d.find_elements(By.CSS_SELECTOR, "mat-option") if (o.text or o.get_attribute("textContent") or "").strip() == option_text]
        if not opts:
            self.d.find_element(By.TAG_NAME, "body").send_keys("\ue00c")
            raise RuntimeError(f"Tia has no option {option_text!r}")
        self.d.execute_script("arguments[0].scrollIntoView({block:'center'}); arguments[0].click();", opts[0])
        _time.sleep(0.8)
        self._confirm_dialog(option_text)
        sels = [s for s in self.d.find_elements(By.CSS_SELECTOR, "edit-availability mat-select") if s.is_displayed()]
        if (sels[index].text or "").strip() != option_text:
            raise RuntimeError(f"Tia did not take {option_text!r}")

    def _confirm_dialog(self, option_text: str):
        """Tia asks "Confirm Time Segment Change … Yes/No" after each time pick; nothing sticks until Yes."""
        from selenium.webdriver.common.by import By
        for _ in range(6):
            dlg = [g for g in self.d.find_elements(By.CSS_SELECTOR, "mat-dialog-container, .mat-mdc-dialog-container") if g.is_displayed()]
            if dlg:
                text = dlg[0].text or ""
                if "Confirm Time Segment Change" not in text or option_text not in text:
                    raise RuntimeError(f"unexpected Tia dialog: {text[:120]!r}")
                yes = [b for b in dlg[0].find_elements(By.CSS_SELECTOR, "button") if (b.text or "").strip() == "Yes"]
                if not yes:
                    raise RuntimeError("Tia's confirm dialog has no Yes button")
                self.d.execute_script("arguments[0].click();", yes[0])
                for _ in range(10):
                    _time.sleep(0.4)
                    if not [g for g in self.d.find_elements(By.CSS_SELECTOR, "mat-dialog-container, .mat-mdc-dialog-container") if g.is_displayed()]:
                        return
                raise RuntimeError("Tia's confirm dialog did not close")
            _time.sleep(0.3)
        # no dialog (e.g. increment, time zone, availability): fine

    def _set_switch(self, on: bool):
        from selenium.webdriver.common.by import By
        sw = [b for b in self.d.find_elements(By.CSS_SELECTOR, "edit-availability mat-slide-toggle button[role=switch]") if b.is_displayed()]
        if sw and (sw[0].get_attribute("aria-checked") == "true") != on:
            self.d.execute_script("arguments[0].click();", sw[0])
            _time.sleep(0.8)

    def _write_segments(self, segs: Segments):
        """Replace the open day's segments with segs, in cfg.timezone at cfg.increment_minutes."""
        while self._buttons(r"^clear$"):
            self.d.execute_script("arguments[0].click();", self._buttons(r"^clear$")[0])
            _time.sleep(0.6)
        for a, b in segs:
            self._click(r"Add Time Segment")
            n = len(self.state()["segments"])
            base = 2 + 4 * (n - 1)
            self._choose(base, tia_time(a))
            self._choose(base + 1, tia_time(b))
            self._choose(base + 2, AVAILABILITY_LABEL)
        if segs:
            self._choose(0, f"{self.cfg.increment_minutes} minutes" if self.cfg.increment_minutes < 60 else "1 hour")
            self._choose(1, self.cfg.timezone.key)
        got = [(a, b) for a, b, _ in self.state()["segments"]]
        if got != list(segs):
            raise RuntimeError(f"segments did not stick: wanted {segs}, editor shows {got}")

    def _save(self):
        from selenium.webdriver.common.by import By
        self._click(r"^Save Availability$")
        for _ in range(30):
            snack = " ".join(e.text for e in self.d.find_elements(By.CSS_SELECTOR, "simple-snack-bar, .mat-mdc-snack-bar-label, mat-snack-bar-container"))
            if "Availability Saved" in snack:
                _time.sleep(1)
                return
            if re.search(r"could not be saved|overlapping", snack + " " + (self.d.execute_script("return document.body.innerText") or ""), re.I):
                raise RuntimeError("Tia refused to save the availability: " + snack[:120])
            _time.sleep(0.5)
        raise RuntimeError("Tia did not confirm the save")

    def _back(self):
        self._click(r"Back")
        _time.sleep(1.5)

    # weekly default
    def read_weekly(self) -> dict[int, list]:
        out = {}
        for wd, name in enumerate(WEEKDAY_NAMES):
            self._click(rf"^{name}$")
            out[wd] = self.state()["segments"]
            self._back()
        return out

    def clear_weekly(self, apply: bool) -> list[str]:
        changes = []
        for wd, name in enumerate(WEEKDAY_NAMES):
            self._click(rf"^{name}$")
            segs = self.state()["segments"]
            if segs:
                changes.append(f"weekly {name}: remove " + ", ".join(f"{tia_time(a)}–{tia_time(b)}" for a, b, _ in segs))
                if apply:
                    self._write_segments(())
                    self._save()
            self._back()
        return changes

    # exceptions
    def _open_exceptions(self):
        if self._buttons(r"Make exceptions"):
            self._click(r"Make exceptions")
            _time.sleep(2)

    def _month(self) -> date:
        m = re.search(r"(January|February|March|April|May|June|July|August|September|October|November|December) (\d{4})",
                      self.d.execute_script("return document.querySelector('edit-availability').innerText") or "")
        if not m:
            raise RuntimeError("exception calendar month not found")
        return datetime.strptime(f"1 {m.group(1)} {m.group(2)}", "%d %B %Y").date()

    def _open_date(self, day: date):
        from selenium.webdriver.common.by import By
        self._open_exceptions()
        for _ in range(3):
            shown = self._month()
            target = day.replace(day=1)
            if shown == target:
                break
            icons = [b for b in self.d.find_elements(By.CSS_SELECTOR, "edit-availability button.mat-mdc-icon-button")
                     if b.is_displayed() and not (b.text or "").strip()]
            self.d.execute_script("arguments[0].click();", icons[-1] if target > shown else icons[0])
            _time.sleep(1.5)
        if self._month() != day.replace(day=1):
            raise RuntimeError(f"could not reach {day:%B %Y} in Tia's calendar")
        cells = [c for c in self.d.find_elements(By.CSS_SELECTOR, "edit-availability mwl-calendar-month-cell.cal-in-month")
                 if (c.text or "").strip().split()[:1] == [str(day.day)]]
        if len(cells) != 1:
            raise RuntimeError(f"{day} not found in Tia's calendar")
        self.d.execute_script("arguments[0].scrollIntoView({block:'center'}); arguments[0].click();", cells[0])
        _time.sleep(1.5)
        heading = " ".join(self.state()["heading"])
        if day.strftime("%b %d %Y").replace(" 0", " ") not in heading.replace(" 0", " "):
            raise RuntimeError(f"opened the wrong date ({heading!r} for {day})")

    def sync_dates(self, desired: dict[date, Segments], weekly: dict[int, list], apply: bool) -> list[str]:
        changes = []
        for day, segs in desired.items():
            self._open_date(day)
            st = self.state()
            if st["exception"]:
                current = tuple((a, b) for a, b, _ in st["segments"])
            else:
                current = tuple((a, b) for a, b, _ in weekly.get(day.weekday(), []))
            needs_settings = bool(segs) and (st["exception"] is False or
                                             st["tz"] != self.cfg.timezone.key or
                                             not st["increment"].startswith(f"{self.cfg.increment_minutes} "))
            if current != segs or needs_settings:
                want = ", ".join(f"{tia_time(a)}–{tia_time(b)}" for a, b in segs) or "closed"
                have = ", ".join(f"{tia_time(a)}–{tia_time(b)}" for a, b in current) or "closed"
                changes.append(f"{day:%a %b %d}: {have} → {want}")
                if apply:
                    if segs:
                        self._write_segments(segs)
                    else:
                        self._set_switch(True)
                        self._write_segments(())
                    self._save()
                    self._back()
                    # Re-open from Tia's saved data: the drop-downs can show a value Tia never stored.
                    self._open_date(day)
                    st = self.state()
                    stored = tuple((a, b) for a, b, _ in st["segments"]) if st["exception"] else ()
                    if stored != segs:
                        raise RuntimeError(f"{day}: Tia stored {stored or 'closed'} instead of {segs or 'closed'}")
            self._back()
        return changes


def doctor_id(d) -> str:
    """The signed-in Tia doctor's id, from the page's Firebase session (kept in memory, never logged)."""
    uid = d.execute_script(r"""
      for (const k of Object.keys(localStorage)) if (k.startsWith('firebase:authUser')) return JSON.parse(localStorage[k]).uid;
      return new Promise(r => { const q = indexedDB.open('firebaseLocalStorageDb');
        q.onsuccess = () => { const t = q.result.transaction('firebaseLocalStorage','readonly').objectStore('firebaseLocalStorage').getAll();
          t.onsuccess = () => { const v = (t.result||[]).find(x => x.fbase_key && x.fbase_key.startsWith('firebase:authUser')); r(v ? v.value.uid : null) } };
        q.onerror = () => r(null) })""")
    if not uid:
        raise RuntimeError("could not read the Tia session")
    return uid


def sync(apply: bool = False, cfg: PublicHours | None = None, log=print) -> dict:
    """
    Bring Tia's availability in line with tia_availability.toml.
    apply=False is a dry run: it reads Tia and reports what would change.
    """
    from emr.oscar import OscarEMR
    from emr.tia import DASHBOARD, ensure_logged_in, open_availability, set_timezone, tia_tab
    cfg = cfg or load_public_hours()
    today = datetime.now(cfg.timezone).date()
    desired = plan(cfg, today)
    o = OscarEMR()
    o._setup_driver(None)
    d = o._driver
    try:
        tia_tab(d)
        set_timezone(d, cfg.timezone.key)          # editor shows/edits in this zone
        d.get(DASHBOARD)
        _time.sleep(5)
        ensure_logged_in(d)
        uid = doctor_id(d)
        open_availability(d)
        ed = AvailabilityEditor(d, cfg, log)
        changes = []
        if cfg.clear_weekly_default:
            log("Checking Tia's weekly default…")
            changes += ed.clear_weekly(apply)
        # With the weekly default cleared (now, or on the real run) every date falls back to "closed".
        weekly = {i: [] for i in range(7)} if cfg.clear_weekly_default else ed.read_weekly()
        log(f"Checking the next {EDITABLE_DAYS} days…")
        changes += ed.sync_dates(desired, weekly, apply)
        result = {"success": True, "applied": apply, "changes": changes, "open": describe_plan(desired)}
        if apply:
            _time.sleep(3)
            slots = fetch_public_slots(uid, today, 120, cfg.timezone)
            result["problems"] = check_public_slots(cfg, today, slots)
            result["public_slots"] = len(slots)
            result["last_bookable"] = max((datetime.fromisoformat(s["startDateTime"]).replace(tzinfo=timezone.utc)
                                           .astimezone(cfg.timezone).date().isoformat() for s in slots), default=None)
        return result
    except Exception as exc:
        return {"success": False, "error": str(exc)[:300]}
    finally:
        try:
            d.get(DASHBOARD)                           # drop any unsaved edits
            d.execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": ""})
        except Exception:
            pass
        o._cleanup()


if __name__ == "__main__":
    import json
    import sys
    res = sync(apply="--apply" in sys.argv)
    print(json.dumps(res, indent=1))
