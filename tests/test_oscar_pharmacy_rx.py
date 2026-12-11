import unittest
from unittest.mock import MagicMock, patch

from selenium.common.exceptions import NoSuchWindowException
from emr.oscar import OscarEMR, parse_pharmacy


class ParsePharmacyTests(unittest.TestCase):
    def test_parses_pasted_patient_profile(self):
        text = "### **Patient Profile**\n**Pharmacy**: SAFEWAY PHARMACY #4920 **FAX:** +16045893717\n\n- Height"
        self.assertEqual(
            parse_pharmacy(text),
            {"name": "SAFEWAY PHARMACY #4920", "fax": "6045893717"},
        )

    def test_returns_none_without_valid_fax(self):
        self.assertIsNone(parse_pharmacy("**Pharmacy**: SAFEWAY **FAX:** 12345"))
        self.assertIsNone(parse_pharmacy("no pharmacy here"))


class InputValidationTests(unittest.TestCase):
    def test_pharmacy_rejects_bad_demographic_and_fax(self):
        emr = OscarEMR()
        self.assertFalse(emr.set_preferred_pharmacy("abc", "X", "6045893717")["success"])
        self.assertFalse(emr.set_preferred_pharmacy("1", "X", "123")["success"])

    def test_prefill_rejects_invalid_items_before_touching_browser(self):
        emr = OscarEMR()
        base = {"drug": "D", "instructions": "Take 1 tab po bid x 7 days", "quantity": 14, "repeats": 0}
        self.assertFalse(emr.prefill_prescription("1", [])["success"])
        self.assertFalse(emr.prefill_prescription("1", [{**base, "quantity": 0}])["success"])
        self.assertFalse(emr.prefill_prescription("1", [{**base, "repeats": 99}])["success"])
        self.assertFalse(emr.prefill_prescription("1", [{**base, "instructions": ""}])["success"])


class PhnLookupTests(unittest.TestCase):
    def setUp(self):
        self.emr = OscarEMR()
        self.driver = MagicMock()
        self.emr._driver = self.driver
        self.driver.current_url = "https://example.test/oscar/demographic/demographiccontrol.jsp"
        self.driver.execute_script.side_effect = [
            "complete",
            [["demographiccontrol.jsp?demographic_no=199396", "", ""],
             ["", "openPatient('demographicNo=199396')", ""]],
            {"hin": "5555555555", "last": "TEST", "first": "TEST"},
        ]
        self.setup = patch.object(self.emr, "_setup_driver")
        self.login = patch.object(self.emr, "_login")
        self.config = patch.multiple("emr.oscar", OSCAR_URL="https://example.test/oscar", OSCAR_USERNAME="test")
        self.setup.start()
        self.login.start()
        self.config.start()
        self.addCleanup(self.setup.stop)
        self.addCleanup(self.login.stop)
        self.addCleanup(self.config.stop)

    def test_reads_search_results_in_one_browser_call_and_verifies_master_phn(self):
        result = self.emr.find_demographic_by_phn("5555555555", "TEST TEST")
        self.assertTrue(result["success"])
        self.assertEqual(result["demographic_no"], "199396")
        self.assertEqual(self.driver.execute_script.call_count, 3)
        self.assertEqual(self.driver.find_elements.call_count, 1)

    def test_duplicate_search_results_refuse_to_open_chart(self):
        self.driver.execute_script.side_effect = [
            "complete",
            [["?demographic_no=1", "", ""], ["?demographic_no=2", "", ""]],
        ]
        result = self.emr.find_demographic_by_phn("5555555555")
        self.assertFalse(result["success"])
        self.assertIn("2 charts", result["error"])
        self.assertEqual(self.driver.get.call_count, 1)

    def test_closed_window_returns_actionable_error(self):
        self.driver.execute_script.side_effect = NoSuchWindowException("closed")
        with self.assertLogs("emr.oscar", level="ERROR"):
            result = self.emr.find_demographic_by_phn("5555555555")
        self.assertFalse(result["success"])
        self.assertIn("window closed", result["error"])

    def test_master_phn_mismatch_is_rejected(self):
        self.driver.execute_script.side_effect = [
            "complete", [["?demographic_no=1", "", ""]],
            {"hin": "5555555554", "last": "TEST", "first": "TEST"},
        ]
        result = self.emr.find_demographic_by_phn("5555555555")
        self.assertFalse(result["success"])
        self.assertIn("PHN does not match", result["error"])


if __name__ == "__main__":
    unittest.main()
