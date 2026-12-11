import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from emr import rx_resolver


def _entry(name, sig, qty, days, indications, keywords=(), favourite=False, prn=False):
    return {
        "source": "favourite" if favourite else "catalogue",
        "in_favourites": favourite,
        "verified_in_oscar": True,
        "oscar": {"drug_search_name": name, "sig": sig, "quantity": qty, "repeats": 0,
                  "duration": days, "prn": prn},
        "indications": [{"indication": i, "icd9": "000"} for i in indications],
        "keywords": list(keywords),
        "pharmacist_note": "note",
        "review_notes": [],
    }


ENTRIES = [
    _entry("DOXYCYCLINE 100 MG CAPSULE", "1 CAP PO BID x 7 DAYS", 14, 7, ["chlamydia"], ["sti"]),
    _entry("DOXYCYCLINE 100 MG CAPSULE", "1 CAP PO BID x 14 DAYS", 28, 14, ["pelvic inflammatory disease"]),
    _entry("AMOXICILLIN 500 MG CAPSULE", "1 CAP PO TID x 10 DAYS", 30, 10, ["strep pharyngitis"]),
]


class ResolverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(rx_resolver, "HISTORY_PATH", Path(tmp.name) / "h.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_resolves_by_context(self):
        note = {"subjective": "STI symptoms", "assessment": "Chlamydia", "plan": "Doxycycline 100 mg BID x 7 days"}
        out = rx_resolver.suggest(note, ENTRIES)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["status"], "resolved")
        self.assertIn("x 7 DAYS", out[0]["candidates"][0]["key"])

    def test_ambiguous_without_context(self):
        out = rx_resolver.suggest({"plan": "Start doxycycline"}, ENTRIES)
        self.assertEqual(out[0]["status"], "ambiguous")

    def test_unknown_drug_is_ignored(self):
        self.assertEqual(rx_resolver.suggest({"plan": "Order bloodwork and swabs"}, ENTRIES), [])

    def test_history_breaks_tie(self):
        entry = ENTRIES[1]
        for _ in range(3):
            rx_resolver.record_choice("pelvic inflammatory disease", entry)
        out = rx_resolver.suggest({"assessment": "pelvic inflammatory disease", "plan": "doxycycline"}, ENTRIES)
        self.assertIn("14 DAYS", out[0]["candidates"][0]["key"])

    def test_history_stores_words_not_text(self):
        rx_resolver.record_choice("John Smith 1990-01-01 chlamydia", ENTRIES[0])
        stored = rx_resolver.HISTORY_PATH.read_text()
        self.assertNotIn("smith", stored.lower())
        self.assertIn("chlamydia", stored)

    def test_to_item_derives_duration_with_warning(self):
        item = rx_resolver.to_item(_entry("X 5 MG TABLET", "1 TAB PO BID", 14, None, ["a"]))
        self.assertEqual(item["instructions"], "1 TAB PO BID x 7 days")
        self.assertTrue(item["warnings"])

    def test_to_item_keeps_explicit_duration(self):
        item = rx_resolver.to_item(ENTRIES[0])
        self.assertEqual(item["instructions"], "1 CAP PO BID x 7 DAYS")
        self.assertEqual(item["quantity"], 14)
        self.assertEqual(item["pharmacist_note"], "note")

    def test_real_map_loads_and_has_exact_names(self):
        entries = rx_resolver.load_map()
        self.assertGreater(len(entries), 150)
        for e in entries:
            self.assertTrue(e["oscar"]["drug_search_name"])


if __name__ == "__main__":
    unittest.main()
