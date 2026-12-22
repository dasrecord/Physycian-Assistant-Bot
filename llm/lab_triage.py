"""
llm/lab_triage.py
Sorts inbox results into "needs follow-up" and "no follow-up" with the local
Ollama model, then applies fixed safety rules the model cannot override.

The physician still approves every acknowledgement; this only proposes.
"""

import json
import logging
import re

import requests

from config import OLLAMA_MODEL, OLLAMA_URL

log = logging.getLogger(__name__)

SYSTEM = """You help a family physician in British Columbia, Canada clear their results inbox.
For ONE result decide whether the physician must act (call the patient, repeat or order a test,
change treatment, refer) or can simply acknowledge it.

Rules:
- Use only what the report says. Never invent values, history or diagnoses.
- Mild, clinically insignificant deviations (e.g. slightly out-of-range values commonly seen in
  healthy people) do not need follow-up. Normal results do not need follow-up.
- New significant abnormalities, worsening trends, results the report itself recommends acting on,
  imaging findings needing further work-up, and anything critical DO need follow-up.
- If you cannot tell, say follow-up is needed.

Reply with JSON only, keys in this order:
{"summary": "<= 25 words: the key finding(s) with values",
 "plan": "one line: the specific action, e.g. 'Call: start iron, repeat CBC and ferritin in 3 months', or 'Acknowledge, no action'",
 "action": "acknowledge" or "follow_up"  (must agree with the plan),
 "urgency": "routine" | "soon" | "urgent"}"""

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


def _prompt(item: dict) -> str:
    lines = [
        f"Result type: {'lab report' if item.get('kind') == 'lab' else 'document'}",
        f"Discipline / document type: {item.get('discipline') or item.get('doc_type') or 'unknown'}",
        f"Description: {item.get('description') or ''}",
        f"Date of test: {item.get('date') or 'unknown'}",
        f"Order priority: {item.get('priority') or 'routine'}",
        f"Patient sex: {item.get('sex') or 'unknown'}, date of birth: {item.get('dob') or 'unknown'}",
    ]
    if item.get("flagged"):
        lines.append("Lines OSCAR flags as abnormal:\n" + "\n".join(f"- {f}" for f in item["flagged"][:25]))
    lines.append("Report text:\n" + (item.get("text") or "")[:7000])
    return "\n".join(lines)


def ask_model(item: dict, model: str = OLLAMA_MODEL, timeout: int = 180) -> dict | None:
    """The model's opinion as a dict, or None if it could not be obtained or parsed."""
    try:
        resp = requests.post(
            f"{OLLAMA_URL}/api/generate",
            json={
                "model": model, "system": SYSTEM, "prompt": _prompt(item), "stream": False,
                "format": "json", "options": {"temperature": 0, "num_ctx": 8192},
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
    return {
        "needs_followup": action == "follow_up",
        "urgency": data.get("urgency") if data.get("urgency") in {"routine", "soon", "urgent"} else "routine",
        "summary": " ".join(str(data.get("summary") or "").split())[:240],
        "plan": " ".join(str(data.get("plan") or "").split())[:200],
    }


def apply_guardrails(item: dict, opinion: dict | None) -> dict:
    """
    Final decision. Returns needs_followup, urgency, summary, plan, reasons and
    ack_default (whether "acknowledge" starts ticked in the UI).
    """
    out = dict(_EMPTY if opinion is None else opinion)
    reasons = []
    text = item.get("text") or ""
    flagged = item.get("flagged") or []
    abnormal = bool(item.get("abnormal") or flagged)

    if opinion is None:
        reasons.append("assistant could not triage")
        out.update(needs_followup=True, plan=out["plan"] or "Open in OSCAR and review manually")
    if not text.strip():
        reasons.append("result text could not be read")
        out.update(needs_followup=True, summary=out["summary"] or "Result text not readable by the assistant",
                   plan="Open in OSCAR and review manually")
    model_cleared = opinion is not None and not opinion["needs_followup"]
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
    out["trigger"] = trigger
    if trigger:
        reasons.append("STAT priority" if trigger.startswith("Order priority:") else "critical wording or flag")
        out.update(needs_followup=True, urgency="urgent")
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
    opinion = ask_model(item, model) if (item.get("text") or "").strip() else None
    return apply_guardrails(item, opinion)
