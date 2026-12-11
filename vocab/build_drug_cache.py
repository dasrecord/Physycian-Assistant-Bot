"""Read-only: cache OSCAR's own drug-search results for every drug in the treatment map.

Writes vocab/data/oscar_drug_cache.json ({search_word: [[id, name], ...]}) and prints
how each map entry resolves against it. Only GETs searchDrug.do; nothing is saved.
Reuses the running OSCAR browser session (no new logins).
"""
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from selenium.webdriver.support.ui import WebDriverWait  # noqa: E402

from emr.drug_match import match_name  # noqa: E402
from emr.oscar import OscarEMR  # noqa: E402

MAP = ROOT / "vocab/data/rx_treatment_map.json"
CACHE = ROOT / "vocab/data/oscar_drug_cache.json"
REPORT = ROOT / "vocab/data/oscar_drug_report.json"


def first_word(name):
    m = re.search(r"[A-Za-z]{3,}", name)
    return m.group(0).upper() if m else None


def pool_for(cache, name):
    pool = {}
    for key in (name.upper(), first_word(name)):
        for r in cache.get(key, []):
            pool.setdefault(r[1], r)
    return list(pool.values())


def main():
    entries = json.loads(MAP.read_text())
    names = sorted({e["oscar"]["drug_search_name"] for e in entries})
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    queries = sorted({q for n in names for q in (n.upper(), first_word(n)) if q})
    todo = [q for q in queries if q not in cache]
    if todo:
        e = OscarEMR()
        try:
            e._setup_driver(lambda m: None)
            d = e._driver
            e._login(WebDriverWait(d, 30))
            base = e._oscar_base()
            d.get(f"{base}/oscarRx/choosePatient.do?providerNo=198&demographicNo=199396")
            time.sleep(3)
            handle = d.current_window_handle
            for i, q in enumerate(todo, 1):
                cache[q] = e._search_drugs(base, q, handle)
                if i % 20 == 0:
                    CACHE.write_text(json.dumps(cache, indent=1))
                    print(f"{i}/{len(todo)}", flush=True)
        finally:
            CACHE.write_text(json.dumps(cache, indent=1))
            e._cleanup()
    report = {}
    for n in names:
        drug_id, matched, cands = match_name(n, pool_for(cache, n))
        status = "exact" if matched and matched.lower() == n.lower() else "fuzzy" if matched else "none"
        report[n] = {"status": status, "oscar_name": matched, "candidates": cands[:8]}
    REPORT.write_text(json.dumps(report, indent=1))
    counts = {s: sum(1 for v in report.values() if v["status"] == s) for s in ("exact", "fuzzy", "none")}
    print(counts)
    for n, v in report.items():
        if v["status"] != "exact":
            print(f"{v['status'].upper():5} {n} -> {v['oscar_name'] or v['candidates'][:3]}")


if __name__ == "__main__":
    main()
