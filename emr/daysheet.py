"""Parse the Well Health pre-populated OSCAR note and build a preliminary plan."""
from __future__ import annotations

import re

from emr import rx_resolver
from emr.oscar import parse_pharmacy

SECTION_RE = re.compile(
    r"^(PATIENT PROFILE|CHIEF COMPLAINT|HPI|MEDICATIONS|MEDICATION ALLERGIES|"
    r"PAST MEDICAL HISTORY|PHYSICAL EXAM|ASSESSMENT & PLAN|SOCIAL HISTORY.*|"
    r"REVIEW OF SYSTEMS|VACCINATION HISTORY)\s*$",
    re.I,
)

# Keyword rules for investigations / referrals to consider. Suggestions only.
WORKUP_RULES = [
    (r"\bsti\b|burning with urination|discharge|chlamydia|gonorrh", "labs",
     "STI screen: urine NAAT (GC/CT), HIV, syphilis, Hep B/C serology"),
    (r"\buti\b|urinary|dysuria|urination", "labs", "Urinalysis and urine C&S"),
    (r"diabet|a1c|glucose", "labs", "HbA1c, fasting glucose, lipids, ACR, creatinine/eGFR"),
    (r"cholesterol|lipid", "labs", "Fasting lipid profile"),
    (r"thyroid|fatigue|tired", "labs", "CBC, ferritin, TSH, B12"),
    (r"hypertension|blood pressure", "labs", "Creatinine/eGFR, electrolytes, lipids, urinalysis"),
    (r"acne.*(isotretinoin|accutane)|isotretinoin", "labs", "Baseline ALT, lipids, pregnancy test if applicable"),
    (r"back pain|knee pain|shoulder pain|joint pain|sprain", "imaging", "Consider X-ray if red flags or trauma"),
    (r"lump|mass|breast", "imaging", "Consider breast ultrasound/mammogram per age and exam"),
    (r"pap|cervical", "labs", "Cervical screening if due"),
    (r"depress|anxiety|mental health|panic", "referral", "Consider counselling / mental health referral"),
    (r"mole|lesion|skin cancer", "referral", "Consider dermatology referral"),
    (r"abdominal pain|blood in stool|rectal bleeding", "referral", "Consider GI referral / FIT"),
]


def parse_note(text: str) -> dict:
    sections: dict[str, str] = {}
    current = None
    for raw in (text or "").replace("\xa0", " ").split("\n"):
        line = raw.strip()
        if not line or set(line) <= {"`"}:
            continue
        if SECTION_RE.match(line):
            current = line.upper()
            sections.setdefault(current, "")
        elif current:
            sections[current] += line + "\n"
    profile = sections.get("PATIENT PROFILE", "")
    return {
        "pharmacy": parse_pharmacy(profile or text or ""),
        "chief_complaint": sections.get("CHIEF COMPLAINT", "").strip(),
        "hpi": sections.get("HPI", "").strip(),
        "medications": sections.get("MEDICATIONS", "").strip(),
        "allergies": sections.get("MEDICATION ALLERGIES", "").strip(),
        "pmh": sections.get("PAST MEDICAL HISTORY", "").strip(),
        "sections": list(sections),
    }


def find_prepopulated(notes: list[dict]) -> str:
    for n in reversed(notes or []):
        if "PATIENT PROFILE" in n.get("text", "").upper():
            return n["text"]
    return ""


def preliminary_plan(parsed: dict, max_rx: int = 3) -> dict:
    context = f"{parsed['chief_complaint']}\n{parsed['hpi']}".lower()
    words = rx_resolver._words(context)
    scored = []
    for entry in rx_resolver.load_map():
        toks = rx_resolver._ind_tokens(entry)
        hits = words & toks
        if hits:
            scored.append((len(hits), entry, sorted(hits)))
    scored.sort(key=lambda x: -x[0])
    rx = [
        {
            "key": rx_resolver.entry_key(e),
            "drug": e["oscar"]["drug_search_name"],
            "matched_on": h[:5],
        }
        for _, e, h in scored[:max_rx]
    ]
    workup = [
        {"type": kind, "item": item}
        for pat, kind, item in WORKUP_RULES
        if re.search(pat, context)
    ]
    return {"rx_candidates": rx, "workup": workup, "needs_review": True}
