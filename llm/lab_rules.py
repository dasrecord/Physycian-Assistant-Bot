"""
llm/lab_rules.py
Deterministic reading of lab results and the physician's own threshold rules (lab_rules.toml).

- parse_rows(): OSCAR result-table rows -> values, reference ranges, low/high computed by us
  (not by the model, and not only from the lab's Abn flag).
- evaluate(): applies lab_rules.toml. A matching rule sets a minimum urgency and an action the
  model's opinion cannot go below. Each hit carries the exact value and threshold, for display.

Pure functions, no I/O except loading the TOML; cheap enough to run on every result.
"""

import re
import tomllib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

RULES_PATH = Path(__file__).resolve().parent.parent / "lab_rules.toml"
LEVELS = ("routine", "soon", "urgent")          # severity order; "routine" still means follow-up


# ── Parsing ──────────────────────────────────────────────────────────────────

_NUM = r"[-+]?\d+(?:\.\d+)?"


def norm_name(name: str) -> str:
    """'Hemoglobin A1c info' -> 'hemoglobin a1c'; 'C Reactive Protein' -> 'c reactive protein'."""
    n = re.sub(r"\binfo\s*$", "", (name or "").strip(), flags=re.I)
    n = re.sub(r"\([^)]*\)", " ", n)              # drop '(HBsAb)'-style abbreviations
    n = re.sub(r"[^a-z0-9]+", " ", n.lower())
    return " ".join(n.split())


def norm_units(u: str) -> str:
    return re.sub(r"\s+", "", (u or "").lower()).replace("µ", "u")


def parse_value(text: str) -> tuple[float, str] | None:
    """'5.2' -> (5.2, ''), '<0.5' -> (0.5, '<'), '>90' -> (90, '>'); None if not numeric."""
    m = re.fullmatch(rf"\s*(<=|>=|<|>)?\s*({_NUM})\s*", text or "")
    if not m:
        return None
    return float(m.group(2)), m.group(1) or ""


def parse_range(text: str) -> tuple[float | None, float | None]:
    """'3.5-5.0' -> (3.5, 5.0); '<5' / '<=5' -> (None, 5); '>=60' / '>60' -> (60, None)."""
    t = (text or "").strip()
    m = re.fullmatch(rf"({_NUM})\s*[-–]\s*({_NUM})", t)
    if m:
        return float(m.group(1)), float(m.group(2))
    m = re.fullmatch(rf"(<=|<)\s*({_NUM})", t)
    if m:
        return None, float(m.group(2))
    m = re.fullmatch(rf"(>=|>)\s*({_NUM})", t)
    if m:
        return float(m.group(2)), None
    return None, None


@dataclass
class Result:
    name: str            # as the lab wrote it (without ' info')
    key: str             # normalized name used for rule matching
    raw: str             # result text as shown
    value: float | None
    qualifier: str       # '<', '>' or ''
    low: float | None
    high: float | None
    units: str
    lab_flag: str        # the lab's Abn column (N, H, L, HH, LL, A ...)
    status: str = ""     # 'low' | 'high' | 'normal' | '' (not numeric / no range)

    def line(self) -> str:
        rng = (f"{self.low:g}-{self.high:g}" if self.low is not None and self.high is not None
               else f"<{self.high:g}" if self.high is not None else f">{self.low:g}" if self.low is not None else "no range")
        tag = {"low": "LOW", "high": "HIGH", "normal": "normal"}.get(self.status, "")
        flag = f" lab flag {self.lab_flag}" if self.lab_flag and self.lab_flag not in ("N",) else ""
        return f"{self.name}: {self.raw} {self.units} [ref {rng}] {tag}{flag}".replace("  ", " ").strip()


def parse_rows(rows: list[list[str]]) -> tuple[list[Result], list[str]]:
    """OSCAR lab table rows (cells) -> (results, comment lines). 8-cell rows are results."""
    results, comments = [], []
    for cells in rows or []:
        cells = [(c or "").strip() for c in cells]
        if len(cells) >= 5 and cells[0] and len(cells) == 8:
            name = re.sub(r"\s*\binfo\s*$", "", cells[0], flags=re.I)
            pv = parse_value(cells[1])
            low, high = parse_range(cells[3])
            r = Result(name, norm_name(name), cells[1], pv[0] if pv else None, pv[1] if pv else "",
                       low, high, cells[4], cells[2].upper())
            if r.value is not None and (low is not None or high is not None):
                v, q = r.value, r.qualifier
                # '<0.5' against a lower limit of 1 is low; '<5' against an upper limit of 10 is normal.
                if low is not None and v < low and q != ">":
                    r.status = "low"
                elif high is not None and v > high and q != "<":
                    r.status = "high"
                else:
                    r.status = "normal"
            results.append(r)
        else:
            text = " ".join(c for c in cells if c)
            if text and len(text) > 3:
                comments.append(text[:400])
    return results, comments


def age_on(dob: str, when: date | None = None) -> int | None:
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", (dob or "").strip())
    if not m:
        return None
    try:
        b = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    w = when or date.today()
    return w.year - b.year - ((w.month, w.day) < (b.month, b.day))


# ── Rules ────────────────────────────────────────────────────────────────────

@dataclass
class Rule:
    names: tuple[str, ...]
    units: str                   # normalized; '' = any
    op: str
    threshold: float
    relative: str                # '' | 'uln' | 'lln' (threshold is a multiple of the lab's limit)
    level: str
    plan: str
    sex: str = ""                # '' | 'M' | 'F'
    min_age: int | None = None
    max_age: int | None = None
    why: str = ""


@dataclass
class TextRule:
    pattern: re.Pattern
    level: str
    plan: str
    why: str = ""
    negation: bool = True        # ignore matches negated in the same sentence ("No pneumothorax")


# Negation cues looked for between the start of the sentence/clause and the match.
_NEGATION = re.compile(r"\b(no|not|without|negative for|free of|absence of|resolved|rule out|r/o|ruled out)\b", re.I)


# Cues that negate a finding when they follow it ("Pneumothorax has resolved", "... is not seen").
_POST_NEGATION = re.compile(r"^\W*(?:\w+\W+){0,3}?(has |have |is |are |was |were )?(resolved|not (seen|identified|present|demonstrated)|absent|excluded|ruled out)\b", re.I)


def negated(text: str, start: int, end: int | None = None) -> bool:
    """True when the same sentence negates the match: just before it, or right after it."""
    window = text[max(0, start - 80):start]
    clause = re.split(r"[.;:\n]|\bbut\b|\bhowever\b", window)[-1]
    if _NEGATION.search(clause):
        return True
    if end is not None:
        after = re.split(r"[.;:\n]", text[end:end + 60])[0]
        return bool(_POST_NEGATION.search(after))
    return False


@dataclass
class Hit:
    level: str
    plan: str
    evidence: str                # e.g. 'Potassium 6.2 mmol/L (rule: >= 6.0)'
    why: str = ""
    order: int = field(default=0)


class RulesError(ValueError):
    pass


_WHEN = re.compile(rf"^\s*(<=|>=|<|>)\s*({_NUM})\s*(?:x\s*(ULN|LLN))?\s*$", re.I)


def parse_rules(raw: dict) -> tuple[list[Rule], list[TextRule]]:
    rules, text_rules = [], []
    for i, r in enumerate(raw.get("rule", []) or [], 1):
        where = f"rule {i} ({r.get('names')})"
        names = r.get("names")
        if isinstance(names, str):
            names = [names]
        if not names:
            raise RulesError(f"{where}: names is required")
        m = _WHEN.match(str(r.get("when", "")))
        if not m:
            raise RulesError(f'{where}: when must look like ">= 6.0" or ">= 3 x ULN"')
        level = r.get("level")
        if level not in LEVELS:
            raise RulesError(f"{where}: level must be one of {', '.join(LEVELS)}")
        sex = str(r.get("sex", "")).upper()
        if sex not in ("", "M", "F"):
            raise RulesError(f'{where}: sex must be "M" or "F"')
        if not str(r.get("plan", "")).strip():
            raise RulesError(f"{where}: plan is required")
        rules.append(Rule(tuple(norm_name(n) for n in names), norm_units(r.get("units", "")), m.group(1),
                          float(m.group(2)), (m.group(3) or "").lower(), level, str(r["plan"]).strip(),
                          sex, r.get("min_age"), r.get("max_age"), str(r.get("why", "")).strip()))
    for i, r in enumerate(raw.get("text_rule", []) or [], 1):
        try:
            pat = re.compile(str(r["pattern"]), re.I)
        except (KeyError, re.error) as exc:
            raise RulesError(f"text_rule {i}: bad pattern ({exc})")
        if r.get("level") not in LEVELS or not str(r.get("plan", "")).strip():
            raise RulesError(f"text_rule {i}: level and plan are required")
        text_rules.append(TextRule(pat, r["level"], str(r["plan"]).strip(), str(r.get("why", "")).strip(),
                                   bool(r.get("negation", True))))
    return rules, text_rules


_cache: dict = {}


def load_rules(path: Path = RULES_PATH) -> tuple[list[Rule], list[TextRule]]:
    """Read lab_rules.toml, re-reading only when the file changes."""
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return [], []
    if _cache.get("mtime") != mtime or _cache.get("path") != path:
        with open(path, "rb") as fh:
            _cache.update(path=path, mtime=mtime, rules=parse_rules(tomllib.load(fh)))
    return _cache["rules"]


def _compare(v: float, op: str, t: float) -> bool:
    return {"<": v < t, "<=": v <= t, ">": v > t, ">=": v >= t}[op]


def evaluate(results: list[Result], text: str, sex: str, age: int | None,
             rules: list[Rule], text_rules: list[TextRule]) -> list[Hit]:
    """All rule hits, most severe first; at most one hit (the most severe) per test."""
    sex = (sex or "").upper()[:1]
    best: dict[str, Hit] = {}
    for order, rule in enumerate(rules):
        if rule.sex and rule.sex != sex:
            continue
        if rule.min_age is not None and (age is None or age < rule.min_age):
            continue
        if rule.max_age is not None and (age is None or age > rule.max_age):
            continue
        for r in results:
            if r.value is None or r.key not in rule.names:
                continue
            if rule.units and norm_units(r.units) != rule.units:
                continue                       # different units: the threshold would be wrong
            # A '<0.5'-style result is only usable when the bound proves the rule.
            if r.qualifier == "<" and rule.op in (">", ">="):
                continue
            if r.qualifier == ">" and rule.op in ("<", "<="):
                continue
            threshold = rule.threshold
            if rule.relative == "uln":
                if r.high is None:
                    continue
                threshold = rule.threshold * r.high
            elif rule.relative == "lln":
                if r.low is None:
                    continue
                threshold = rule.threshold * r.low
            if not _compare(r.value, rule.op, threshold):
                continue
            rel = f" {rule.threshold:g} x {'ULN' if rule.relative == 'uln' else 'LLN'} = {threshold:g}" if rule.relative else f" {rule.threshold:g}"
            hit = Hit(rule.level, rule.plan, f"{r.name} {r.raw} {r.units} (rule: {rule.op}{rel})".replace("  ", " "),
                      rule.why, order)
            cur = best.get(r.key)
            if cur is None or LEVELS.index(hit.level) > LEVELS.index(cur.level):
                best[r.key] = hit
    hits = list(best.values())
    for order, tr in enumerate(text_rules):
        m = next((m for m in tr.pattern.finditer(text or "") if not (tr.negation and negated(text, m.start(), m.end()))), None)
        if m:
            snippet = " ".join((text[max(0, m.start() - 40): m.end() + 40]).split())
            hits.append(Hit(tr.level, tr.plan, f'report says: "…{snippet}…"', tr.why, 1000 + order))
    hits.sort(key=lambda h: (-LEVELS.index(h.level), h.order))
    return hits


def deterministic_summary(results: list[Result], limit: int = 6) -> str:
    """Out-of-range values in plain form, e.g. 'Ferritin 12 ug/L (low; ref 30-400)'."""
    out = []
    for r in results:
        if r.status in ("low", "high"):
            rng = (f"{r.low:g}-{r.high:g}" if r.low is not None and r.high is not None
                   else f"<{r.high:g}" if r.high is not None else f">{r.low:g}")
            out.append(f"{r.name} {r.raw} {r.units} ({r.status}; ref {rng})".replace("  ", " "))
    if not out:
        return "All numeric results within the lab's reference ranges" if results else ""
    more = f" (+{len(out) - limit} more)" if len(out) > limit else ""
    return "; ".join(out[:limit]) + more
