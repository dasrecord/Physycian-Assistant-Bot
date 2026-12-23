"""
emr/inbox.py
Reads the provider's OSCAR results inbox (HL7 labs and documents), reads each
result, and acknowledges the results a clinician approved.

Routes and selectors come from a read-only probe of the hosted OSCAR
(see OSCAR_UI_CRAWL.md, "Results inbox automation"):

- List:  dms/inboxManage.do?method=prepareForContentPage&searchProviderNo={me}&status=N
         rows are tr#labdoc_{segmentID}; a hidden labType input says HL7 or DOC.
- Lab:   lab/CA/ALL/labDisplay.jsp?segmentID=...   (abnormal values are coloured red)
- Doc:   dms/showDocument.jsp?segmentID=...        (pages are images; the original
         PDF is served by dms/ManageDocument.do?method=display&doc_no={id})
- Ack:   each viewer has form#acknowledgeForm_{id}; OSCAR's own Acknowledge button
         sets status=A and POSTs that form to oscarMDS/UpdateStatus.do.

Nothing here files, forwards, messages or creates ticklers.
"""

import base64
import io
import logging
import re
import time
from collections.abc import Callable
from urllib.parse import urlencode

from selenium.webdriver.support.ui import WebDriverWait

log = logging.getLogger(__name__)

INBOX_PAGE_SIZE = 50
MAX_INBOX_PAGES = 10
RESULT_TEXT_LIMIT = 12000
OCR_MAX_PAGES = 5

_ROWS_JS = r"""
return [...document.querySelectorAll('tr[id^="labdoc_"]')].map(tr => {
  const link = [...tr.querySelectorAll('a')]
      .map(a => a.getAttribute('onclick') || a.getAttribute('href') || '')
      .find(s => /reportWindow/.test(s)) || '';
  const type = tr.querySelector('input[name^="labType"]');
  const name = tr.querySelector('input[name="patientName"]');
  return {
    id: tr.id,
    cls: tr.className || '',
    cells: [...tr.cells].map(td => (td.innerText || '').trim()),
    link: link,
    lab_type: type ? type.value : '',
    patient_name: name ? name.value : '',
  };
})"""

# Result rows are tr.NormalRes; any other *Res class (AbnormalRes, ...) is a flagged value.
# (Red <font> text on this OSCAR is header names, not results.)
_LAB_JS = r"""
const rows = new Set();
document.querySelectorAll('tr[class*="Res"]:not(.NormalRes)')
  .forEach(tr => { const t = tr.innerText.replace(/\s+/g, ' ').trim(); if (t) rows.add(t.slice(0, 300)); });
const ids = [...document.querySelectorAll('[onclick]')].map(e => e.getAttribute('onclick'))
  .map(s => (s.match(/demographic_no=(\d+)/) || [])[1]).filter(Boolean);
return {
  text: document.body.innerText || '',
  flagged: [...rows].slice(0, 40),
  rows: [...document.querySelectorAll('tr[class*="Res"]')].slice(0, 400)
          .map(tr => [...tr.cells].map(c => c.innerText.replace(/\s+/g, ' ').trim().slice(0, 300))),
  demographic_no: ids.length ? ids[0] : '',
  has_ack_form: !!document.getElementById('acknowledgeForm_' + arguments[0]),
};"""

_DOC_JS = r"""
const id = arguments[0];
const v = k => { const e = document.getElementById(k + id) || document.getElementsByName(k)[0]; return e ? (e.value || '') : ''; };
const type = document.querySelector('select[name="docType"]');
const desc = document.querySelector('input[name="documentDescription"]');
return {
  demographic_no: v('demofind'),
  saved: v('saved'),
  doc_type: type && type.selectedIndex >= 0 ? type.options[type.selectedIndex].text.trim() : '',
  description: desc ? desc.value.trim() : '',
  pages: parseInt((document.getElementById('totalPage_' + id) || document.getElementsByName('totalPage_' + id)[0] || {}).value || '1', 10) || 1,
  text: document.body.innerText || '',
  has_ack_form: !!document.getElementById('acknowledgeForm_' + id),
};"""

_FETCH_B64_JS = r"""
const done = arguments[arguments.length - 1];
fetch(arguments[0], {credentials: 'include'}).then(async r => {
  const type = r.headers.get('content-type') || '';
  const bytes = new Uint8Array(await r.arrayBuffer());
  let bin = '';
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  done({status: r.status, type: type, b64: btoa(bin)});
}).catch(e => done({status: 0, error: String(e)}));"""

# Serialises OSCAR's own acknowledge form exactly as its Acknowledge button does
# (status=A plus the comment) and POSTs it with the page's CSRF token.
_ACK_JS = r"""
const [id, comment, url] = [arguments[0], arguments[1], arguments[2]];
const done = arguments[arguments.length - 1];
const form = document.getElementById('acknowledgeForm_' + id);
if (!form) { done({ok: false, error: 'OSCAR acknowledge form not found'}); return; }
const body = new URLSearchParams();
for (const el of form.elements) {
  if (!el.name || el.disabled || ['button', 'submit', 'reset', 'file'].includes(el.type)) continue;
  if ((el.type === 'checkbox' || el.type === 'radio') && !el.checked) continue;
  body.append(el.name, el.value);
}
body.set('status', 'A');
body.set('comment', comment);
const tokenEl = form.querySelector('input[name="OWASP-CSRF-TOKEN"]') || document.querySelector('input[name="OWASP-CSRF-TOKEN"]');
const headers = {'Content-Type': 'application/x-www-form-urlencoded'};
if (tokenEl) headers['OWASP-CSRF-TOKEN'] = tokenEl.value;
fetch(url, {method: 'POST', credentials: 'include', headers: headers, body: body.toString()})
  .then(r => done({ok: r.ok, status: r.status}))
  .catch(e => done({ok: false, error: String(e)}));"""

_PATIENT_JS = r"""
const v = n => { const e = document.getElementsByName(n)[0]; return e ? (e.value || '').trim() : ''; };
return {
  phn: v('hin').replace(/\D/g, ''),
  dob: [v('year_of_birth'), v('month_of_birth'), v('date_of_birth')].join('-'),
  last: v('last_name'), first: v('first_name'),
  email: /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(v('email')) ? v('email') : '',
  phones: [['home', v('phone')], ['work', v('phone2')], ['cell', v('demo_cell') || v('cell')]]
            .filter(p => p[1].replace(/\D/g, '').length >= 7),
};"""


def parse_inbox_row(raw: dict) -> dict | None:
    """Turn one tr#labdoc_ row (as read by _ROWS_JS) into an inbox item, or None."""
    match = re.fullmatch(r"labdoc_(\d+)", str(raw.get("id", "")))
    path = re.search(r"'(/[^']+\.jsp\?[^']*)'", raw.get("link", "") or "")
    if not match or not path:
        return None
    view_path = path.group(1)
    if "labDisplay" in view_path:
        kind = "lab"
    elif "showDocument" in view_path:
        kind = "doc"
    else:
        kind = "other"
    cells = list(raw.get("cells") or []) + [""] * 10
    result_status = cells[3].strip()
    name = (raw.get("patient_name") or cells[1]).strip().lstrip("*").strip()
    lab_type = (raw.get("lab_type") or "").strip()
    return {
        # Lab segment ids and document numbers are separate sequences: key on both.
        "key": f"{lab_type or kind.upper()}-{match.group(1)}",
        "segment_id": match.group(1),
        "kind": kind,
        "lab_type": lab_type,
        "view_path": view_path,
        "patient_name": name,
        "hin": re.sub(r"\D", "", cells[0]),
        "sex": cells[2].strip(),
        "abnormal": "abnormal" in (raw.get("cls") or "").lower() or result_status.upper() in {"A", "ABNORMAL"},
        "date": cells[4].strip(),
        "priority": cells[5].strip().strip("-"),
        "requesting": cells[6].strip(),
        "discipline": cells[7].strip(),
        "report_status": cells[8].strip(),
    }


def pdf_text(data: bytes, max_chars: int = RESULT_TEXT_LIMIT) -> str:
    """Text layer of a PDF; '' for scans with no text or unreadable files."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        parts = []
        for page in reader.pages[:15]:
            parts.append(page.extract_text() or "")
            if sum(len(p) for p in parts) > max_chars:
                break
        return re.sub(r"[ \t]+", " ", "\n".join(parts)).strip()[:max_chars]
    except Exception:
        log.warning("Could not extract text from an inbox PDF", exc_info=True)
        return ""


def ocr_image(data: bytes) -> str:
    """Text from a page image with Apple Vision (on-device); '' if unavailable."""
    try:
        from PIL import Image
        from ocrmac import ocrmac

        img = Image.open(io.BytesIO(data)).convert("RGB")
        lines = ocrmac.OCR(img, recognition_level="accurate", language_preference=["en-US"]).recognize()
        return "\n".join(line[0] for line in lines)
    except Exception:
        log.warning("OCR of an inbox page failed", exc_info=True)
        return ""


def surname_matches(inbox_name: str, chart_last: str) -> bool:
    """True when the inbox row's surname shares a token with the chart's surname."""
    row = set(re.findall(r"[a-z]+", (inbox_name or "").split(",")[0].casefold()))
    chart = set(re.findall(r"[a-z]+", (chart_last or "").casefold()))
    return bool(row & chart)


def signed_in_provider(page_source: str) -> str:
    """
    The signed-in provider's number, from the day sheet.

    Group schedules carry other clinicians' provider_no links, so a bare
    provider_no= is never trusted. Two sources are: the curProvider_no
    variable (older day sheets), or the toolbar's own Preferences link
    (providerpreference.jsp?provider_no=), which always opens the signed-in
    user's preferences. Each must give exactly one value, and if both are
    present they must agree.
    """
    page = page_source or ""
    cur = set(re.findall(r"curProvider_?[Nn]o\s*[=:]\s*['\"]?(\d+)", page))
    pref = set(re.findall(r"providerpreference\.jsp\?[^'\"<>\s]*?\bprovider_no=(\d+)", page))
    found = cur or pref
    if len(found) != 1 or (cur and pref and cur != pref):
        raise RuntimeError(
            "Could not identify the signed-in OSCAR provider on the day sheet; nothing was read or changed."
        )
    return found.pop()


class InboxMixin:
    """Results-inbox methods for OscarEMR (uses its driver, login and cleanup)."""

    def _provider_no(self) -> str:
        """The signed-in provider (see signed_in_provider), never another clinician's link."""
        return signed_in_provider(self._driver.page_source)

    def _host(self) -> str:
        return self._oscar_base().rsplit("/oscar", 1)[0]

    def _inbox_items(self, provider_no: str, progress: Callable[[str], None] | None) -> tuple[list[dict], bool]:
        """(items, truncated): truncated is True when the page cap was hit with more rows waiting."""
        driver = self._driver
        items: dict[str, dict] = {}
        truncated = False
        for page in range(1, MAX_INBOX_PAGES + 1):
            self._notify(progress, f"Reading your results inbox (page {page})…")
            driver.get(
                f"{self._oscar_base()}/dms/inboxManage.do?"
                + urlencode({
                    "method": "prepareForContentPage", "searchProviderNo": provider_no,
                    "searchUnclaimed": "false", "providerNo": provider_no, "status": "N",
                    "page": page, "pageSize": INBOX_PAGE_SIZE, "isListView": "true",
                    "startDate": "", "endDate": "", "demoNo": "", "recoveredHrmFilter": "show",
                    "eOrderCategory": "L", "view": "all",
                })
            )
            WebDriverWait(driver, 30).until(lambda d: d.execute_script("return document.readyState") == "complete")
            time.sleep(1.5)
            rows = driver.execute_script(_ROWS_JS)
            for raw in rows:
                item = parse_inbox_row(raw)
                if item and item["key"] not in items:
                    items[item["key"]] = item
            if len(rows) < INBOX_PAGE_SIZE:
                break
            truncated = page == MAX_INBOX_PAGES
        return list(items.values()), truncated

    def _read_patient(self, demographic_no: str, cache: dict) -> dict:
        if demographic_no not in cache:
            self._driver.get(self._master_record_url(demographic_no))
            WebDriverWait(self._driver, 20).until(lambda d: d.find_elements("name", "hin"))
            p = self._driver.execute_script(_PATIENT_JS)
            p["chart_name"] = f"{p['last']}, {p['first']}".strip(", ")
            cache[demographic_no] = p
        return cache[demographic_no]

    def _read_one(self, item: dict, patients: dict) -> None:
        """Fill item with text, flags, demographic and patient contact details. Read-only."""
        driver = self._driver
        driver.get(self._host() + item["view_path"])
        WebDriverWait(driver, 30).until(lambda d: d.execute_script("return document.readyState") == "complete")
        time.sleep(1.5)
        seg = item["segment_id"]
        if item["kind"] == "lab":
            data = driver.execute_script(_LAB_JS, seg)
            item["text"] = data["text"][:RESULT_TEXT_LIMIT]
            item["flagged"] = data["flagged"]
            item["rows"] = data.get("rows") or []
            demo = data["demographic_no"]
            item["demographic_no"] = demo if re.fullmatch(r"\d+", demo or "") and demo not in ("0", "-1") else ""
        elif item["kind"] == "doc":
            data = driver.execute_script(_DOC_JS, seg)
            demo = data["demographic_no"]
            item["demographic_no"] = demo if re.fullmatch(r"\d+", demo or "") and demo not in ("0", "-1") else ""
            item["doc_saved"] = data["saved"] != "false"
            item["doc_type"] = data["doc_type"]
            item["description"] = data["description"]
            item["flagged"] = []
            fetched = driver.execute_async_script(
                _FETCH_B64_JS, f"{self._oscar_base()}/dms/ManageDocument.do?method=display&doc_no={seg}"
            )
            body, source = "", "none"
            if fetched.get("status") == 200 and "pdf" in (fetched.get("type") or ""):
                body = pdf_text(base64.b64decode(fetched["b64"]))
                source = "pdf" if body else "none"
            if not body:  # scanned: OCR OSCAR's own page images
                pages = []
                for page in range(1, min(int(data.get("pages") or 1), OCR_MAX_PAGES) + 1):
                    img = driver.execute_async_script(
                        _FETCH_B64_JS,
                        f"{self._oscar_base()}/dms/ManageDocument.do?method=viewDocPage&doc_no={seg}&curPage={page}",
                    )
                    if img.get("status") == 200 and img.get("b64"):
                        pages.append(ocr_image(base64.b64decode(img["b64"])))
                body = "\n\n".join(p for p in pages if p)[:RESULT_TEXT_LIMIT]
                source = "ocr" if body else "none"
            item["text"] = body
            item["text_source"] = source
        else:
            data = {"has_ack_form": False}
            item["text"] = ""
            item["flagged"] = []
            item["demographic_no"] = ""
        item["can_acknowledge"] = bool(data.get("has_ack_form")) and bool(item["demographic_no"]) and item.get("doc_saved", True)
        if item["demographic_no"]:
            try:
                p = self._read_patient(item["demographic_no"], patients)
            except Exception as exc:  # keep the result text; only the chart details are missing
                log.exception("Could not read the linked chart")
                item["can_acknowledge"] = False
                item["read_error"] = f"Linked chart could not be read: {str(exc)[:150]}"
                return
            item.update({"chart_name": p["chart_name"], "dob": p["dob"], "phn": p["phn"], "phones": p["phones"], "email": p.get("email", "")})
            item["name_mismatch"] = bool(item["patient_name"]) and not surname_matches(item["patient_name"], p["last"])

    def scan_inbox(self, progress_callback: Callable[[str], None] | None = None) -> dict:
        """
        Read every new (unacknowledged) result in this provider's inbox, with
        the result text and the patient's phone numbers. Read-only.
        """
        from config import OSCAR_URL, OSCAR_USERNAME

        if not OSCAR_URL or not OSCAR_USERNAME:
            return {"success": False, "error": "OSCAR_URL / OSCAR_USERNAME not set in .env"}
        try:
            self._notify(progress_callback, "Connecting to the OSCAR browser…")
            self._setup_driver(progress_callback)
            self._login(WebDriverWait(self._driver, 30))
            provider_no = self._provider_no()
            main = self._driver.current_window_handle
            self._driver.switch_to.new_window("tab")
            try:
                items, truncated = self._inbox_items(provider_no, progress_callback)
                patients: dict = {}
                for i, item in enumerate(items, 1):
                    self._notify(progress_callback, f"Reading result {i}/{len(items)}…")
                    try:
                        self._read_one(item, patients)
                    except Exception as exc:
                        log.exception("Could not read inbox item")
                        item.update({"text": "", "flagged": [], "can_acknowledge": False,
                                     "read_error": str(exc)[:200]})
            finally:
                self._driver.close()
                self._driver.switch_to.window(main)
            return {"success": True, "provider_no": provider_no, "items": items, "truncated": truncated,
                    "limit": MAX_INBOX_PAGES * INBOX_PAGE_SIZE}
        except Exception as exc:
            log.exception("OSCAR inbox scan failed")
            return {"success": False, "error": f"OSCAR inbox scan stopped: {str(exc)[:300]}"}
        finally:
            self._cleanup()

    def open_result(self, view_path: str) -> dict:
        """Open a result in a new tab of the logged-in OSCAR browser and bring it forward."""
        if not str(view_path or "").startswith("/oscar/"):
            return {"success": False, "error": "Invalid result reference."}
        try:
            self._setup_driver(None)
            self._login(WebDriverWait(self._driver, 30))
            self._driver.switch_to.new_window("tab")
            self._driver.get(self._host() + view_path)
            from emr.browser_home import mark_viewer
            mark_viewer(self._driver.current_window_handle)    # tidy keeps the newest one, in front
            self._front_handle = self._driver.current_window_handle
            # Minimise/restore raises the window above other apps on macOS.
            rect = self._driver.get_window_rect()
            self._driver.minimize_window()
            self._driver.set_window_rect(**rect)
            return {"success": True}
        except Exception as exc:
            log.exception("Could not open the result in OSCAR")
            return {"success": False, "error": f"Could not open the result: {str(exc)[:200]}"}
        finally:
            self._cleanup()

    def acknowledge_results(
        self,
        items: list[dict],
        comment: str = "",
        progress_callback: Callable[[str], None] | None = None,
    ) -> dict:
        """
        Acknowledge each {key, segment_id, view_path} the clinician approved, the way
        OSCAR's Acknowledge button does, then re-read the inbox to confirm each
        one left the New list. Never files, forwards or messages.
        """
        from config import OSCAR_URL, OSCAR_USERNAME

        if not OSCAR_URL or not OSCAR_USERNAME:
            return {"success": False, "error": "OSCAR_URL / OSCAR_USERNAME not set in .env"}
        for it in items:
            if (not re.fullmatch(r"\d{1,12}", str(it.get("segment_id", "")))
                    or not re.fullmatch(r"[A-Z0-9]{2,8}-\d{1,12}", str(it.get("key", "")))
                    or not str(it.get("view_path", "")).startswith("/oscar/")):
                return {"success": False, "error": "Invalid result reference; nothing was acknowledged."}
        comment = str(comment or "")[:250]
        done, failed = [], []
        try:
            self._setup_driver(progress_callback)
            self._login(WebDriverWait(self._driver, 30))
            provider_no = self._provider_no()
            main = self._driver.current_window_handle
            self._driver.switch_to.new_window("tab")
            try:
                for i, it in enumerate(items, 1):
                    seg, key = it["segment_id"], it["key"]
                    self._notify(progress_callback, f"Acknowledging {i}/{len(items)}…")
                    try:
                        self._driver.get(self._host() + it["view_path"])
                        WebDriverWait(self._driver, 30).until(
                            lambda d: d.execute_script("return document.readyState") == "complete"
                        )
                        time.sleep(1)
                        res = self._driver.execute_async_script(
                            _ACK_JS, seg, comment, f"{self._oscar_base()}/oscarMDS/UpdateStatus.do"
                        )
                        (done if res.get("ok") else failed).append(
                            {"key": key, **({} if res.get("ok") else {"error": res.get("error") or f"HTTP {res.get('status')}"})}
                        )
                    except Exception as exc:
                        failed.append({"key": key, "error": str(exc)[:200]})
                self._notify(progress_callback, "Confirming acknowledgements in the inbox…")
                still_new = {x["key"] for x in self._inbox_items(provider_no, None)[0]}
            finally:
                self._driver.close()
                self._driver.switch_to.window(main)
            confirmed = [d for d in done if d["key"] not in still_new]
            for d in done:
                if d["key"] in still_new:
                    failed.append({"key": d["key"], "error": "OSCAR accepted the request but the result is still New"})
            return {"success": not failed, "acknowledged": [d["key"] for d in confirmed], "failed": failed}
        except Exception as exc:
            log.exception("OSCAR acknowledgement failed")
            return {
                "success": False,
                "error": f"OSCAR acknowledgement stopped: {str(exc)[:300]}",
                "acknowledged_unverified": [d["key"] for d in done],
                "failed": failed,
            }
        finally:
            self._cleanup()
