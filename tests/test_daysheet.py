import unittest
from emr import daysheet as d

NOTE = """2026-11-16 13:54
PATIENT PROFILE
``````
Pharmacy: Pillway FAX: +16046304949
CHIEF COMPLAINT
``````
Acne
HPI
``````
Burning with urination
MEDICATIONS
``````
Current medications: no medications.
"""


class DaySheetTests(unittest.TestCase):
    def test_parse(self):
        p = d.parse_note(NOTE)
        self.assertEqual(p["pharmacy"]["fax"], "6046304949")
        self.assertEqual(p["chief_complaint"], "Acne")
        self.assertIn("no medications", p["medications"])

    def test_plan_workup(self):
        plan = d.preliminary_plan(d.parse_note(NOTE))
        self.assertTrue(any("urine" in w["item"].lower() for w in plan["workup"]))
        self.assertTrue(plan["needs_review"])

    def test_find_prepopulated(self):
        self.assertEqual(d.find_prepopulated([{"text": "x"}, {"text": NOTE}]), NOTE)


if __name__ == "__main__":
    unittest.main()
