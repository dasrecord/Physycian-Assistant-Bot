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
from urllib.parse import urlencode, urlsplit, urlunsplit

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.common.exceptions import (
    NoSuchElementException, NoSuchWindowException, TimeoutException,
)
from webdriver_manager.chrome import ChromeDriverManager

from config import OSCAR_URL, OSCAR_USERNAME, OSCAR_PASSWORD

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


class OscarEMR:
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
                args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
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

        brave_version = BRAVE_VERSION or self._detect_brave_version(brave_path)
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

    def _cleanup(self):
        if self._driver:
            if self._reused_browser:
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

        if self._brave_process:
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
