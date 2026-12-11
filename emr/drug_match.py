"""Match a wanted drug name against OSCAR's own drug-search results (pure, no browser)."""
from __future__ import annotations

import re

FORM_SYNONYMS = {
    "ointment": ("ointment", "oint"), "cream": ("cream",), "gel": ("gel",),
    "lotion": ("lotion",), "tablet": ("tablet", "tab"), "capsule": ("capsule", "cap"),
    "drops": ("drops", "drop"), "inhaler": ("inhaler", "puffer"), "suspension": ("suspension",),
}
_NUM = r"\d+(?:\.\d+)?"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def match_name(query: str, results: list[list[str]]) -> tuple[str | None, str | None, list[str]]:
    """
    results: [[oscar_id, oscar_name], ...]. Returns (id, matched_name, candidates).
    Exact name first; otherwise a single result that has the drug word, every
    strength number and the dosage form. Never guesses between several.
    """
    wanted = _norm(query)
    exact = [r for r in results if _norm(r[1]) == wanted]
    if exact:
        return exact[0][0], exact[0][1], [r[1] for r in results]
    words = re.findall(r"[a-z]{3,}", wanted)
    if not words:
        return None, None, [r[1] for r in results]
    numbers = set(re.findall(_NUM, wanted))
    forms = [syn for form, syn in FORM_SYNONYMS.items() if form in wanted or any(x in words for x in syn)]
    matches = []
    for r in results:
        low = r[1].lower()
        if words[0] not in low or not numbers <= set(re.findall(_NUM, low)):
            continue
        if forms and not all(any(re.search(rf"\b{x}", low) for x in syn) for syn in forms):
            continue
        matches.append(r)
    if len(matches) == 1:
        return matches[0][0], matches[0][1], [r[1] for r in results]
    return None, None, [m[1] for m in matches] or [r[1] for r in results]
