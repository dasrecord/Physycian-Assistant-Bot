"""
emr/browser_home.py
"Home base" for the bot's own Brave: the OSCAR day sheet is always there and in front,
plus at most one Tia tab. Tasks open their own tabs and leave only these behind.

Tab policy (decided by URL, so it works for tabs the bot did not open too):
  HOME       OSCAR day sheet (providercontrol.jsp)          kept, exactly one
  TIA        app.tiahealth.com                              kept, exactly one
  VIEWER     the latest "Open in OSCAR" tab                kept, exactly one
  PROTECTED  Rx, billing, encounter/eChart, fax, forms ...   never closed: may hold unsigned work
  CLOSABLE   lab/document viewers, Master Record, inbox,     closed at the end of each task
             search results, blank tabs
  anything else                                             left alone
"""

import logging
import re

log = logging.getLogger(__name__)

HOME_RX = re.compile(r"/provider/(providercontrol|appointmentprovideradminday)\.jsp", re.I)
TIA_RX = re.compile(r"^https://app\.tiahealth\.com/", re.I)
PROTECTED_RX = re.compile(
    r"oscarRx|/rx/|ViewScript|/billing/|billing\.do|casemgmt|CaseManagementEntry|IncomingEncounter|"
    r"/encounter/|/eform/|/form/|fax|consult|tickler|/messenger/|oscarMessenger|/prevention/|/oscarEncounter/",
    re.I,
)
CLOSABLE_RX = re.compile(
    r"/lab/CA/ALL/labDisplay\.jsp|/dms/showDocument\.jsp|ManageDocument\.do|/dms/inboxManage\.do|"
    r"/demographic/demographiccontrol\.jsp|/demographic/demographicsearch|/demographic/search|"
    r"^about:blank$|^chrome://newtab|^brave://newtab|^$",
    re.I,
)


# The newest "Open in OSCAR" tab (a CDP target id == Selenium window handle). One app process, so a
# module variable is enough; after a restart an old viewer is simply treated as closable.
_last_viewer: dict = {"handle": None}


def mark_viewer(handle: str):
    _last_viewer["handle"] = handle


def classify(url: str, handle: str = "") -> str:
    url = url or ""
    if handle and handle == _last_viewer["handle"] and not PROTECTED_RX.search(url):
        return "viewer"
    if HOME_RX.search(url):
        return "home"
    if TIA_RX.search(url):
        return "tia"
    if PROTECTED_RX.search(url):
        return "protected"
    if CLOSABLE_RX.search(url):
        return "closable"
    return "other"


def _tabs(d) -> list[tuple[str, str]]:
    """(handle, url) for every page tab, read from the browser's tab list: no tab is brought forward."""
    infos = d.execute_cdp_cmd("Target.getTargets", {}).get("targetInfos", [])
    live = set(d.window_handles)
    return [(t["targetId"], t.get("url", "")) for t in infos if t.get("type") == "page" and t["targetId"] in live]


def switch_home(d) -> bool:
    """Make the day sheet the working tab; else an OSCAR tab that is safe to reuse. False if none."""
    tabs = _tabs(d)
    for h, url in tabs:
        if classify(url, h) == "home":
            d.switch_to.window(h)
            return True
    for h, url in tabs:
        if classify(url, h) == "closable" and "oscar" in url.lower():
            d.switch_to.window(h)
            return True
    return False


def tidy(d, front: str | None = None) -> dict:
    """
    Close leftover task tabs; keep the first day sheet, the first Tia tab, the latest viewer, and anything
    protected or unrecognised. Then make `front` (or the day sheet) the working tab.
    """
    tabs = _tabs(d)
    kept = {"home": None, "tia": None}
    to_close = []
    for h, url in tabs:
        kind = classify(url, h)
        if kind in kept:
            if kept[kind] is None:
                kept[kind] = h
            else:
                to_close.append(h)
        elif kind == "closable" and h != front:
            to_close.append(h)
    closed = 0
    for h in to_close:
        if len(d.window_handles) - closed <= 1:
            break
        try:
            d.execute_cdp_cmd("Target.closeTarget", {"targetId": h})
            closed += 1
        except Exception:
            log.debug("could not close a tab", exc_info=True)
    target = front if front in d.window_handles else kept["home"]
    if target and target in d.window_handles:
        d.switch_to.window(target)
    elif d.window_handles:
        d.switch_to.window(d.window_handles[0])
    left = [classify(u, h) for h, u in _tabs(d)]
    return {"closed": closed, "has_home": bool(kept["home"]), "has_tia": bool(kept["tia"]), "left_open": left}
