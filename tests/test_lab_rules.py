"""Synthetic (made-up) reports with the expected decisions. No real patient data."""
import unittest

from llm.lab_rules import RULES_PATH, evaluate, load_rules, parse_range, parse_rows, parse_value
from llm.lab_triage import apply_guardrails, unsupported_numbers

RULES, TEXT_RULES = load_rules(RULES_PATH)


def row(name, result, rng, units, abn="N"):
    return [f"{name} info", result, abn, rng, units, "2026-12-20 08:00:00", "F", ""]


def lab(rows, sex="F", dob="1970-06-01", text=""):
    return {"kind": "lab", "rows": rows, "sex": sex, "dob": dob, "date": "2026-12-20 08:00:00",
            "text": text or "\n".join(" ".join(r) for r in rows), "flagged": [], "can_acknowledge": True,
            "demographic_no": "1", "priority": ""}


def hits_for(item):
    results, _ = parse_rows(item["rows"])
    from llm.lab_rules import age_on
    return evaluate(results, item["text"], item["sex"], age_on(item["dob"]), RULES, TEXT_RULES)


def model(action="acknowledge", summary="All normal", plan="Acknowledge, no action", urgency="routine"):
    return {"needs_followup": action == "follow_up", "urgency": urgency, "summary": summary, "plan": plan}


class ParsingTests(unittest.TestCase):
    def test_values_and_ranges(self):
        self.assertEqual(parse_value("5.2"), (5.2, ""))
        self.assertEqual(parse_value("<0.5"), (0.5, "<"))
        self.assertIsNone(parse_value("Negative"))
        self.assertEqual(parse_range("3.5-5.0"), (3.5, 5.0))
        self.assertEqual(parse_range("<=5"), (None, 5.0))
        self.assertEqual(parse_range(">=60"), (60.0, None))

    def test_status_computed_by_software(self):
        results, comments = parse_rows([row("Potassium", "5.6", "3.5-5.0", "mmol/L"),
                                        row("CRP", "<3", "<8", "mg/L"),
                                        ["Comment: sample slightly hemolysed.", "", ""]])
        self.assertEqual([r.status for r in results], ["high", "normal"])
        self.assertEqual(comments, ["Comment: sample slightly hemolysed."])

    def test_shipped_rules_file_loads(self):
        self.assertGreater(len(RULES), 30)
        self.assertGreater(len(TEXT_RULES), 4)


class RuleTests(unittest.TestCase):
    def top(self, item):
        h = hits_for(item)
        return (h[0].level, h[0].plan) if h else None

    def test_potassium_levels(self):
        self.assertEqual(self.top(lab([row("Potassium", "6.2", "3.5-5.0", "mmol/L", "H")]))[0], "urgent")
        self.assertEqual(self.top(lab([row("Potassium", "5.6", "3.5-5.0", "mmol/L", "H")]))[0], "soon")
        self.assertIsNone(self.top(lab([row("Potassium", "5.1", "3.5-5.0", "mmol/L", "H")])))

    def test_units_must_match(self):
        self.assertIsNone(self.top(lab([row("Hemoglobin", "9.5", "12-16", "g/dL")])))

    def test_ferritin_by_sex_and_age(self):
        man = self.top(lab([row("Ferritin", "12", "30-400", "ug/L", "L")], sex="M"))
        young_woman = self.top(lab([row("Ferritin", "12", "15-200", "ug/L", "L")], sex="F", dob="1995-01-01"))
        older_woman = self.top(lab([row("Ferritin", "12", "15-200", "ug/L", "L")], sex="F", dob="1960-01-01"))
        self.assertIn("GI", man[1])
        self.assertNotIn("investigate GI", young_woman[1])
        self.assertIn("GI", older_woman[1])

    def test_multiple_of_uln(self):
        self.assertEqual(self.top(lab([row("Alanine Aminotransferase", "95", "<40", "U/L", "H")]))[0], "routine")
        self.assertEqual(self.top(lab([row("Alanine Aminotransferase", "250", "<40", "U/L", "H")]))[0], "soon")
        self.assertIsNone(self.top(lab([row("Alanine Aminotransferase", "60", "<40", "U/L", "H")])))

    def test_less_than_results(self):
        self.assertEqual(self.top(lab([row("Hep B Surface antibody (HBsAb)", "<2", ">=10", "IU/L", "L")]))[0], "routine")
        self.assertIsNone(self.top(lab([row("Troponin", "<5", "<14", "ng/L")])))

    def test_most_severe_per_test_and_order(self):
        h = hits_for(lab([row("Hemoglobin A1c", "6.7", "4.0-6.0", "%", "H"), row("TSH", "0.05", "0.4-4.0", "mU/L", "L")]))
        self.assertEqual(h[0].level, "soon")                       # TSH <0.1 ranks first
        self.assertIn("Diabetes range", h[1].plan)               # 6.5 rule beats the 6.0 rule

    def test_report_wording(self):
        neg = lab([], text="IMPRESSION: No evidence of malignancy. Benign appearing cyst.")
        pos = lab([], text="IMPRESSION: Spiculated mass, suspicious for malignancy. BI-RADS 4.")
        rec = lab([], text="Small thyroid nodule. Recommend follow-up ultrasound in 12 months.")
        self.assertEqual(hits_for(neg), [])
        self.assertEqual(hits_for(pos)[0].level, "soon")
        self.assertEqual(hits_for(rec)[0].plan, "Act on the report's recommendation")

    def test_negated_findings_ignored(self):
        for t in ("Lungs clear. No pleural effusion or pneumothorax.", "Negative for pulmonary embolism.",
                  "No acute intracranial hemorrhage.", "Pneumothorax has resolved"):
            self.assertEqual(hits_for(lab([], text=t)), [], t)
        self.assertEqual(hits_for(lab([], text="Small left apical pneumothorax."))[0].level, "urgent")
        self.assertEqual(hits_for(lab([], text="No effusion. Small right pneumothorax."))[0].level, "urgent")


class GuardrailTests(unittest.TestCase):
    def test_rule_overrides_model_clearing(self):
        item = lab([row("Potassium", "6.4", "3.5-5.0", "mmol/L", "HH")])
        out = apply_guardrails(item, model())
        self.assertTrue(out["needs_followup"])
        self.assertEqual(out["urgency"], "urgent")
        self.assertIn("repeat K+", out["plan"])
        self.assertIn("Potassium 6.4", out["trigger"])
        self.assertFalse(out["ack_default"])

    def test_model_plan_kept_when_it_already_covers_level(self):
        item = lab([row("Ferritin", "9", "15-200", "ug/L", "L")], dob="1995-01-01")
        out = apply_guardrails(item, model("follow_up", "Ferritin 9 low", "Call: start iron; repeat in 3 months", "routine"))
        self.assertEqual(out["plan"], "Call: start iron; repeat in 3 months")
        self.assertEqual(out["rule_hits"][0]["level"], "routine")

    def test_invented_value_is_caught(self):
        item = lab([row("Sodium", "131", "135-145", "mmol/L", "L")])
        self.assertEqual(unsupported_numbers("Sodium 128 low", item), ["128"])
        out = apply_guardrails(item, model("acknowledge", "Sodium 128 low"))
        self.assertTrue(out["needs_followup"])
        self.assertIn("Sodium 131", out["summary"])
        self.assertTrue(any("not in the report" in r for r in out["reasons"]))

    def test_all_normal_is_preticked(self):
        item = lab([row("Sodium", "140", "135-145", "mmol/L"), row("Potassium", "4.2", "3.5-5.0", "mmol/L")])
        out = apply_guardrails(item, model())
        self.assertTrue(out["ack_default"])
        self.assertEqual(out["rule_hits"], [])

    def test_mild_abnormal_cleared_by_model_is_not_preticked(self):
        item = lab([row("MCHC", "362", "320-360", "g/L", "H")])
        out = apply_guardrails(item, model())
        self.assertFalse(out["needs_followup"])
        self.assertFalse(out["ack_default"])       # you still tick it yourself


if __name__ == "__main__":
    unittest.main()
