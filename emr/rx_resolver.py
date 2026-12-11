"""Resolve a SOAP plan into prescription candidates from the diagnosis->treatment map.

Tier 1: explicit drug named in the Plan  -> strong match on the drug name.
Tier 2: learned history (what the physician confirmed before for similar context) and
        the physician's OSCAR favourites break ties between entries of the same drug.
No AI tier here. Anything not confidently resolved is returned as 'ambiguous' or
'unresolved' for the physician to decide; nothing is ever guessed.
"""
import json
import re
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAP_PATH = ROOT / "vocab" / "data" / "rx_treatment_map.json"
HISTORY_PATH = ROOT / "sessions" / "rx_history.json"  # git-ignored, no patient identifiers
_lock = threading.Lock()

STD_NOTE_FALLBACK = ""
FORM_WORDS = {
    "tablet", "capsule", "cream", "gel", "topical", "oral", "solution", "drops", "inhaler",
    "suspension", "ointment", "chewable", "delayed", "release", "extended", "spray", "nasal",
    "vaginal", "powder", "packet", "sachet", "eye", "ear", "dose", "units", "unit",
}
STRONG_BRAND_SKIP = {"apo", "auro", "teva", "pms", "jamp", "taro", "mar", "mint", "nra", "ag", "apx"}
CUE = re.compile(
    r"\b(rx|prescri\w*|start(?:ed)?|begin|commence|treat\w*|give|trial|course|"
    r"send\w*|pharmacy|medication|antibiotic)\b",
    re.I,
)
SIG_DAYS = re.compile(r"(?:x|for)\s*(\d{1,3})\s*(?:days?|d)\b", re.I)


def entry_key(entry: dict) -> str:
    o = entry["oscar"]
    return f"{o['drug_search_name']}|{o['sig']}"


def load_map() -> list[dict]:
    return json.loads(MAP_PATH.read_text())


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z][a-z0-9'&-]{2,}", (text or "").lower()))


BRAND_ALIASES = {"fucidin": "fusidic", "clindoxyl": "clindamycin", "differin": "adapalene"}


def _drug_tokens(entry: dict) -> set[str]:
    base = re.sub(r"\s+-\s+.*$", "", entry["oscar"]["drug_search_name"])
    toks = {
        w for w in re.findall(r"[a-z]{5,}", base.lower())
        if w not in FORM_WORDS and w not in STRONG_BRAND_SKIP
    }
    toks |= {b for b, g in BRAND_ALIASES.items() if g in toks}
    return toks


def _ind_tokens(entry: dict) -> set[str]:
    words = set()
    for ind in entry.get("indications", []):
        words |= _words(ind["indication"])
    for kw in entry.get("keywords", []):
        words |= _words(kw)
    return words - FORM_WORDS


def load_history() -> dict:
    try:
        return json.loads(HISTORY_PATH.read_text())
    except (OSError, ValueError):
        return {}


def record_choice(context_text: str, entry: dict) -> None:
    """Remember that this entry was confirmed for this kind of context (words only)."""
    key = entry_key(entry)
    words = sorted(_words(context_text) & _ind_tokens(entry))
    with _lock:
        hist = load_history()
        rec = hist.setdefault(key, {"count": 0, "context_words": {}})
        rec["count"] += 1
        for w in words:
            rec["context_words"][w] = rec["context_words"].get(w, 0) + 1
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        HISTORY_PATH.write_text(json.dumps(hist, indent=1, sort_keys=True))


def _plan_lines(note: dict | str) -> list[str]:
    plan = note.get("plan", "") if isinstance(note, dict) else str(note)
    if isinstance(note, dict):
        # A drug written under Medications (extra section or Subjective line) counts too.
        extra = note.get("extra_sections") or {}
        meds = [str(v) for k, v in extra.items() if "medication" in str(k).lower() and "allerg" not in str(k).lower()]
        meds += re.findall(r"(?im)^\W*(?:current\s+)?medications?\s*:\s*(.+)$", str(note.get("subjective", "")))
        plan = "\n".join([plan] + meds)
    lines = [ln.strip(" -*•\t") for ln in re.split(r"[\n;]+", plan) if ln.strip()]
    return lines


def suggest(note: dict | str, entries: list[dict] | None = None, max_candidates: int = 4) -> list[dict]:
    """Return one intent per Plan line that names a known drug."""
    entries = entries if entries is not None else load_map()
    hist = load_history()
    if isinstance(note, dict):
        context = " ".join(str(note.get(k, "")) for k in ("subjective", "assessment", "plan"))
        context += " " + " ".join(note.get("icd9_codes", []))
    else:
        context = str(note)
    ctx_words = _words(context)
    results = []
    for line in _plan_lines(note):
        lw = _words(line)
        scored = []
        for e in entries:
            strong = _drug_tokens(e) & lw
            if not strong:
                continue
            ind_hits = len(_ind_tokens(e) & ctx_words)
            score = 10 + 2 * ind_hits
            if e.get("in_favourites"):
                score += 1
            if e.get("verified_in_oscar"):
                score += 1
            h = hist.get(entry_key(e))
            if h:
                score += min(h["count"], 3) + sum(
                    1 for w in h["context_words"] if w in ctx_words
                )
            name_l = e["oscar"]["drug_search_name"].lower()
            for form in ("ointment", "cream", "gel", "lotion", "drops", "inhaler", "suspension"):
                if form in lw:
                    score += 4 if form in name_l else -2
            m = SIG_DAYS.search(line)
            if m and e["oscar"].get("duration") and str(e["oscar"]["duration"]) == m.group(1):
                score += 3
            scored.append((score, e, sorted(strong)))
        if not scored:
            continue
        scored.sort(key=lambda t: t[0], reverse=True)
        top = scored[0][0]
        runner = next((s for s, e, _ in scored[1:] if entry_key(e) != entry_key(scored[0][1])), None)
        if len(scored) == 1 or (runner is not None and top - runner >= 3):
            status = "resolved"
        else:
            status = "ambiguous"
        cues = bool(CUE.search(line))
        results.append({
            "plan_line": line,
            "status": status,
            "prescribing_cue": cues,
            "candidates": [
                {"score": s, "matched_on": m, "key": entry_key(e), "entry": e}
                for s, e, m in scored[:max_candidates]
            ],
        })
    return results


_SIMPLE_SIG = re.compile(r"^(\d+)\s*(?:TABS?|TABLETS?|CAPS?|CAPSULES?)\s+PO\s+(OD|QD|BID|TID|QID|HS)\b", re.I)
_PER_DAY = {"OD": 1, "QD": 1, "HS": 1, "BID": 2, "TID": 3, "QID": 4}


def _with_duration(sig: str, qty: int, prn) -> tuple[str, str | None]:
    """OSCAR requires a parseable duration; derive it from quantity when the sig is simple.

    Returns (sig, warning). The warning is set whenever the duration was derived or inconsistent.
    """
    m = _SIMPLE_SIG.match(sig.strip())
    if m and qty and not prn:
        per_day = int(m.group(1)) * _PER_DAY[m.group(2).upper()]
        days = max(1, round(qty / per_day))
        warn = None
        if qty % per_day:
            warn = f"Quantity {qty} is not a whole number of days at {per_day}/day; verify."
        elif qty // per_day < 3 and per_day > 1:
            warn = f"Quantity {qty} gives only {days} day(s) at {per_day}/day; the saved quantity may be a day count."
        return f"{sig.strip()} x {days} days", warn or "Duration derived from quantity; verify."
    if re.search(r"\bx\s*\d+\s*dose", sig, re.I):
        return sig, None
    if prn:
        return f"{sig.strip()} x 30 days", "PRN item given a 30 day duration; verify quantity."
    return sig, "Sig has no duration; OSCAR may reject it. Add one."


def to_item(entry: dict, pharmacist_note: str | None = None) -> dict:
    """Entry -> prefill_prescription item (exact OSCAR names; quantity/repeats numeric)."""
    o = entry["oscar"]
    qty = o.get("quantity")
    try:
        qty = int(float(qty))
    except (TypeError, ValueError):
        qty = 0
    try:
        reps = int(float(o.get("repeats") or 0))
    except (TypeError, ValueError):
        reps = 0
    sig, warn = o["sig"], None
    if not SIG_DAYS.search(sig):
        sig, warn = _with_duration(sig, qty, o.get("prn"))
    warnings = ([warn] if warn else []) + list(entry.get("review_notes", []))
    return {
        "drug": o["drug_search_name"],
        "instructions": sig,
        "quantity": qty,
        "repeats": reps,
        "comment": "",
        "warnings": warnings,
        "pharmacist_note": pharmacist_note if pharmacist_note is not None else (entry.get("pharmacist_note") or ""),
    }
