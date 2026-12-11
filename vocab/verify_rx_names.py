"""Read-only check that each drug_search_name in rx_treatment_map.json resolves in OSCAR.

Reuses the already-running OSCAR browser session (no repeated logins). Writes
vocab/data/rx_name_check.json: {name: {"exact_id": id|None, "candidates": [...]}}.
Only GETs searchDrug.do; nothing is saved or prescribed.
"""
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from selenium.webdriver.support.ui import WebDriverWait  # noqa: E402

from emr.oscar import OscarEMR  # noqa: E402

MAP = ROOT / "vocab/data/rx_treatment_map.json"
OUT = ROOT / "vocab/data/rx_name_check.json"


def main():
    entries = json.loads(MAP.read_text())
    names = sorted({e["oscar"]["drug_search_name"] for e in entries})
    result = json.loads(OUT.read_text()) if OUT.exists() else {}
    e = OscarEMR()
    try:
        e._setup_driver(lambda m: None)
        d = e._driver
        e._login(WebDriverWait(d, 30))
        base = e._oscar_base()
        d.get(f"{base}/oscarRx/choosePatient.do?providerNo=198&demographicNo=199396")
        time.sleep(3)
        main_handle = d.current_window_handle
        for n in names:
            if n in result:
                continue
            drug_id, cands = e._find_drug(base, n, main_handle)
            result[n] = {"exact_id": drug_id, "candidates": cands[:8]}
            OUT.write_text(json.dumps(result, indent=1))
        print("checked", len(names), "exact:", sum(1 for v in result.values() if v["exact_id"]))
    finally:
        e._cleanup()


if __name__ == "__main__":
    main()
