"""Tia Health (app.tiahealth.com) helpers that drive the bot's own Brave.

Tia is an Angular app on Firebase auth. Typing an unknown deep link signs the session out,
so everything here navigates by clicking the app's own menus. Nothing in this module presses
Call, End, Sign or Send.
"""

import os
import re
import time

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

TIA_URL = "https://app.tiahealth.com"
DASHBOARD = f"{TIA_URL}/app/virtual/dashboard"


class TiaError(RuntimeError):
    pass


def _env(name: str) -> str:
    value = os.getenv(name, "")
    if not value:
        from dotenv import dotenv_values
        value = dotenv_values(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")).get(name) or ""
    return value


def tia_tab(d) -> str:
    """Switch to the Tia tab, opening one if there is none. Never touches other tabs' pages."""
    from emr.browser_home import _tabs
    for h, url in _tabs(d):
        if url.startswith(TIA_URL):
            d.switch_to.window(h)
            return h
    d.switch_to.new_window("tab")
    d.get(DASHBOARD)
    time.sleep(6)
    return d.current_window_handle


def set_timezone(d, tz_name: str):
    """Make this tab think it is in tz_name (Tia uses the browser's zone for schedules and bookings).
    Takes effect after the next page load."""
    d.execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": tz_name})


def browser_timezone(d) -> str:
    return d.execute_script("return Intl.DateTimeFormat().resolvedOptions().timeZone")


def ensure_logged_in(d):
    """Be on the Tia dashboard, signed in. Credentials come from .env and are never logged."""
    tia_tab(d)
    if "/app/" not in d.current_url or "/auth/" in d.current_url:
        d.get(DASHBOARD)
        time.sleep(6)
    if "/auth/" in d.current_url or d.find_elements(By.CSS_SELECTOR, "input[type=password]"):
        if not d.find_elements(By.CSS_SELECTOR, "input[type=password]"):
            d.get(f"{TIA_URL}/auth/login")
            WebDriverWait(d, 20).until(lambda x: x.find_elements(By.CSS_SELECTOR, "input[type=password]"))
        user, pw = _env("TIA_HEALTH_USERNAME"), _env("TIA_HEALTH_PASSWORD")
        if not user or not pw:
            raise TiaError("TIA_HEALTH_USERNAME / TIA_HEALTH_PASSWORD are not set in .env")
        email = d.find_element(By.CSS_SELECTOR, "input[type=email]")
        email.clear()
        email.send_keys(user)
        d.find_element(By.CSS_SELECTOR, "input[type=password]").send_keys(pw)
        buttons = [b for b in d.find_elements(By.CSS_SELECTOR, "button,input[type=submit]")
                   if re.search(r"log ?in|sign ?in|continue", (b.text or b.get_attribute("value") or ""), re.I)]
        if not buttons:
            raise TiaError("Tia login button not found")
        buttons[0].click()
        try:
            WebDriverWait(d, 30).until(lambda x: "/app/" in x.current_url)
        except Exception:
            raise TiaError("Tia did not sign in (check the credentials, or a verification step)")
        time.sleep(4)
    if "/app/virtual/dashboard" not in d.current_url:
        _click_text(d, r"(videocam\s*)?Virtual Care", exclude=r"Preview")
        time.sleep(5)


def _click_text(d, pattern: str, exclude: str | None = None, tags=("button", "a", "mat-list-item", "div")):
    rx = re.compile(rf"^\s*{pattern}\s*$", re.I)
    for tag in tags:
        for el in d.find_elements(By.TAG_NAME, tag):
            try:
                text = (el.text or "").strip()
                if el.is_displayed() and rx.match(text) and not (exclude and re.search(exclude, text)):
                    el.click()
                    return el
            except Exception:
                continue
    raise TiaError(f"Tia control not found: {pattern}")


def open_availability(d):
    """Dashboard → Settings → AVAILABILITY. Returns once the editor has loaded."""
    ensure_logged_in(d)
    _click_text(d, r"(settings\s*)?Settings", tags=("button", "a"))
    time.sleep(4)
    _click_text(d, r"(videocam\s*)?AVAILABILITY")
    WebDriverWait(d, 30).until(lambda x: x.find_elements(By.CSS_SELECTOR, "edit-availability"))
    WebDriverWait(d, 30).until(lambda x: "Loading" not in (x.find_element(By.CSS_SELECTOR, "edit-availability").text or ""))
    time.sleep(2)
