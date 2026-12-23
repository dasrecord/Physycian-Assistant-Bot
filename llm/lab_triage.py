"""
llm/lab_triage.py
Sorts inbox results into "needs follow-up" and "no follow-up" with the local
Ollama model, then applies fixed safety rules the model cannot override.

The physician still approves every acknowledgement; this only proposes.
"""

import json
import logging
import re

from datetime import date

import requests

from config import OLLAMA_MODEL, OLLAMA_URL
from llm.soap_generator import NUM_CTX
from llm.lab_rules import LEVELS, age_on, deterministic_summary, evaluate, load_rules, parse_rows

log = logging.getLogger(__name__)

SYSTEM = """You are an experienced family physician in British Columbia, Canada, clearing your results inbox.
For ONE result decide whether you must act (call the patient, repeat or order a test, change treatment,
refer) or can simply acknowledge it, and write the concrete next step.

How to think:
- Values, ranges and LOW/HIGH labels in the table were read by software from the lab report: trust them.
  Use only what is given. Never invent values, history, medications or diagnoses.
- Weigh age and sex. Mild deviations common in healthy people (e.g. slightly high MCHC, slightly low
  lymphocytes, borderline bilirubin) usually need no action on their own.
- Look for patterns across values (e.g. low Hb + low MCV + low ferritin = iron deficiency anemia;
  high ALT + high ALP; low Na + low osmolality) and name the likely explanation when clear.
- "Physician rules" are the physician's own thresholds that this result triggered. Your plan MUST cover
  them; you may add to them, never contradict or downgrade them.
- Imaging/pathology reports: act on any recommendation the reporting doctor makes.
- If unsure, choose follow_up.

Reply with JSON only, keys in this order:
{"summary": "<= 25 words: the key abnormal finding(s) with their values exactly as given, or 'All normal'",
 "reasoning": "<= 30 words: why this does or does not need action",
 "action": "acknowledge" or "follow_up",
 "urgency": "routine" | "soon" | "urgent",
 "call_patient": true or false,
 "next_steps": "one line, specific: tests with timing, treatment change, referral, e.g. 'Start ferrous fumarate 300 mg daily; repeat CBC and ferritin in 3 months; celiac serology' (or 'None' if acknowledge)"}"""

# Critical/panic wording anywhere in the report text.
CRITICAL_RE = re.compile(
    r"\bcritical\b|\bpanic\b|\balert value\b|\bcalled to\b|\bphoned to\b|\bnotified\b.{0,40}\b(dr|physician)\b",
    re.I,
)
# HH / LL critical flags: case-sensitive, and only on rows OSCAR itself flags
# (free text such as OCR'd "all inquiries" must not match).
CRITICAL_FLAG_RE = re.compile(r"(?<!\w)(HH|LL)(?!\w)")


def critical_trigger(item: dict) -> str:
    """The line that makes a result urgent ('' if none), shown to the physician."""
    for line in item.get("flagged") or []:
        if CRITICAL_FLAG_RE.search(line) or CRITICAL_RE.search(line):
            return line.strip()[:200]
    for line in (item.get("text") or "").splitlines():
        if CRITICAL_RE.search(line):
            return line.strip()[:200]
    if re.search(r"\b(stat|urgent|critical)\b", item.get("priority") or "", re.I):
        return f"Order priority: {item['priority']}"
    return ""

_ACK_PLAN_RE = re.compile(r"\backnowledge\b|\bno (further )?(action|follow)", re.I)

_EMPTY = {"needs_followup": True, "urgency": "routine", "summary": "", "plan": ""}


def _test_date(item: dict) -> date | None:
    """The collection/report date if it starts with YYYY-MM-DD (OSCAR's format), else None (age uses today)."""
    m = re.match(r"\s*(\d{4})-(\d{1,2})-(\d{1,2})", item.get("date") or "")
    try:
        return date(*map(int, m.groups())) if m else None
    except ValueError:
        return None


def analyze(item: dict) -> dict:
    """Software reading of the result: parsed values, age, and the physician's rule hits. Cached on the item."""
    if "_analysis" in item:
        return item["_analysis"]
    results, comments = parse_rows(item.get("rows") or [])
    age = age_on(item.get("dob") or "", _test_date(item))
    try:
        rules, text_rules = load_rules()
    except Exception as exc:                      # a broken rules file must not stop triage
        log.warning("lab_rules.toml could not be read: %s", exc)
        rules, text_rules = [], []
    rule_text = item.get("text") or ""
    hits = evaluate(results, rule_text, item.get("sex") or "", age, rules, text_rules)
    item["_analysis"] = {"results": results, "comments": comments, "age": age, "hits": hits}
    return item["_analysis"]


def _prompt(item: dict) -> str:
    a = analyze(item)
    sex = {"M": "male", "F": "female"}.get((item.get("sex") or "").upper()[:1], "sex unknown")
    lines = [
        f"Patient: {a['age']}-year-old {sex}" if a["age"] is not None else f"Patient: age unknown, {sex}",
        f"Result type: {'lab report' if item.get('kind') == 'lab' else 'document'}; "
        f"{item.get('discipline') or item.get('doc_type') or ''} {item.get('description') or ''}".strip(),
        f"Date of test: {item.get('date') or 'unknown'}; order priority: {item.get('priority') or 'routine'}",
    ]
    if a["results"]:
        lines.append("Results (read by software):\n" + "\n".join(f"- {r.line()}" for r in a["results"][:80]))
        if a["comments"]:
            lines.append("Lab comments:\n" + "\n".join(f"- {c}" for c in a["comments"][:15])[:2500])
    else:
        lines.append("Report text:\n" + (item.get("text") or "")[:6000])
    if a["hits"]:
        lines.append("Physician rules triggered (your plan must cover these):\n" +
                     "\n".join(f"- {h.level.upper()}: {h.evidence} -> {h.plan}" for h in a["hits"][:8]))
    return "\n".join(lines)


def ask_model(item: dict, model: str = OLLAMA_MODEL, timeout: int = 180) -> dict | None:
    """The model's opinion as a dict, or None if it could not be obtained or parsed."""
    try:
        resp = requests.post(
            f"{OLLAMA_URL}/api/generate",
            json={
                "model": model, "system": SYSTEM, "prompt": _prompt(item), "stream": False, "keep_alive": -1,
                # Bounded context and output keep each result to a few seconds on the shared local model.
                "format": "json", "options": {"temperature": 0, "num_ctx": NUM_CTX, "num_predict": 320},
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        data = json.loads(resp.json().get("response") or "{}")
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        log.warning("Lab triage model call failed", exc_info=True)
        return None
    action = str(data.get("action") or "").strip().lower().replace("-", "_").replace(" ", "_") if isinstance(data, dict) else ""
    if action not in {"acknowledge", "follow_up"}:
        return None
    steps = " ".join(str(data.get("next_steps") or data.get("plan") or "").split())[:220]
    if steps.lower().rstrip(".") in ("none", "n/a", "no action", ""):
        steps = ""
    call = data.get("call_patient") is True
    if action == "follow_up":
        plan = (f"Call: {steps}" if call and steps and not steps.lower().startswith("call") else steps)
    else:
        plan = "Acknowledge, no action"
    return {
        "needs_followup": action == "follow_up",
        "urgency": data.get("urgency") if data.get("urgency") in {"routine", "soon", "urgent"} else "routine",
        "summary": " ".join(str(data.get("summary") or "").split())[:240],
        "reasoning": " ".join(str(data.get("reasoning") or "").split())[:240],
        "plan": plan[:240],
    }


_NUM_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")


def unsupported_numbers(summary: str, item: dict) -> list[str]:
    """Numbers the model quoted that appear nowhere in the report (likely invented)."""
    a = analyze(item)
    source = " ".join([item.get("text") or "", " ".join(" ".join(r) for r in (item.get("rows") or [])),
                       str(a["age"] or "")])
    have = {float(x) for x in _NUM_RE.findall(source)}
    bad = []
    for x in _NUM_RE.findall(summary or ""):
        if float(x) not in have:
            bad.append(x)
    return bad


def apply_guardrails(item: dict, opinion: dict | None) -> dict:
    """
    Final decision. Returns needs_followup, urgency, summary, plan, reasons and
    ack_default (whether "acknowledge" starts ticked in the UI).
    """
    out = dict(_EMPTY if opinion is None else opinion)
    reasons = []
    text = item.get("text") or ""
    flagged = item.get("flagged") or []
    a = analyze(item)
    hits = a["hits"]
    abnormal = bool(item.get("abnormal") or flagged or any(r.status in ("low", "high") for r in a["results"]))
    if opinion is not None:
        bad = unsupported_numbers(out.get("summary", ""), item)
        if bad:
            reasons.append(f"assistant quoted value(s) not in the report ({', '.join(bad[:3])})")
            out["needs_followup"] = True
            out["summary"] = deterministic_summary(a["results"]) or "Check the report: the assistant's summary was unreliable"
    if not out.get("summary") and a["results"]:
        out["summary"] = deterministic_summary(a["results"])

    if opinion is None:
        reasons.append("assistant could not triage")
        out.update(needs_followup=True, plan=out["plan"] or "Open in OSCAR and review manually")
    if not text.strip():
        reasons.append("result text could not be read")
        out.update(needs_followup=True, summary=out["summary"] or "Result text not readable by the assistant",
                   plan="Open in OSCAR and review manually")
    model_cleared = opinion is not None and not opinion["needs_followup"]
    model_urgency = out.get("urgency") or "routine"
    if hits:
        top = hits[0]
        reasons.append("matches your lab rules")
        out["needs_followup"] = True
        if LEVELS.index(top.level) > LEVELS.index(model_urgency):
            out["urgency"] = top.level
        # Your rule's plan leads whenever the assistant cleared it, was vaguer, or rated it less urgent.
        if model_cleared or not out["plan"] or _ACK_PLAN_RE.search(out["plan"]) or LEVELS.index(top.level) > LEVELS.index(model_urgency):
            extra = [h.plan for h in hits[1:3] if h.level == top.level and h.plan != top.plan]
            out["plan"] = "; ".join([top.plan] + extra)
    out["rule_hits"] = [{"level": h.level, "evidence": h.evidence, "plan": h.plan} for h in hits[:6]]
    if opinion is not None and opinion["needs_followup"] and _ACK_PLAN_RE.search(out["plan"]):
        reasons.append("assistant was unsure")
        out["plan"] = "Review in OSCAR and decide on follow-up"
    forced_plan = ""
    if not item.get("can_acknowledge"):
        reasons.append("not linked to a chart in OSCAR" if not item.get("demographic_no") else "cannot be acknowledged here")
        out["needs_followup"] = True
        forced_plan = "Link/file it to the right chart in OSCAR, then review"
    if item.get("name_mismatch"):
        reasons.append("inbox name differs from chart: check it is filed to the right patient")
        out["needs_followup"] = True
        forced_plan = "Confirm the result belongs to this chart before acting"
    trigger = critical_trigger(item)
    if not trigger and hits and hits[0].level == "urgent":
        trigger = hits[0].evidence
    out["trigger"] = trigger
    if trigger:
        reasons.append("STAT priority" if trigger.startswith("Order priority:") else "critical wording, flag or urgent rule")
        out.update(needs_followup=True, urgency="urgent")
        if not (hits and hits[0].level == "urgent"):
            forced_plan = "Urgent: review now and contact the patient today"
    if forced_plan and (model_cleared or not out["plan"] or _ACK_PLAN_RE.search(out["plan"])):
        out["plan"] = forced_plan

    out["abnormal"] = abnormal
    out["reasons"] = reasons
    # Pre-tick only results the model cleared, that are not flagged abnormal, with nothing above overriding it.
    out["ack_default"] = not out["needs_followup"] and not abnormal and not reasons
    if not out["needs_followup"] and not out["plan"]:
        out["plan"] = "Acknowledge, no action"
    return out


def triage(item: dict, model: str = OLLAMA_MODEL) -> dict:
    try:
        opinion = ask_model(item, model) if (item.get("text") or "").strip() else None
        return apply_guardrails(item, opinion)
    finally:
        item.pop("_analysis", None)     # parsed objects stay out of the saved scan
