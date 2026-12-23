"""
emr/oscar.py
Automates OSCAR Pro via Brave browser + Selenium remote-debugging.
Architecture mirrors billing_bot.py — same Brave setup pattern.

Configure in .env:
    OSCAR_URL       = https://your-clinic.oscarpro.com/oscar/login.do
    OSCAR_USERNAME  = your_username
    OSCAR_PASSWORD  = your_password

OSCAR Pro selector notes
────────────────────────
OSCAR Pro's HTML changes between hosted versions.  The selectors below
work for typical OSCAR Pro cloud deployments.  If your clinic has a
customised theme, open DevTools on the patient search / encounter pages
and update the CSS_* constants at the top of this file.
"""

import os
import sys
import time
import socket
import shutil
import tempfile
import subprocess
import logging
import re
import shlex
import signal
import json
import urllib.request
from collections.abc import Callable
from urllib.parse import unquote_plus, urlencode, urlsplit, urlunsplit

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import Select, WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.common.exceptions import (
    NoSuchElementException, NoSuchWindowException, TimeoutException,
)
from webdriver_manager.chrome import ChromeDriverManager

from config import OSCAR_URL, OSCAR_USERNAME, OSCAR_PASSWORD
from emr.inbox import InboxMixin

log = logging.getLogger(__name__)

# ── Configurable selectors ────────────────────────────────────────────────────
# Update these if your OSCAR Pro version uses different IDs / names.

# Login page
CSS_LOGIN_USER  = "input[name='username'], input[id='username']"
CSS_LOGIN_PASS  = "input[name='password'], input[id='password']"
CSS_LOGIN_BTN   = "input[type='submit'], button[type='submit']"

CSS_KAI_SEARCH = "#kaiDemoSearch"
CSS_KAI_RESULTS = ".kaiTypeaheadRow"
CSS_ENCOUNTER_NOTE = "#caseNote_note0"
CSS_HISTORY_NOTE = "#noteEditTxt"
CSS_HISTORY_FORM = "#frmIssueNotes"

HISTORY_SECTIONS = (
    "social_history",
    "medical_history",
    "ongoing_concerns",
    "reminders",
)
_SECTION_HEADING_ALIASES = {
    "social_history": ("SHx", "Social History"),
    "medical_history": ("PMHx", "Medical History"),
    "ongoing_concerns": ("Ongoing Concerns", "Unresolved Issues"),
    "reminders": ("Reminders", "Follow-up", "Follow up", "Followup"),
}
_KNOWN_NOTE_HEADINGS = (
    "S", "O", "A", "P", "Subjective", "Objective", "Assessment", "Plan",
    "HPI", "PMHx", "FHx", "SHx", "ROS", "Allergies", "Medications",
    "Vitals", "Differential Diagnosis",
    "Ongoing Concerns", "Unresolved Issues", "Social History",
    "Medical History", "Reminders", "Follow-up", "Follow up", "Followup",
)

REMOTE_DEBUG_PORT = 9224   # separate port from billing bot (9222) and upload bot (9223)
BRAVE_VERSION = os.environ.get("BRAVE_VERSION", "").strip()
# Keep the logged-in OSCAR browser open between actions to avoid repeated logins.
KEEP_BROWSER = os.environ.get("OSCAR_KEEP_BROWSER", "1") != "0"


def rx_names_patient(rx_text: str, patient_name: str) -> bool:
    """Every surname token appears as a whole word in the prescription text ("Ng" must not match "Wong")."""
    name = (patient_name or "").strip()
    surname = name.split(",")[0] if "," in name else (name.split() or [""])[-1]
    tokens = re.findall(r"[a-z0-9]+", surname.casefold())
    text = (rx_text or "").casefold()
    return bool(tokens) and all(re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", text) for t in tokens)


def _fax_digits(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    return digits[-10:] if len(digits) >= 10 else digits


def _store_number(name: str) -> str:
    match = re.search(r"#\s*(\d+)", name or "")
    return match.group(1) if match else ""


def _pharmacy_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def parse_pharmacy(text: str) -> dict[str, str] | None:
    """Extract the pharmacy name and fax from pasted patient-submitted text."""
    match = re.search(
        r"\*{0,2}Pharmacy\*{0,2}\s*:\s*\*{0,2}\s*(?P<name>.+?)\s*\*{0,2}\s*"
        r"\bFAX\b\s*:?\s*\*{0,2}\s*(?P<fax>\+?[\d\-\(\)\s\.]{10,20})",
        text or "",
        re.I,
    )
    if not match or len(_fax_digits(match.group("fax"))) != 10:
        return None
    return {"name": match.group("name").strip(" *"), "fax": _fax_digits(match.group("fax"))}


class OscarEMR(InboxMixin):
    """Posts SOAP notes to OSCAR Pro using Brave browser automation."""

    def __init__(self):
        self._driver        = None
        self._brave_process = None
        self._reused_browser = False

    # ── Public ────────────────────────────────────────────────────────────────

    def post_note(
        self,
        patient_name: str,
        patient_dob: str,
        soap_note: str,
        longitudinal_sections: dict[str, str] | None = None,
        patient_health_card: str = "",
        progress_callback: Callable[[str], None] | None = None,
    ) -> dict:
        """
        Verify the patient, save the encounter note, then save selected history entries.

        Each saved history section is a separate OSCAR Sign & Save action. The
        caller must have reviewed and explicitly selected each section.
        """
        if not OSCAR_URL or not OSCAR_USERNAME:
            return {
                "success": False,
                "error": "OSCAR_URL / OSCAR_USERNAME not set in .env",
            }
        if not patient_name.strip() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", patient_dob):
            return {"success": False, "error": "Patient name and valid date of birth are required."}
        if not soap_note.strip():
            return {"success": False, "error": "Encounter note is empty."}
        sections = longitudinal_sections or {}
        invalid_sections = set(sections) - set(HISTORY_SECTIONS)
        if invalid_sections:
            return {"success": False, "error": "Unsupported OSCAR history section requested."}

        completed = []
        attempted_section = None
        stage = "starting OSCAR browser"
        try:
            self._notify(progress_callback, "Checking the OSCAR browser connection…")
            self._setup_driver(progress_callback)
            wait = WebDriverWait(self._driver, 20)

            stage = "logging in to OSCAR"
            self._notify(progress_callback, "Checking OSCAR login…")
            self._login(wait)
            stage = "searching for the patient"
            self._notify(progress_callback, "Searching OSCAR for the selected patient…")
            self._search_patient(
                wait,
                patient_name,
                patient_dob,
                patient_health_card,
                progress_callback,
            )
            stage = "opening the patient's encounter"
            self._notify(progress_callback, "Patient chart opened; locating E-Chart…")
            self._open_new_encounter(wait)
            stage = "locating the encounter note editor"
            self._notify(progress_callback, "Preparing the OSCAR encounter note…")
            self._enter_note(wait, soap_note)
            attempted_section = "encounter"
            stage = "saving the encounter note"
            self._notify(progress_callback, "Saving the encounter note in OSCAR…")
            self._save_encounter_note()
            completed.append("encounter")
            attempted_section = None

            for section in HISTORY_SECTIONS:
                content = sections.get(section, "").strip()
                if not content:
                    continue
                attempted_section = section
                stage = f"opening the {section.replace('_', ' ')} editor"
                self._notify(
                    progress_callback,
                    f"Preparing the OSCAR {section.replace('_', ' ')} entry…",
                )
                self._open_history_editor(wait, section)
                stage = f"locating the {section.replace('_', ' ')} note field"
                self._enter_history_note(wait, content)
                stage = f"saving the {section.replace('_', ' ')} entry"
                self._notify(
                    progress_callback,
                    f"Saving the OSCAR {section.replace('_', ' ')} entry…",
                )
                self._save_history_note(wait)
                completed.append(section)
                attempted_section = None

            return {
                "success": True,
                "message": "Selected note content saved to OSCAR Pro.",
                "completed_sections": completed,
            }

        except Exception as exc:
            log.exception("OSCAR posting failed")
            return {
                "success": False,
                "error": str(exc),
                "failed_at": stage,
                "completed_sections": completed,
                "attempted_section": attempted_section,
            }
        finally:
            self._cleanup()

    # ── Driver setup (mirrors billing_bot.py pattern) ─────────────────────────

    @staticmethod
    def _notify(callback: Callable[[str], None] | None, message: str):
        if callback is not None:
            callback(message)

    def _setup_driver(self, progress_callback: Callable[[str], None] | None = None):
        brave_path = self._find_brave()
        brave_dir  = os.path.join(tempfile.gettempdir(), "brave_oscar")

        self._reused_browser = self._is_debug_port_open()
        if self._reused_browser:
            if not self._debug_port_uses_profile(brave_dir):
                raise RuntimeError(
                    f"OSCAR browser debug port {REMOTE_DEBUG_PORT} belongs to another "
                    "browser profile. Close the other OSCAR automation using that port "
                    "or configure a different debug port; this app did not stop it."
                )
            if not self._debug_browser_has_pages():
                self._notify(
                    progress_callback,
                    "Recovering the idle Physician Assistant Bot OSCAR browser…",
                )
                self._stop_idle_owned_browser(brave_dir)
                self._reused_browser = False

        if not self._reused_browser and os.path.exists(brave_dir):
            try:
                shutil.rmtree(brave_dir)
            except OSError as exc:
                raise RuntimeError(
                    "Could not reset the Physician Assistant Bot OSCAR browser profile. "
                    "Close any browser using its brave_oscar profile and retry."
                ) from exc

        if not self._reused_browser:
            self._notify(progress_callback, "Starting the OSCAR browser…")
            args = [
                brave_path,
                f"--remote-debugging-port={REMOTE_DEBUG_PORT}",
                f"--user-data-dir={brave_dir}",
                "--window-size=1280,900",
                OSCAR_URL or "about:blank",
            ]
            self._brave_process = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=KEEP_BROWSER,
            )

            # Wait for the bot-owned Brave instance to expose its debugging endpoint.
            for _ in range(15):
                if self._brave_process.poll() is not None:
                    raise RuntimeError(
                        "Brave exited while starting the OSCAR browser. "
                        "Check that Brave is installed and can launch on this Mac."
                    )
                try:
                    if self._is_debug_port_open() and self._debug_browser_has_pages():
                        break
                except OSError:
                    pass
                time.sleep(1)
            else:
                raise RuntimeError(
                    f"Brave did not open a usable browser tab on debug port "
                    f"{REMOTE_DEBUG_PORT}. Check for a stuck Brave process or "
                    "macOS security prompt."
                )

        opts = webdriver.ChromeOptions()
        opts.add_experimental_option("debuggerAddress", f"127.0.0.1:{REMOTE_DEBUG_PORT}")
        opts.add_argument("--disable-blink-features=AutomationControlled")

        brave_version = BRAVE_VERSION or self._debug_port_chromium_version() or self._detect_brave_version(brave_path)
        manager_options = {"driver_version": brave_version} if brave_version else {}
        try:
            self._notify(
                progress_callback,
                "Preparing a ChromeDriver compatible with Brave…",
            )
            driver_path = ChromeDriverManager(**manager_options).install()
        except Exception as exc:
            version_message = (
                f"Brave version {brave_version}"
                if brave_version
                else "the installed Brave version"
            )
            raise RuntimeError(
                f"Could not download a compatible ChromeDriver for {version_message}. "
                "Check the internet connection or set BRAVE_VERSION in the environment."
            ) from exc

        if "THIRD_PARTY_NOTICES" in driver_path:
            d = os.path.dirname(driver_path)
            exe = "chromedriver.exe" if sys.platform == "win32" else "chromedriver"
            driver_path = os.path.join(d, exe)

        if not os.path.isfile(driver_path):
            raise RuntimeError(
                f"ChromeDriver was not found at the expected path: {driver_path}"
            )
        if sys.platform != "win32" and not os.access(driver_path, os.X_OK):
            try:
                os.chmod(driver_path, 0o755)
            except OSError as exc:
                raise RuntimeError(
                    "ChromeDriver is not executable. macOS may have blocked it; "
                    "allow the downloaded driver in Privacy & Security, then retry."
                ) from exc

        try:
            self._notify(progress_callback, "Connecting to the OSCAR browser…")
            service = ChromeService(driver_path)
            self._driver = webdriver.Chrome(service=service, options=opts)
        except Exception as exc:
            raise RuntimeError(
                "Could not connect Selenium to Brave. The most common cause is a "
                "ChromeDriver/Brave version or CPU-architecture mismatch. Update "
                "Brave and retry; if needed set BRAVE_VERSION to Brave's full version "
                f"(shown by Brave > About Brave). Driver detail: "
                f"{type(exc).__name__}: {str(exc)[:400]}"
            ) from exc
        self._driver.set_page_load_timeout(30)
        self._driver.implicitly_wait(2)

    @staticmethod
    def _is_debug_port_open() -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            return sock.connect_ex(("127.0.0.1", REMOTE_DEBUG_PORT)) == 0

    @staticmethod
    def _debug_port_uses_profile(profile_path: str) -> bool:
        return bool(OscarEMR._debug_port_pids_for_profile(profile_path))

    @staticmethod
    def _debug_port_pids_for_profile(profile_path: str) -> list[int]:
        if sys.platform == "win32":
            return []
        try:
            output = subprocess.check_output(
                ["lsof", f"-tiTCP:{REMOTE_DEBUG_PORT}", "-sTCP:LISTEN"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return []

        expected_profile = os.path.realpath(profile_path)
        matching_pids = []
        for pid in output.split():
            try:
                command = subprocess.check_output(
                    ["ps", "-p", pid, "-o", "args="],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=5,
                ).strip()
            except (OSError, subprocess.SubprocessError):
                continue
            try:
                arguments = shlex.split(command)
            except ValueError:
                continue
            debug_port = next(
                (
                    arg.split("=", 1)[1]
                    for arg in arguments
                    if arg.startswith("--remote-debugging-port=")
                ),
                "",
            )
            browser_profile = next(
                (
                    arg.split("=", 1)[1]
                    for arg in arguments
                    if arg.startswith("--user-data-dir=")
                ),
                "",
            )
            if (
                debug_port == str(REMOTE_DEBUG_PORT)
                and browser_profile
                and os.path.realpath(browser_profile) == expected_profile
            ):
                matching_pids.append(int(pid))
        return matching_pids

    @staticmethod
    def _debug_browser_has_pages() -> bool:
        url = f"http://127.0.0.1:{REMOTE_DEBUG_PORT}/json/list"
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                targets = json.load(response)
        except (OSError, ValueError) as exc:
            raise RuntimeError(
                "The existing OSCAR browser answered on its debug port but did not "
                "provide a valid tab list. Close that browser and retry."
            ) from exc
        return any(target.get("type") == "page" for target in targets)

    def _stop_idle_owned_browser(self, profile_path: str):
        pids = self._debug_port_pids_for_profile(profile_path)
        if not pids:
            raise RuntimeError(
                "The OSCAR browser has no open tabs, but its owner could not be "
                "verified. Close it manually and retry."
            )

        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
            except OSError as exc:
                raise RuntimeError(
                    "Could not close the verified idle OSCAR browser process. "
                    "Close that browser window manually and retry."
                ) from exc

        deadline = time.monotonic() + 5
        while self._is_debug_port_open() and time.monotonic() < deadline:
            time.sleep(0.1)
        if self._is_debug_port_open():
            raise RuntimeError(
                "The idle OSCAR browser did not close cleanly. Close the "
                "Physician Assistant Bot OSCAR browser manually and retry."
            )

    @staticmethod
    def _debug_port_chromium_version() -> str | None:
        """The running browser reports its real Chromium version, which is what ChromeDriver must match."""
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{REMOTE_DEBUG_PORT}/json/version", timeout=3) as r:
                browser = json.load(r).get("Browser", "")
        except Exception:
            return None
        match = re.search(r"/(\d+(?:\.\d+){3})", browser)
        return match.group(1) if match else None

    @staticmethod
    def _detect_brave_version(brave_path: str) -> str | None:
        try:
            output = subprocess.check_output(
                [brave_path, "--version"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        match = re.search(r"\b(\d+(?:\.\d+){1,3})\b", output)
        return match.group(1).split(".")[0] if match else None

    @staticmethod
    def _find_brave() -> str:
        if sys.platform == "win32":
            candidates = [
                os.path.join(
                    os.environ.get("LOCALAPPDATA", ""),
                    "BraveSoftware", "Brave-Browser", "Application", "brave.exe",
                ),
                r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
                r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
            ]
        elif sys.platform == "darwin":
            candidates = [
                "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
                os.path.expanduser(
                    "~/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"
                ),
            ]
        else:
            candidates = [
                "/usr/bin/brave-browser",
                "/usr/bin/brave",
                "/snap/bin/brave",
            ]

        path = next((p for p in candidates if os.path.exists(p)), None)
        if not path:
            raise RuntimeError(
                "Brave Browser not found.  Install from https://brave.com"
            )
        return path

    # ── OSCAR workflow steps ──────────────────────────────────────────────────

    def _login(self, wait: WebDriverWait):
        # Always work from the day sheet tab: never navigate whatever tab happens to be in front
        # (that used to turn the Tia tab, or a result you were reading, into an OSCAR page).
        try:
            from emr.browser_home import switch_home
            if not switch_home(self._driver):
                self._driver.switch_to.new_window("tab")
        except Exception:
            log.debug("could not switch to the day sheet tab", exc_info=True)
        self._driver.get(OSCAR_URL)
        login_state = wait.until(
            lambda driver: (
                "authenticated"
                if driver.find_elements(By.CSS_SELECTOR, CSS_KAI_SEARCH)
                else "login"
                if driver.find_elements(By.CSS_SELECTOR, CSS_LOGIN_USER)
                and driver.find_elements(By.CSS_SELECTOR, CSS_LOGIN_PASS)
                else False
            )
        )
        if login_state == "authenticated":
            return

        user_el = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, CSS_LOGIN_USER)))
        user_el.clear()
        user_el.send_keys(OSCAR_USERNAME)

        pass_el = self._driver.find_element(By.CSS_SELECTOR, CSS_LOGIN_PASS)
        pass_el.clear()
        pass_el.send_keys(OSCAR_PASSWORD)

        self._driver.find_element(By.CSS_SELECTOR, CSS_LOGIN_BTN).click()
        try:
            wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, CSS_KAI_SEARCH))
            )
        except TimeoutException as exc:
            raise RuntimeError(
                "OSCAR login did not reach the provider day sheet; check the OSCAR credentials and account access."
            ) from exc

    def _search_patient(
        self,
        wait: WebDriverWait,
        patient_name: str,
        patient_dob: str,
        patient_health_card: str = "",
        progress_callback: Callable[[str], None] | None = None,
    ):
        if patient_health_card.strip():
            self._search_patient_by_health_card(
                wait,
                patient_name,
                patient_dob,
                patient_health_card,
                progress_callback,
            )
            return

        search = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, CSS_KAI_SEARCH)))
        search.clear()
        search.send_keys(patient_name)

        match_diagnostics = {
            "rows_seen": 0,
            "name_matched": False,
            "dob_matched": False,
            "health_card_matched": not patient_health_card,
        }

        def matching_result(driver):
            rows = driver.find_elements(By.CSS_SELECTOR, CSS_KAI_RESULTS)
            match_diagnostics["rows_seen"] = len(rows)
            for row in rows:
                try:
                    displayed_name = row.find_element(By.CSS_SELECTOR, ".kaiTypeaheadName").text
                    metadata = row.find_element(By.CSS_SELECTOR, ".kaiTypeaheadMeta").text
                except NoSuchElementException:
                    continue
                dob_match = re.search(r"\bDOB\s*:\s*(\d{4}-\d{2}-\d{2})\b", metadata, re.I)
                hin_match = re.search(r"\bHIN\s*:\s*([\d-]+)", metadata, re.I)
                name_matches = (
                    self._normalize_patient_name(displayed_name)
                    == self._normalize_patient_name(patient_name)
                )
                dob_matches = bool(dob_match and dob_match.group(1) == patient_dob)
                health_card_matches = (
                    not patient_health_card
                    or bool(
                        hin_match
                        and re.sub(r"\D", "", hin_match.group(1))
                        == re.sub(r"\D", "", patient_health_card)
                    )
                )
                match_diagnostics["name_matched"] |= name_matches
                match_diagnostics["dob_matched"] |= dob_matches
                match_diagnostics["health_card_matched"] |= health_card_matches
                if (
                    name_matches
                    and dob_matches
                    and health_card_matches
                ):
                    return row
            return False

        try:
            row = wait.until(matching_result)
        except TimeoutException as exc:
            if not match_diagnostics["rows_seen"]:
                detail = "OSCAR did not show a patient suggestion."
            else:
                failed_checks = [
                    label
                    for key, label in (
                        ("name_matched", "name"),
                        ("dob_matched", "date of birth"),
                        ("health_card_matched", "health card"),
                    )
                    if not match_diagnostics[key]
                ]
                detail = (
                    "OSCAR showed patient suggestion(s), but none matched the "
                    + (", ".join(failed_checks) or "required patient identity")
                    + "."
                )
            raise RuntimeError(
                f"{detail} Check the patient name, date of birth, and optional "
                "health card number in the patient bar. No chart was opened."
            ) from exc

        demographic_no = self._demographic_no_from_element(row)
        original_handle = self._driver.current_window_handle
        old_handles = set(self._driver.window_handles)
        old_urls = self._window_urls(old_handles)
        self._notify(
            progress_callback,
            "Patient match verified; opening the OSCAR Master Record…",
        )
        row.click()
        try:
            self._wait_for_window(
                WebDriverWait(self._driver, 6),
                old_handles,
                old_urls,
                lambda url: (
                    "demographiccontrol.jsp" in url.lower()
                    and re.search(r"[?&]demographic_no=\d+", url, re.I) is not None
                ),
                "patient Master Record",
            )
        except RuntimeError:
            if not demographic_no:
                raise RuntimeError(
                    "The patient matched, but OSCAR did not expose the Master Record "
                    "window or its demographic number. No chart was changed."
                )

            self._notify(
                progress_callback,
                "OSCAR opened the chart outside Selenium; opening the verified "
                "Master Record directly…",
            )
            master_url = self._master_record_url(demographic_no)
            if original_handle not in self._driver.window_handles:
                raise RuntimeError(
                    "The OSCAR search window closed before the Master Record "
                    "could be opened. No chart was changed."
                )
            self._driver.switch_to.window(original_handle)
            self._driver.get(master_url)
            try:
                wait.until(
                    lambda driver: (
                        "demographiccontrol.jsp" in driver.current_url.lower()
                        and (opened_id := re.search(
                            r"[?&]demographic_no=(\d+)", driver.current_url, re.I
                        )) is not None
                        and opened_id.group(1) == demographic_no
                    )
                )
            except TimeoutException as exc:
                raise RuntimeError(
                    "OSCAR did not load the verified Master Record route after "
                    "the selected patient matched. Confirm the OSCAR session is "
                    "still active; no chart was changed."
                ) from exc

    def _search_patient_by_health_card(
        self,
        wait: WebDriverWait,
        patient_name: str,
        patient_dob: str,
        patient_health_card: str,
        progress_callback: Callable[[str], None] | None = None,
    ):
        health_card = re.sub(r"\D", "", patient_health_card)
        if not health_card:
            raise RuntimeError("Enter a valid health card number to search OSCAR.")

        self._notify(
            progress_callback,
            "Searching OSCAR by health card number…",
        )
        self._driver.get(self._health_card_search_url(health_card))
        wait.until(lambda driver: driver.execute_script("return document.readyState") == "complete")

        expected_name = set(self._normalize_patient_name(patient_name))
        diagnostics = {"candidates_seen": 0, "name_matched": False, "dob_matched": False}

        def matching_result(driver):
            candidates = driver.find_elements(
                By.CSS_SELECTOR,
                "a[href], [onclick], [data-demographic-no]",
            )
            matched = []
            seen_ids = set()
            diagnostics["candidates_seen"] = 0
            diagnostics["name_matched"] = False
            diagnostics["dob_matched"] = False
            diagnostics["ambiguous"] = False
            for candidate in candidates:
                demographic_no = self._demographic_no_from_element(candidate)
                if not demographic_no or demographic_no in seen_ids:
                    continue
                seen_ids.add(demographic_no)
                diagnostics["candidates_seen"] += 1
                contexts = self._search_result_context(candidate)
                name_matches = any(
                    bool(expected_name)
                    and expected_name.issubset(set(self._normalize_patient_name(text)))
                    for text in contexts
                )
                dob_matches = any(
                    self._dob_matches_text(patient_dob, text) for text in contexts
                )
                diagnostics["name_matched"] |= name_matches
                diagnostics["dob_matched"] |= dob_matches
                if any(
                    bool(expected_name)
                    and expected_name.issubset(set(self._normalize_patient_name(text)))
                    and self._dob_matches_text(patient_dob, text)
                    for text in contexts
                ):
                    matched.append(demographic_no)
            if len(matched) == 1:
                return matched[0]
            if len(matched) > 1:
                diagnostics["ambiguous"] = True
            return False

        try:
            demographic_no = wait.until(matching_result)
        except TimeoutException as exc:
            if diagnostics.get("ambiguous"):
                detail = (
                    "More than one OSCAR result matched the entered name and date of birth."
                )
            elif not diagnostics["candidates_seen"]:
                detail = "The OSCAR PHN search page did not show a patient result."
            else:
                failed_checks = [
                    label
                    for key, label in (
                        ("name_matched", "name"),
                        ("dob_matched", "date of birth"),
                    )
                    if not diagnostics[key]
                ]
                detail = (
                    "The OSCAR PHN search result did not match the entered "
                    + (" and ".join(failed_checks) or "patient identity")
                    + "."
                )
            raise RuntimeError(
                f"{detail} Verify the patient name and date of birth. No chart was opened."
            ) from exc

        self._notify(
            progress_callback,
            "PHN search result verified; opening the OSCAR Master Record…",
        )
        self._driver.get(self._master_record_url(demographic_no))
        try:
            wait.until(
                lambda driver: (
                    "demographiccontrol.jsp" in driver.current_url.lower()
                    and (opened_id := re.search(
                        r"[?&]demographic_no=(\d+)", driver.current_url, re.I
                    )) is not None
                    and opened_id.group(1) == demographic_no
                )
            )
        except TimeoutException as exc:
            raise RuntimeError(
                "OSCAR did not load the verified Master Record from the PHN search result. "
                "Confirm the OSCAR session is still active; no chart was changed."
            ) from exc

    def _search_result_context(self, element) -> list[str]:
        return self._driver.execute_script(
            """
            const contexts = [];
            let node = arguments[0];
            for (let depth = 0; node && depth < 6; depth++, node = node.parentElement) {
                const text = node.innerText || node.textContent || "";
                if (text.trim()) contexts.push(text);
                if (node.tagName === "TR") break;
            }
            return contexts;
            """,
            element,
        )

    def _health_card_search_url(self, health_card: str) -> str:
        parsed = urlsplit(OSCAR_URL)
        base_path = parsed.path.rstrip("/")
        if base_path.lower().endswith((".do", ".jsp")):
            base_path = base_path.rsplit("/", 1)[0]
        return urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                f"{base_path}/demographic/demographiccontrol.jsp",
                urlencode({"search_mode": "search_hin", "keyword": health_card}),
                "",
            )
        )

    @staticmethod
    def _dob_matches_text(patient_dob: str, text: str) -> bool:
        try:
            year, month, day = (int(part) for part in patient_dob.split("-"))
        except (TypeError, ValueError):
            return False
        return any(
            re.search(pattern, text, re.I)
            for pattern in (
                rf"(?<!\d){year}[-/]0?{month}[-/]0?{day}(?!\d)",
                rf"(?<!\d)0?{month}[-/]0?{day}[-/]{year}(?!\d)",
                rf"(?<!\d)0?{day}[-/]0?{month}[-/]{year}(?!\d)",
                rf"(?<!\d){year}{month:02d}{day:02d}(?!\d)",
            )
        )

    @staticmethod
    def _demographic_no_from_element(element) -> str | None:
        candidates = [element]
        candidates.extend(element.find_elements(By.CSS_SELECTOR, "[href], [onclick], [data-demographic-no]"))
        for candidate in candidates:
            values = [
                candidate.get_attribute("href") or "",
                candidate.get_attribute("onclick") or "",
                candidate.get_attribute("data-demographic-no") or "",
            ]
            for value in values:
                match = re.search(r"(?:demographic_no|demographicNo)\s*[=:'\"]+\s*(\d+)", value, re.I)
                if match:
                    return match.group(1)
        return None

    @staticmethod
    def _master_record_url(demographic_no: str) -> str:
        parsed = urlsplit(OSCAR_URL)
        base_path = parsed.path.rstrip("/")
        if base_path.lower().endswith((".do", ".jsp")):
            base_path = base_path.rsplit("/", 1)[0]
        return urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                f"{base_path}/demographic/demographiccontrol.jsp",
                f"demographic_no={demographic_no}&displaymode=edit&dboperation=search_detail",
                "",
            )
        )

    def _open_new_encounter(self, wait: WebDriverWait):
        master_url = self._driver.current_url
        master_id = re.search(r"[?&]demographic_no=(\d+)", master_url, re.I)
        if not master_id:
            raise RuntimeError("Could not verify the selected OSCAR demographic record.")

        links = self._driver.find_elements(
            By.XPATH,
            "//a["
            "contains(translate(@href,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'incomingencounter.do') "
            "or contains(translate(@onclick,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'incomingencounter.do') "
            "or contains(translate(normalize-space(string(.)),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'e-chart') "
            "or contains(translate(@title,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'e-chart')"
            "]",
        )
        links = [link for link in links if link.is_displayed() and link.is_enabled()]
        if len(links) != 1:
            raise RuntimeError("Could not uniquely identify the patient's E-Chart link.")

        old_handles = set(self._driver.window_handles)
        old_urls = self._window_urls(old_handles)
        links[0].click()
        self._wait_for_window(
            wait,
            old_handles,
            old_urls,
            lambda url: (
                ("incomingencounter.do" in url.lower() or "casemanagemententry.do" in url.lower())
                and re.search(r"[?&]demographicNo=\d+", url, re.I) is not None
            ),
            "patient encounter",
        )
        encounter_id = re.search(r"[?&]demographicNo=(\d+)", self._driver.current_url, re.I)
        if not encounter_id or encounter_id.group(1) != master_id.group(1):
            raise RuntimeError("The opened encounter does not match the verified patient record.")

    def _window_urls(self, handles: set[str]) -> dict[str, str]:
        current = self._driver.current_window_handle
        urls = {}
        for handle in handles:
            try:
                self._driver.switch_to.window(handle)
                urls[handle] = self._driver.current_url
            except NoSuchWindowException:
                continue
        if current in self._driver.window_handles:
            self._driver.switch_to.window(current)
        return urls

    def _wait_for_window(
        self,
        wait: WebDriverWait,
        old_handles: set[str],
        old_urls: dict[str, str],
        url_matches,
        description: str,
    ):
        original = self._driver.current_window_handle

        def find_matching_window(driver):
            for handle in driver.window_handles:
                try:
                    driver.switch_to.window(handle)
                    url = driver.current_url
                except NoSuchWindowException:
                    continue
                if (
                    url_matches(url)
                    and (handle not in old_handles or old_urls.get(handle) != url)
                ):
                    return handle
            if original in driver.window_handles:
                driver.switch_to.window(original)
            return False

        try:
            handle = wait.until(find_matching_window)
        except TimeoutException as exc:
            raise RuntimeError(
                f"OSCAR did not open the expected {description} window."
            ) from exc
        self._driver.switch_to.window(handle)

    def _enter_note(self, wait: WebDriverWait, note_text: str):
        area = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, CSS_ENCOUNTER_NOTE)))
        self._set_textarea_value(area, note_text)

    def _save_encounter_note(self):
        area = self._driver.find_element(By.CSS_SELECTOR, CSS_ENCOUNTER_NOTE)
        form = area.find_element(By.XPATH, "ancestor::form[1]")
        self._require_case_management_form(form, {"casemanagemententry.do", "casemanagementview.do"})
        self._submit_form_button(
            form, {"save", "save note", "sign & save", "sign and save"}
        )

    def _open_history_editor(self, wait: WebDriverWait, section: str):
        title = {
            "social_history": "Social History",
            "medical_history": "Medical History",
            "ongoing_concerns": "Ongoing Concerns",
            "reminders": "Reminders",
        }[section]
        xpath = f"//*[normalize-space(text())={self._xpath_literal(title)}]"
        headings = wait.until(
            lambda driver: [
                element for element in driver.find_elements(By.XPATH, xpath)
                if element.is_displayed()
            ]
        )
        actions = []
        for heading in headings:
            action = self._find_section_add_control(heading)
            if action is not None and all(action.id != prior.id for prior in actions):
                actions.append(action)
        if len(actions) != 1:
            raise RuntimeError(f"Could not locate the Add control for {title}.")
        actions[0].click()
        wait.until(EC.visibility_of_element_located((By.CSS_SELECTOR, CSS_HISTORY_FORM)))

    def _find_section_add_control(self, heading):
        parent = heading
        for _ in range(7):
            try:
                parent = parent.find_element(By.XPATH, "..")
            except NoSuchElementException:
                return None
            controls = parent.find_elements(
                By.CSS_SELECTOR, "[onclick*='showEditLink'], a[title*='Add'], button[title*='Add']"
            )
            controls = [el for el in controls if el.is_displayed() and el.is_enabled()]
            if len(controls) == 1:
                return controls[0]
        return None

    def _enter_history_note(self, wait: WebDriverWait, note_text: str):
        area = wait.until(EC.visibility_of_element_located((By.CSS_SELECTOR, CSS_HISTORY_NOTE)))
        self._set_textarea_value(area, note_text)

    def _save_history_note(self, wait: WebDriverWait):
        form = wait.until(EC.visibility_of_element_located((By.CSS_SELECTOR, CSS_HISTORY_FORM)))
        self._require_case_management_form(form, {"casemanagemententry.do"})
        self._submit_form_button(form, {"sign & save", "sign and save"})
        wait.until(
            lambda driver: (
                not driver.find_elements(By.CSS_SELECTOR, CSS_HISTORY_FORM)
                or not driver.find_element(By.CSS_SELECTOR, CSS_HISTORY_FORM).is_displayed()
            )
        )

    def _require_case_management_form(self, form, allowed_actions: set[str]):
        action = (form.get_attribute("action") or self._driver.current_url).lower()
        if not any(allowed_action in action for allowed_action in allowed_actions):
            raise RuntimeError("The OSCAR form action did not match the expected case-management workflow.")

    def _submit_form_button(self, form, allowed_labels: set[str]):
        candidates = []
        for button in form.find_elements(
            By.CSS_SELECTOR,
            "button, input[type='submit'], input[type='button'], a",
        ):
            label = (button.text or button.get_attribute("value") or "").strip().lower()
            if label in allowed_labels and button.is_displayed() and button.is_enabled():
                candidates.append(button)
        if len(candidates) != 1:
            raise RuntimeError("Could not uniquely identify the OSCAR save control for this editor.")
        candidates[0].click()

    def _set_textarea_value(self, area, text: str):
        self._driver.execute_script(
            """
            const el = arguments[0], value = arguments[1];
            el.value = value;
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            """,
            area,
            text,
        )

    @staticmethod
    def _normalize_patient_name(name: str) -> tuple[str, ...]:
        return tuple(sorted(re.findall(r"[a-z0-9]+", name.casefold())))

    @staticmethod
    def _xpath_literal(value: str) -> str:
        if "'" not in value:
            return f"'{value}'"
        if '"' not in value:
            return f'"{value}"'
        return "concat(" + ", \"'\", ".join(f"'{part}'" for part in value.split("'")) + ")"

    # ── Formatting ────────────────────────────────────────────────────────────

    @staticmethod
    def _format_note(soap_note) -> str:
        """Convert the structured SOAP dict to plain text for the OSCAR note field."""
        if isinstance(soap_note, str):
            return soap_note

        if not isinstance(soap_note, dict):
            return str(soap_note)

        reviewed_text = soap_note.get("full_text")
        if isinstance(reviewed_text, str) and reviewed_text.strip():
            return reviewed_text.strip()

        parts = []
        mapping = [
            ("subjective",   "SUBJECTIVE"),
            ("objective",    "OBJECTIVE"),
            ("assessment",   "ASSESSMENT"),
            ("differential", "DIFFERENTIAL DIAGNOSIS"),
            ("plan",         "PLAN"),
        ]
        for key, header in mapping:
            content = str(soap_note.get(key) or "").strip()
            if content:
                parts.append(f"{header}:\n{content}\n")

        for header, content in (soap_note.get("extra_sections") or {}).items():
            content = str(content).strip()
            if content:
                parts.append(f"{header.replace('_', ' ').upper()}:\n{content}\n")

        icd9 = soap_note.get("icd9_codes") or []
        if icd9:
            if isinstance(icd9, str):
                icd9 = [icd9]
            parts.append(f"\nICD9 CODES: {', '.join(str(code) for code in icd9)}")

        return "\n".join(parts)

    # ── Cleanup ───────────────────────────────────────────────────────────────

    def set_preferred_pharmacy(
        self,
        demographic_no: str,
        pharmacy_name: str,
        pharmacy_fax: str,
        expected_patient_name: str = "",
        make_primary: bool = True,
        progress_callback: Callable[[str], None] | None = None,
    ) -> dict:
        """
        Link an existing OSCAR pharmacy (matched by fax, then store number/name)
        to a patient's preferred list and optionally move it to the top.

        Never creates, edits or deletes shared pharmacy records.
        """
        if not re.fullmatch(r"\d{1,12}", str(demographic_no or "")):
            return {"success": False, "error": "A numeric OSCAR demographic number is required."}
        fax = _fax_digits(pharmacy_fax)
        if len(fax) != 10:
            return {"success": False, "error": "Pharmacy fax must contain a 10-digit number."}
        if not OSCAR_URL or not OSCAR_USERNAME:
            return {"success": False, "error": "OSCAR_URL / OSCAR_USERNAME not set in .env"}

        try:
            self._notify(progress_callback, "Connecting to the OSCAR browser…")
            self._setup_driver(progress_callback)
            driver = self._driver
            wait = WebDriverWait(driver, 30)
            self._login(wait)

            base = self._oscar_base()
            try:
                provider_no = self._provider_no()
            except RuntimeError as exc:
                return {"success": False, "error": str(exc)}

            self._notify(progress_callback, "Opening the patient's prescription page…")
            driver.get(
                f"{base}/oscarRx/choosePatient.do?providerNo={provider_no}&demographicNo={demographic_no}"
            )
            wait.until(lambda d: "choosePatient" in d.current_url or "Rx" in d.title)
            header = driver.execute_script("return document.body.innerText") or ""
            name_match = re.search(r"Patient Name:\s*(.+)", header)
            chart_name = name_match.group(1).strip() if name_match else ""
            if expected_patient_name and self._normalize_patient_name(
                expected_patient_name
            ) != self._normalize_patient_name(chart_name.split(" Age:")[0]):
                return {
                    "success": False,
                    "error": "The chart opened for this demographic number does not match the expected patient name.",
                }

            driver.get(f"{base}/oscarRx/SelectPharmacy2.jsp")
            wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "#pharmacyList tr.pharmacyItem")))
            time.sleep(1.5)

            rows = driver.execute_script(
                """return [...document.querySelectorAll('#pharmacyList tr.pharmacyItem')].map(r => ({
                    id: r.getAttribute('pharmid'),
                    name: r.querySelector('.pharmacyName').innerText.trim(),
                    city: r.querySelector('.city').innerText.trim(),
                    fax: r.querySelector('.fax').innerText.trim()}))"""
            )
            candidates = [r for r in rows if _fax_digits(r["fax"]) == fax]
            if len(candidates) > 1:
                store = _store_number(pharmacy_name)
                narrowed = [r for r in candidates if store and _store_number(r["name"]) == store]
                if not narrowed:
                    wanted = _pharmacy_key(pharmacy_name)
                    narrowed = [r for r in candidates if _pharmacy_key(r["name"]) == wanted]
                candidates = narrowed
            if not candidates:
                return {
                    "success": False,
                    "not_found": True,
                    "error": "No OSCAR pharmacy matches that fax number and store.",
                }
            if len(candidates) > 1:
                return {
                    "success": False,
                    "error": "Several OSCAR pharmacies match; choose one manually.",
                    "candidates": [{"id": r["id"], "name": r["name"], "city": r["city"]} for r in candidates],
                }
            target = candidates[0]

            def preferred_ids() -> list[str]:
                return driver.execute_script(
                    """return [...document.querySelectorAll('#preferredList div[pharmid]')]
                        .map(d => d.getAttribute('pharmid'))"""
                )

            already_linked = target["id"] in preferred_ids()
            if not already_linked:
                self._notify(progress_callback, f"Adding {target['name']} to the preferred pharmacies…")
                before = len(preferred_ids())
                driver.execute_script(
                    "jQuery(\"#pharmacyList tr.pharmacyItem[pharmid='\" + arguments[0] + \"']\").click();",
                    target["id"],
                )
                wait.until(lambda d: target["id"] in preferred_ids() and len(preferred_ids()) > before)

            moves = 0
            while make_primary and preferred_ids()[0] != target["id"] and moves < 10:
                self._notify(progress_callback, "Moving the pharmacy to the top…")
                marker = driver.find_element(By.TAG_NAME, "html")
                up_control = driver.find_element(
                    By.CSS_SELECTOR,
                    f"#preferredList div[pharmid='{target['id']}'] .prefUp",
                )
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", up_control)
                up_control.click()
                try:
                    wait.until(EC.staleness_of(marker))
                except TimeoutException:
                    break
                wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "#preferredList div[pharmid]")))
                moves += 1

            final = preferred_ids()
            if target["id"] not in final or (make_primary and final[0] != target["id"]):
                return {
                    "success": False,
                    "error": "OSCAR did not confirm the pharmacy change; check the preferred pharmacy list.",
                    "pharmacy": target["name"],
                }
            return {
                "success": True,
                "pharmacy": target["name"],
                "pharmacy_id": target["id"],
                "fax": target["fax"],
                "primary": bool(make_primary),
                "already_linked": already_linked,
            }
        except (TimeoutException, RuntimeError) as exc:
            log.exception("OSCAR pharmacy update failed")
            return {"success": False, "error": f"OSCAR pharmacy update stopped: {str(exc)[:300]}"}
        finally:
            self._cleanup()

    def prefill_prescription(
        self,
        demographic_no: str,
        items: list[dict],
        expected_patient_name: str = "",
        progress_callback: Callable[[str], None] | None = None,
        pharmacist_note: str = "",
        open_review: bool = False,
        signature_favourite: str = "",
    ) -> dict:
        """
        Draft prescriptions on the patient's OSCAR Rx pad.

        With open_review=True the draft is saved with OSCAR's own Save And Print
        button, which opens the review modal; pharmacist_note is typed into the
        modal's "Additional Notes to add to Rx" box and attached with Add to Rx.
        The modal is left open for the clinician to sign and send.

        Each item: {"drug": exact OSCAR drug name, "instructions": sig such as
        "Take 1 tab po bid x 7 days", "quantity": int, "repeats": int, "comment": str}.
        Without open_review the draft stays unsaved on the Rx pad. This never
        clicks Print, Fax, Discontinue or any signing control.
        """
        if not re.fullmatch(r"\d{1,12}", str(demographic_no or "")):
            return {"success": False, "error": "A numeric OSCAR demographic number is required."}
        if not items:
            return {"success": False, "error": "No prescription items were provided."}
        for item in items:
            if not str(item.get("drug", "")).strip() or not str(item.get("instructions", "")).strip():
                return {"success": False, "error": "Each prescription needs a drug name and instructions."}
            try:
                qty = int(item.get("quantity", 0))
                repeats = int(item.get("repeats", 0))
            except (TypeError, ValueError):
                return {"success": False, "error": "Quantity and repeats must be whole numbers."}
            if qty <= 0 or not 0 <= repeats <= 12:
                return {"success": False, "error": "Quantity must be positive and repeats between 0 and 12."}
        if not OSCAR_URL or not OSCAR_USERNAME:
            return {"success": False, "error": "OSCAR_URL / OSCAR_USERNAME not set in .env"}

        try:
            self._notify(progress_callback, "Connecting to the OSCAR browser…")
            self._setup_driver(progress_callback)
            driver = self._driver
            wait = WebDriverWait(driver, 30)
            self._login(wait)

            base = self._oscar_base()
            try:
                provider_no = self._provider_no()
            except RuntimeError as exc:
                return {"success": False, "error": str(exc)}

            self._notify(progress_callback, "Opening the patient's prescription page…")
            driver.get(
                f"{base}/oscarRx/choosePatient.do?providerNo={provider_no}&demographicNo={demographic_no}"
            )
            wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "#searchString")))
            header = driver.execute_script("return document.body.innerText") or ""
            name_match = re.search(r"Patient Name:\s*(.+)", header)
            chart_name = name_match.group(1).strip() if name_match else ""
            if expected_patient_name and self._normalize_patient_name(
                expected_patient_name
            ) != self._normalize_patient_name(chart_name.split(" Age:")[0]):
                return {
                    "success": False,
                    "error": "The chart opened for this demographic number does not match the expected patient name.",
                }

            main_handle = driver.current_window_handle
            drafted = []
            for item in items:
                drug = str(item["drug"]).strip()
                self._notify(progress_callback, f"Finding {drug} in OSCAR…")
                drug_id, candidates = self._find_drug(base, drug, main_handle)
                if not drug_id:
                    return {
                        "success": False,
                        "error": f"No exact OSCAR drug match for '{drug}'. Nothing further was drafted.",
                        "candidates": candidates[:15],
                        "drafted": drafted,
                    }

                before = set(
                    driver.execute_script(
                        "return [...document.querySelectorAll(\"[id^='set_']\")].map(e => e.id)"
                    )
                )
                driver.execute_script("setSearchedDrug(arguments[0], arguments[1], true);", drug_id, self.matched_drug_name or drug)
                wait.until(
                    lambda d: set(
                        d.execute_script(
                            "return [...document.querySelectorAll(\"[id^='set_']\")].map(e => e.id)"
                        )
                    )
                    - before
                )
                rid = (
                    set(
                        driver.execute_script(
                            "return [...document.querySelectorAll(\"[id^='set_']\")].map(e => e.id)"
                        )
                    )
                    - before
                ).pop().split("_", 1)[1]

                for field, value in (
                    ("instructions", str(item["instructions"]).strip()),
                    ("quantity", str(int(item["quantity"]))),
                    ("repeats", str(int(item.get("repeats", 0)))),
                    ("comment", str(item.get("comment", "")).strip()),
                ):
                    if field == "comment" and not value:
                        continue
                    element = driver.find_element(By.ID, f"{field}_{rid}")
                    driver.execute_script("arguments[0].scrollIntoView({block: 'center'}); arguments[0].value='';", element)
                    element.click()
                    element.send_keys(value)
                    element.send_keys("\t")
                    time.sleep(1.2)

                fields = driver.execute_script(
                    """const rid = arguments[0];
                    const out = {};
                    ['drugName','instructions','method','route','frequency','duration','durationUnit',
                     'quantity','repeats','comment'].forEach(k => {
                        const e = document.getElementById(k + '_' + rid);
                        out[k] = e ? (e.value || e.innerText || '').trim() : '';
                    });
                    return out;""",
                    rid,
                )
                warnings = [
                    f"OSCAR did not parse {k} from the instructions"
                    for k in ("route", "frequency", "duration")
                    if not fields.get(k)
                ]
                if fields.get("quantity") != str(int(item["quantity"])):
                    warnings.append("OSCAR did not keep the quantity; verify it before saving")
                drafted.append({"fields": fields, "warnings": warnings})

            review = None
            if open_review:
                review = self._open_review_modal(
                    wait, pharmacist_note, progress_callback, signature_favourite
                )

            alerts = driver.execute_script(
                """return document.getElementById('rxText').innerText.split('\\n')
                    .map(s => s.trim()).filter(s => /allerg|interaction/i.test(s)).slice(0, 8)"""
            )
            pharmacy = driver.execute_script(
                """const s = document.getElementById('Calcs');
                return s && s.options[s.selectedIndex] ? s.options[s.selectedIndex].text.trim() : ''"""
            )
            return {
                "success": True,
                "saved": bool(review),
                "patient": chart_name.split(" Age:")[0],
                "pharmacy": pharmacy,
                "drafted": drafted,
                "alerts": alerts,
                "review": review,
                "next": (
                    "Sign and send in the open OSCAR review modal."
                    if review
                    else "Review the draft in the OSCAR window, then Save And Print."
                ),
            }
        except (TimeoutException, RuntimeError, NoSuchElementException) as exc:
            log.exception("OSCAR prescription prefill failed")
            return {"success": False, "error": f"OSCAR prescription prefill stopped: {str(exc)[:300]}"}
        finally:
            self._cleanup()

    def _open_review_modal(
        self,
        wait: WebDriverWait,
        pharmacist_note: str,
        progress_callback: Callable[[str], None] | None,
        signature_favourite: str = "",
    ) -> dict:
        """Click Save And Print, attach the pharmacist note, and pick a favourite signature."""
        driver = self._driver
        self._notify(progress_callback, "Saving the prescription and opening the review modal…")
        button = driver.find_element(By.ID, "saveButton")
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", button)
        button.click()
        wait.until(EC.presence_of_element_located((By.ID, "lightwindow_iframe")))
        wait.until(lambda d: "ViewScript2" in (d.find_element(By.ID, "lightwindow_iframe").get_attribute("src") or ""))
        driver.switch_to.frame(driver.find_element(By.ID, "lightwindow_iframe"))
        try:
            wait.until(EC.presence_of_element_located((By.ID, "additionalNotes")))
            note = pharmacist_note.strip()
            note_attached = False
            if note:
                self._notify(progress_callback, "Adding the note to the pharmacist…")
                box = driver.find_element(By.ID, "additionalNotes")
                box.click()
                box.send_keys(note)
                add_button = driver.find_element(
                    By.CSS_SELECTOR, "input[type='button'][value='Add to Rx']"
                )
                add_button.click()
                time.sleep(1.5)
                driver.switch_to.frame(driver.find_element(By.ID, "preview"))
                shown = driver.execute_script(
                    "const e = document.getElementById('additNotes'); return e ? e.innerText : ''"
                )
                driver.switch_to.parent_frame()
                note_attached = " ".join(shown.split()) == " ".join(note.split())
            signature_applied = None
            if signature_favourite:
                self._notify(progress_callback, f"Selecting favourite signature {signature_favourite}…")
                signature_applied = self._select_favourite_signature(wait, signature_favourite)
            return {
                "modal_open": True,
                "note_attached": note_attached,
                "note": note,
                "signature_applied": signature_applied,
            }
        finally:
            driver.switch_to.default_content()

    def _select_favourite_signature(self, wait: WebDriverWait, favourite: str) -> bool:
        """Inside the review modal frame, choose a saved signature; True if it was drawn."""
        driver = self._driver
        driver.switch_to.frame(driver.find_element(By.ID, "signatureFrame"))
        try:
            select = wait.until(EC.presence_of_element_located((By.ID, "favouriteSignatures")))
            Select(select).select_by_visible_text(str(favourite))
            time.sleep(1.5)
            return bool(
                driver.execute_script(
                    """const c = document.getElementById('canvas');
                    if (!c) return false;
                    const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
                    for (let i = 3; i < d.length; i += 4) if (d[i] > 0) return true;
                    return false;"""
                )
            )
        except (TimeoutException, NoSuchElementException):
            return False
        finally:
            driver.switch_to.parent_frame()

    def fax_open_prescription(
        self,
        expected_patient_name: str = "",
        progress_callback: Callable[[str], None] | None = None,
    ) -> dict:
        """
        Press Fax in the prescription review modal that prefill_prescription left
        open. Only acts when exactly one enabled Fax control is present, the
        modal is for the expected patient, and the signature box is not blank.
        """
        if not OSCAR_URL or not OSCAR_USERNAME:
            return {"success": False, "error": "OSCAR_URL / OSCAR_USERNAME not set in .env"}
        try:
            self._notify(progress_callback, "Finding the open OSCAR prescription review…")
            self._setup_driver(progress_callback)
            driver = self._driver
            if not expected_patient_name.strip():
                return {"success": False, "error": "Patient name is required to confirm the prescription."}
            open_reviews = []
            for handle in driver.window_handles:
                driver.switch_to.window(handle)
                if any("ViewScript2" in (el.get_attribute("src") or "")
                       for el in driver.find_elements(By.ID, "lightwindow_iframe")):
                    open_reviews.append(handle)
            if not open_reviews:
                return {"success": False, "error": "No open OSCAR prescription review. Draft the prescription first."}
            if len(open_reviews) > 1:
                return {"success": False, "error": "More than one OSCAR prescription review is open; close the old ones, then fax."}
            driver.switch_to.window(open_reviews[0])
            frame = next(el for el in driver.find_elements(By.ID, "lightwindow_iframe")
                         if "ViewScript2" in (el.get_attribute("src") or ""))
            driver.switch_to.frame(frame)
            try:
                page = driver.execute_script("return document.body.innerText") or ""
                rx_text = page
                if driver.find_elements(By.ID, "preview"):  # the rendered prescription itself
                    driver.switch_to.frame(driver.find_element(By.ID, "preview"))
                    rx_text = (driver.execute_script("return document.body.innerText") or "") + "\n" + page
                    driver.switch_to.parent_frame()
                if not rx_names_patient(rx_text, expected_patient_name):
                    return {"success": False, "error": "The open prescription is not for this patient; nothing was faxed."}
                if not driver.find_elements(By.ID, "signatureFrame"):
                    return {"success": False, "error": "Could not find the signature box; sign and fax in OSCAR."}
                driver.switch_to.frame(driver.find_element(By.ID, "signatureFrame"))
                signed = driver.execute_script(
                    """const c = document.getElementById('canvas'); if (!c) return null;
                    const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
                    for (let i = 3; i < d.length; i += 4) if (d[i] > 0) return true; return false;"""
                )
                driver.switch_to.parent_frame()
                if signed is not True:
                    return {"success": False, "error": "Could not confirm the prescription is signed; sign it in OSCAR, then fax."}
                controls = driver.execute_script(
                    """return [...document.querySelectorAll('input[type=button],input[type=submit],button')]
                        .filter(b => b.offsetParent !== null)
                        .map((b, i) => ({i, label: (b.value || b.innerText || '').trim(), id: b.id || '', disabled: b.disabled}))"""
                )
                fax = [c for c in controls if re.search(r"\bfax\b", c["label"], re.I) and not c["disabled"]]
                if len(fax) != 1:
                    return {
                        "success": False,
                        "error": "Could not find exactly one enabled Fax button in the OSCAR review; fax it there.",
                        "controls": [c["label"] for c in controls if c["label"]][:20],
                    }
                fax_number = re.search(r"Fax[^0-9\n]{0,15}([0-9()\- .]{10,16})", page, re.I)
                self._notify(progress_callback, f"Pressing OSCAR's '{fax[0]['label']}'…")
                button = driver.execute_script(
                    """return [...document.querySelectorAll('input[type=button],input[type=submit],button')]
                        .filter(b => b.offsetParent !== null)[arguments[0]]""",
                    fax[0]["i"],
                )
                button.click()
                messages = []
                for _ in range(3):
                    try:
                        alert = WebDriverWait(driver, 6).until(EC.alert_is_present())
                    except TimeoutException:
                        break
                    text = alert.text or ""
                    messages.append(text)
                    if re.search(r"\b(error|fail(?:ed|ure)?|unable|could not|cannot|missing|invalid)\b", text, re.I):
                        alert.accept()
                        return {"success": False, "error": f"OSCAR reported: {text[:200]}"}
                    alert.accept()
                time.sleep(3)
                return {
                    "success": True,
                    "button": fax[0]["label"],
                    "fax_number": _fax_digits(fax_number.group(1)) if fax_number else "",
                    "messages": messages,
                    "next": "Fax sent to OSCAR's fax queue; confirm delivery in OSCAR's fax status.",
                }
            finally:
                try:
                    driver.switch_to.default_content()
                except Exception:
                    pass
        except NoSuchWindowException:
            return {"success": False, "error": "The OSCAR window closed before faxing; nothing was sent."}
        except (TimeoutException, RuntimeError, NoSuchElementException) as exc:
            log.exception("OSCAR prescription fax failed")
            return {"success": False, "error": f"OSCAR fax stopped: {str(exc)[:300]}"}
        finally:
            self._cleanup()

    def _search_drugs(self, base: str, query: str, main_handle: str) -> list[list[str]]:
        driver = self._driver
        driver.switch_to.new_window("tab")
        try:
            driver.get(f"{base}/oscarRx/searchDrug.do?rx2=true&{urlencode({'searchString': query})}")
            time.sleep(2)
            return driver.execute_script(
                """return [...document.querySelectorAll('a')].map(a => a.getAttribute('onclick') || '')
                    .map(o => o.match(/^setDrugRx2\\('([^']+)','([^']*)'\\)/)).filter(Boolean)
                    .map(m => [m[1], m[2]])"""
            )
        finally:
            driver.close()
            driver.switch_to.window(main_handle)

    def _find_drug(self, base: str, query: str, main_handle: str) -> tuple[str | None, list[str]]:
        """
        Return the OSCAR drug id for the query, else candidates (never a guess).
        Searches the full name, then the first word; the name OSCAR lists is left
        in self.matched_drug_name. Matching rules live in emr/drug_match.py.
        """
        from emr.drug_match import match_name

        self.matched_drug_name = None
        pool = {r[1]: r for r in self._search_drugs(base, query, main_handle)}
        drug_id, name, cands = match_name(query, list(pool.values()))
        if not drug_id:
            first = re.findall(r"[A-Za-z]{3,}", query)
            if first:
                for r in self._search_drugs(base, first[0], main_handle):
                    pool.setdefault(r[1], r)
                drug_id, name, cands = match_name(query, list(pool.values()))
        self.matched_drug_name = name
        return drug_id, cands

    def read_day_sheet(
        self,
        date: str,
        with_identity: bool = True,
        with_notes: bool = False,
        progress_callback: Callable[[str], None] | None = None,
    ) -> dict:
        """
        Read the provider day sheet for date (YYYY-MM-DD). Read-only: only GETs.

        Each appointment gets demographic_no / appointment_no (parsed from the
        Encounter link without opening it), time, visit type, reason and status.
        With with_identity, each distinct chart's Master Record is read once to
        capture the PHN and DOB so the demographic number can be confirmed
        against the PHN before anything is prepared for it.
        """
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date or "")):
            return {"success": False, "error": "Date must be YYYY-MM-DD."}
        if not OSCAR_URL or not OSCAR_USERNAME:
            return {"success": False, "error": "OSCAR_URL / OSCAR_USERNAME not set in .env"}
        year, month, day = (int(x) for x in date.split("-"))
        try:
            self._notify(progress_callback, "Connecting to the OSCAR browser…")
            self._setup_driver(progress_callback)
            driver = self._driver
            wait = WebDriverWait(driver, 30)
            self._login(wait)
            base = self._oscar_base()
            self._notify(progress_callback, f"Reading the day sheet for {date}…")
            driver.get(
                f"{base}/provider/providercontrol.jsp?year={year}&month={month}&day={day}"
                "&view=0&displaymode=day&dboperation=searchappointmentday&viewall=0"
            )
            time.sleep(3)
            raw = driver.execute_script(
                """return [...document.querySelectorAll('.appt')].map(a => {
                    const enc = a.querySelector('a.encounterBtn');
                    const link = a.querySelector('a.apptLink');
                    const img = a.querySelector('img');
                    return {
                        onclick: enc ? (enc.getAttribute('onclick') || '') : '',
                        name: link ? link.textContent.trim() : '',
                        status: img ? (img.getAttribute('title') || '') : '',
                        text: (a.innerText || '').slice(0, 400),
                    };
                })"""
            )
            appointments = []
            for item in raw:
                onclick = item["onclick"].replace("&amp;", "&")
                demo = re.search(r"demographicNo=(\d+)", onclick)
                appt = re.search(r"appointmentNo=(\d+)", onclick)
                if not demo:
                    continue
                reason = re.search(r"[?&]reason=([^&']*)", onclick)
                start = re.search(r"startTime=(\d{2}:\d{2})", onclick)
                visit = re.search(r"^\s*(Virtual|Phone|Telephone|In[- ]?person|Office)\b", item["text"], re.I | re.M)
                appointments.append({
                    "demographic_no": demo.group(1),
                    "appointment_no": appt.group(1) if appt else "",
                    "time": start.group(1) if start else "",
                    "name": item["name"],
                    "status": item["status"],
                    "visit_type": visit.group(1) if visit else "",
                    "reason": unquote_plus(reason.group(1)) if reason else "",
                })
            if with_identity:
                seen: dict[str, dict] = {}
                for a in appointments:
                    n = a["demographic_no"]
                    if n not in seen:
                        self._notify(progress_callback, f"Confirming identity {len(seen) + 1}/{len({x['demographic_no'] for x in appointments})}…")
                        driver.get(self._master_record_url(n))
                        time.sleep(1.5)
                        seen[n] = driver.execute_script(
                            """const v = n => { const e = document.getElementsByName(n)[0]; return e ? e.value.trim() : ''; };
                            return {phn: v('hin').replace(/\\D/g, ''),
                                    dob: [v('year_of_birth'), v('month_of_birth'), v('date_of_birth')].join('-'),
                                    last: v('last_name'), first: v('first_name')};"""
                        )
                    ident = seen[n]
                    a["phn"] = ident["phn"]
                    a["dob"] = ident["dob"]
                    a["chart_name"] = f"{ident['last']}, {ident['first']}".strip(", ")
                    a["name_exact"] = (
                        self._normalize_patient_name(a["name"])
                        == self._normalize_patient_name(a["chart_name"])
                    )
                    # The day sheet can show a preferred first name, so require the surname only.
                    surname_ok = bool(
                        set(re.findall(r"[a-z0-9]+", a["name"].split(",")[0].casefold()))
                        & set(re.findall(r"[a-z0-9]+", ident["last"].casefold()))
                    )
                    a["identity_ok"] = bool(
                        len(ident["phn"]) == 10
                        and re.fullmatch(r"\d{4}-\d{2}-\d{2}", ident["dob"])
                        and surname_ok
                    )
            if with_notes:
                for i, a in enumerate(appointments, 1):
                    self._notify(progress_callback, f"Reading chart notes {i}/{len(appointments)}…")
                    a["notes"] = self._read_chart_notes(a["demographic_no"])
            return {"success": True, "date": date, "appointments": appointments}
        except (TimeoutException, RuntimeError, NoSuchElementException) as exc:
            log.exception("OSCAR day sheet read failed")
            return {"success": False, "error": f"OSCAR day sheet read stopped: {str(exc)[:300]}"}
        finally:
            self._cleanup()

    def find_demographic_by_phn(self, phn: str, patient_name: str = "") -> dict:
        """
        Read-only lookup of the OSCAR demographic number for a PHN (the unique,
        billing-sensitive identifier). Returns the number only when exactly one
        chart matches and, if a name is given, its surname agrees.
        """
        digits = re.sub(r"\D", "", str(phn or ""))
        if len(digits) != 10:
            return {"success": False, "error": "A 10-digit PHN is required."}
        if not OSCAR_URL or not OSCAR_USERNAME:
            return {"success": False, "error": "OSCAR_URL / OSCAR_USERNAME not set in .env"}
        try:
            self._setup_driver(None)
            driver = self._driver
            wait = WebDriverWait(driver, 30)
            self._login(wait)
            driver.get(
                f"{self._oscar_base()}/demographic/demographiccontrol.jsp?"
                + urlencode({
                    "search_mode": "search_hin", "keyword": digits,
                    "orderby": "last_name, first_name", "dboperation": "search_titlename",
                    "limit1": 0, "limit2": 10, "displaymode": "Search", "ptstatus": "active",
                })
            )
            wait.until(lambda d: d.execute_script("return document.readyState") == "complete")
            raw_results = driver.execute_script(
                """return Array.from(document.querySelectorAll('a[href], [onclick], [data-demographic-no]'),
                    el => [el.getAttribute('href') || '', el.getAttribute('onclick') || '',
                           el.getAttribute('data-demographic-no') || '']);"""
            )
            ids = []
            m = re.search(r"[?&]demographic_no=(\d+)", driver.current_url, re.I)
            if m:
                ids.append(m.group(1))
            for href, onclick, data_id in raw_results:
                for value in (href, onclick):
                    match = re.search(r"(?:demographic_no|demographicNo)\s*[=:'\"]+\s*(\d+)", value, re.I)
                    if match and match.group(1) not in ids:
                        ids.append(match.group(1))
                if re.fullmatch(r"\d+", data_id) and data_id not in ids:
                    ids.append(data_id)
            if not ids:
                return {"success": False, "error": "No OSCAR chart has that PHN."}
            if len(ids) > 1:
                return {"success": False, "error": f"{len(ids)} charts match that PHN; enter the number manually."}
            demo = ids[0]
            driver.get(self._master_record_url(demo))
            wait.until(lambda d: d.find_elements(By.NAME, "hin"))
            vals = driver.execute_script(
                "return {hin: (document.getElementsByName('hin')[0]||{}).value||'',"
                " last: (document.getElementsByName('last_name')[0]||{}).value||'',"
                " first: (document.getElementsByName('first_name')[0]||{}).value||''}"
            )
            if re.sub(r"\D", "", vals["hin"]) != digits:
                return {"success": False, "error": "The chart's PHN does not match; not used."}
            surname = (patient_name or "").replace(",", " ").lower().split()
            if surname and vals["last"].strip().lower() not in surname:
                return {"success": False, "error": "PHN found, but the chart surname differs from the entered name.",
                        "chart_name": f"{vals['last']}, {vals['first']}"}
            return {"success": True, "demographic_no": demo, "chart_name": f"{vals['last']}, {vals['first']}"}
        except NoSuchWindowException:
            log.exception("OSCAR PHN lookup window was closed")
            return {"success": False, "error": "The OSCAR browser window closed during the PHN lookup. Reopen OSCAR and try again; no chart was changed."}
        except (TimeoutException, RuntimeError, NoSuchElementException) as exc:
            log.exception("OSCAR PHN lookup failed")
            return {"success": False, "error": str(exc)}
        finally:
            self._cleanup()

    def _read_chart_notes(self, demographic_no: str, limit: int = 6, max_chars: int = 9000) -> list[dict]:
        """
        Read a chart's notes through OSCAR's read-only "Show All Notes" page
        (CaseManagementEntry.do?method=allNotes), the same page the Show All Notes
        button opens. Returns the most recent notes as {"text": ...}; nothing is
        opened for editing and nothing is saved.
        """
        driver = self._driver
        main_handle = driver.current_window_handle
        driver.switch_to.new_window("tab")
        try:
            driver.get(f"{self._oscar_base()}/CaseManagementEntry.do?method=allNotes&demoNo={demographic_no}")
            WebDriverWait(driver, 20).until(lambda d: d.execute_script("return document.readyState") == "complete")
            time.sleep(1)
            texts = driver.execute_script(
                "return [...document.querySelectorAll('body > div')].map(x => x.innerText || '')"
            )
        finally:
            driver.close()
            driver.switch_to.window(main_handle)
        return [{"text": t[:max_chars]} for t in texts if t.strip()][-limit:]

    def _oscar_base(self) -> str:
        parsed = urlsplit(OSCAR_URL)
        path = parsed.path.rstrip("/")
        if path.lower().endswith((".do", ".jsp")):
            path = path.rsplit("/", 1)[0]
        return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))

    def keepalive(self) -> dict:
        """
        Passive: refresh the day sheet only if the bot's browser is running AND a day sheet tab is open
        (keeps the OSCAR session alive, rolls the date), unless someone used it in the last 5 minutes.
        Never launches the browser, never opens a tab, never logs in from scratch.
        """
        from emr.browser_home import _tabs, classify, tidy
        if not self._is_debug_port_open():
            return {"success": True, "skipped": "browser not running"}
        try:
            self._setup_driver(None)
            d = self._driver
            home = next((h for h, u in _tabs(d) if classify(u, h) == "home"), None)
            if not home:
                return {"success": True, "skipped": "no day sheet open"}
            d.switch_to.window(home)
            if not d.execute_script("return Date.now() - (window.__pabLastInput || 0) > 300000"):
                return {"success": True, "skipped": "day sheet in use"}
            d.refresh()
            WebDriverWait(d, 30).until(lambda x: x.execute_script("return document.readyState") == "complete")
            if "providercontrol" not in d.current_url and "appointmentprovideradminday" not in d.current_url:
                return {"success": True, "skipped": "OSCAR session ended; it will log in on the next task"}
            d.execute_script("""window.__pabLastInput = 0;
              ['keydown','mousedown','touchstart'].forEach(e => addEventListener(e, () => window.__pabLastInput = Date.now(), true));""")
            return {"success": True, **tidy(d)}
        except Exception as exc:
            return {"success": False, "error": str(exc)[:200]}
        finally:
            self._cleanup()

    def _cleanup(self):
        if self._driver and (self._reused_browser or KEEP_BROWSER):
            # Leave only the day sheet (in front), one Tia tab and the latest result you opened.
            try:
                from emr.browser_home import tidy
                tidy(self._driver, getattr(self, "_front_handle", None))
            except Exception:
                log.debug("tab tidy failed", exc_info=True)
        self._front_handle = None
        if self._driver:
            if self._reused_browser or KEEP_BROWSER:
                try:
                    self._driver.service.stop()
                except Exception:
                    log.exception("Could not stop the attached OSCAR ChromeDriver service")
            else:
                try:
                    self._driver.quit()
                except Exception:
                    log.exception("Could not close the OSCAR browser cleanly")
            self._driver = None

        if self._brave_process and not KEEP_BROWSER:
            try:
                self._brave_process.terminate()
                self._brave_process.wait(timeout=5)
            except Exception:
                try:
                    self._brave_process.kill()
                except Exception:
                    pass
            self._brave_process = None
        self._reused_browser = False


def build_oscar_drafts(soap_note) -> dict[str, str]:
    """Map only explicit, supported SOAP content to OSCAR's history sections."""
    encounter_note = OscarEMR._format_note(soap_note)
    source = encounter_note
    if isinstance(soap_note, dict) and isinstance(soap_note.get("raw"), str):
        source = f"{source}\n{soap_note['raw']}"

    drafts = {
        "encounter_note": encounter_note,
        "social_history": _extract_note_section(
            source, _SECTION_HEADING_ALIASES["social_history"]
        ),
        "medical_history": _extract_note_section(
            source, _SECTION_HEADING_ALIASES["medical_history"]
        ),
        "ongoing_concerns": _extract_note_section(
            source, _SECTION_HEADING_ALIASES["ongoing_concerns"]
        ),
        "reminders": _extract_note_section(
            source, _SECTION_HEADING_ALIASES["reminders"]
        ),
    }

    if not drafts["ongoing_concerns"] and isinstance(soap_note, dict):
        assessment = str(soap_note.get("assessment") or "").strip()
        if re.search(r"\b(ongoing|unresolved|persistent|chronic)\b", assessment, re.I):
            drafts["ongoing_concerns"] = assessment[:5000]

    if not drafts["reminders"] and isinstance(soap_note, dict):
        plan = str(soap_note.get("plan") or "")
        reminders = [
            line.strip(" \t-*•")
            for line in plan.splitlines()
            if re.search(
                r"\b(follow[\s-]?up|return|reassess|review in|repeat (?:labs?|testing|imaging))\b",
                line,
                re.I,
            )
        ]
        drafts["reminders"] = "\n".join(reminders)[:5000]

    return drafts


def _extract_note_section(text: str, aliases: tuple[str, ...]) -> str:
    headings = sorted(
        {alias for values in _SECTION_HEADING_ALIASES.values() for alias in values}
        | set(_KNOWN_NOTE_HEADINGS),
        key=len,
        reverse=True,
    )
    heading_pattern = "|".join(re.escape(heading) for heading in headings)
    start_pattern = re.compile(
        rf"(?im)^\s*(?:{'|'.join(re.escape(alias) for alias in aliases)})\s*:\s*"
    )
    start = start_pattern.search(text)
    if not start:
        return ""
    end_pattern = re.compile(rf"(?im)^\s*(?:{heading_pattern})\s*:\s*")
    end = end_pattern.search(text, start.end())
    content = text[start.end():end.start() if end else len(text)].strip()
    return content[:5000]
