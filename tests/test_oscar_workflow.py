import unittest
import shlex
import sys
import io
import json
import signal
from unittest.mock import Mock, patch
from selenium.common.exceptions import TimeoutException

from emr.oscar import OscarEMR, build_oscar_drafts


class OscarDraftTests(unittest.TestCase):
    def test_explicit_history_sections_are_extracted_without_neighboring_content(self):
        note = {
            "full_text": (
                "S:\nHPI: Cough for three days.\n"
                "PMHx: Asthma.\nSHx: Never smoked.\n"
                "O:\nLungs clear.\nA:\nAcute cough.\nP:\nSupportive care."
            ),
        }

        drafts = build_oscar_drafts(note)

        self.assertEqual(drafts["medical_history"], "Asthma.")
        self.assertEqual(drafts["social_history"], "Never smoked.")
        self.assertEqual(drafts["ongoing_concerns"], "")
        self.assertEqual(drafts["reminders"], "")
        self.assertIn("Lungs clear.", drafts["encounter_note"])

    def test_only_explicit_ongoing_problems_and_follow_up_become_longitudinal_drafts(self):
        note = {
            "full_text": (
                "S:\nOngoing Concerns: Chronic migraine.\n"
                "A:\nChronic migraine, stable.\n"
                "P:\nContinue current plan.\nFollow-up in six weeks."
            ),
            "assessment": "Chronic migraine, stable.",
            "plan": "Continue current plan.\nFollow-up in six weeks.",
        }

        drafts = build_oscar_drafts(note)

        self.assertEqual(drafts["ongoing_concerns"], "Chronic migraine.")
        self.assertEqual(drafts["reminders"], "Follow-up in six weeks.")

    def test_unsupported_history_sections_remain_blank(self):
        drafts = build_oscar_drafts({
            "subjective": "New headache today.",
            "objective": "Neurologic exam normal.",
            "assessment": "Acute headache.",
            "plan": "Hydration and rest.",
        })

        self.assertEqual(drafts["social_history"], "")
        self.assertEqual(drafts["medical_history"], "")
        self.assertEqual(drafts["ongoing_concerns"], "")
        self.assertEqual(drafts["reminders"], "")

    def test_reviewed_encounter_text_is_used_verbatim(self):
        reviewed = "S:\nEdited by clinician."
        self.assertEqual(
            OscarEMR._format_note({"subjective": "Generated text", "full_text": reviewed}),
            reviewed,
        )

    def test_patient_name_comparison_ignores_order_and_punctuation(self):
        self.assertEqual(
            OscarEMR._normalize_patient_name("RANVILLE CHRISTIANSEN, ALYSSA"),
            OscarEMR._normalize_patient_name("Alyssa Ranville-Christiansen"),
        )

    @patch("emr.oscar.OSCAR_URL", "https://example.invalid/oscar/login.do")
    def test_health_card_search_url_uses_oscar_phn_route_and_encoded_keyword(self):
        self.assertEqual(
            OscarEMR()._health_card_search_url("1234567890"),
            "https://example.invalid/oscar/demographic/demographiccontrol.jsp"
            "?search_mode=search_hin&keyword=1234567890",
        )

    def test_date_of_birth_match_accepts_oscar_date_formats(self):
        self.assertTrue(OscarEMR._dob_matches_text("2002-08-03", "DOB: 2002-08-03"))
        self.assertTrue(OscarEMR._dob_matches_text("2002-08-03", "08/03/2002"))
        self.assertFalse(OscarEMR._dob_matches_text("2002-08-03", "08/04/2002"))

    @patch("emr.oscar.OSCAR_URL", "https://example.invalid/oscar/login.do")
    def test_phn_search_opens_only_a_result_matching_name_and_dob(self):
        candidate = Mock()
        candidate.find_elements.return_value = []
        candidate.get_attribute.side_effect = lambda name: (
            "https://example.invalid/oscar/demographic/demographiccontrol.jsp"
            "?demographic_no=123&displaymode=edit"
            if name == "href"
            else ""
        )
        driver = Mock()
        driver.current_url = "https://example.invalid/oscar/provider/providercontrol.jsp"

        def navigate(url):
            driver.current_url = url

        driver.get.side_effect = navigate
        driver.execute_script.return_value = "complete"
        driver.find_elements.return_value = [candidate]
        wait = Mock()
        wait.until.side_effect = lambda condition: condition(driver)
        automation = OscarEMR()
        automation._driver = driver
        automation._search_result_context = Mock(
            return_value=["RANVILLE CHRISTIANSEN, ALYSSA DOB: 2002-08-03"]
        )

        automation._search_patient_by_health_card(
            wait,
            "Alyssa Ranville-Christiansen",
            "2002-08-03",
            "123-456-7890",
        )

        self.assertEqual(
            driver.get.call_args_list[0].args[0],
            "https://example.invalid/oscar/demographic/demographiccontrol.jsp"
            "?search_mode=search_hin&keyword=1234567890",
        )
        self.assertEqual(
            driver.get.call_args_list[1].args[0],
            "https://example.invalid/oscar/demographic/demographiccontrol.jsp"
            "?demographic_no=123&displaymode=edit&dboperation=search_detail",
        )

    def test_patient_search_timeout_explains_identity_mismatch_without_exposing_values(self):
        search = Mock()
        row = Mock()
        row.find_element.side_effect = [
            Mock(text="RANVILLE CHRISTIANSEN, ALYSSA"),
            Mock(text="DOB:2002-08-03 HIN:1234567890"),
        ]
        driver = Mock()
        driver.find_elements.return_value = [row]
        wait = Mock()
        calls = 0

        def until_side_effect(condition):
            nonlocal calls
            calls += 1
            if calls == 1:
                return search
            self.assertFalse(condition(driver))
            raise TimeoutException()

        wait.until.side_effect = until_side_effect

        with self.assertRaisesRegex(RuntimeError, "date of birth") as raised:
            OscarEMR()._search_patient(
                wait, "Alyssa Ranville-Christiansen", "2002-08-04"
            )

        self.assertNotIn("1234567890", str(raised.exception))
        row.click.assert_not_called()

    @patch("emr.oscar.subprocess.check_output", return_value="Brave Browser 148.0.7778.217")
    def test_brave_driver_matching_uses_installed_major_version(self, check_output):
        self.assertEqual(OscarEMR._detect_brave_version("/Applications/Brave"), "148")
        check_output.assert_called_once()

    @patch("emr.oscar.subprocess.check_output", side_effect=OSError("not installed"))
    def test_brave_version_detection_can_fall_back_when_unavailable(self, check_output):
        self.assertIsNone(OscarEMR._detect_brave_version("/Applications/Brave"))
        check_output.assert_called_once()

    @unittest.skipIf(sys.platform == "win32", "macOS/Linux process inspection")
    @patch("emr.oscar.subprocess.check_output")
    def test_debug_port_is_reused_only_for_the_app_profile(self, check_output):
        profile = "/tmp/brave_oscar"
        command = (
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser "
            "--remote-debugging-port=9224 "
            f"--user-data-dir={shlex.quote(profile)}"
        )
        check_output.side_effect = ["1234\n", command]

        self.assertTrue(OscarEMR._debug_port_uses_profile(profile))
        self.assertEqual(check_output.call_count, 2)

    @unittest.skipIf(sys.platform == "win32", "macOS/Linux process inspection")
    @patch("emr.oscar.subprocess.check_output")
    def test_debug_port_from_another_oscar_profile_is_not_reused(self, check_output):
        command = (
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser "
            "--remote-debugging-port=9224 "
            "--user-data-dir=/tmp/brave_scraper"
        )
        check_output.side_effect = ["1234\n", command]

        self.assertFalse(OscarEMR._debug_port_uses_profile("/tmp/brave_oscar"))

    @patch("emr.oscar.urllib.request.urlopen")
    def test_debug_browser_page_detection_handles_empty_and_populated_tabs(self, urlopen):
        urlopen.return_value.__enter__.return_value = io.BytesIO(
            json.dumps([{"type": "page"}]).encode()
        )
        self.assertTrue(OscarEMR._debug_browser_has_pages())

        urlopen.return_value.__enter__.return_value = io.BytesIO(b"[]")
        self.assertFalse(OscarEMR._debug_browser_has_pages())

    @patch("emr.oscar.os.kill")
    @patch.object(OscarEMR, "_is_debug_port_open", side_effect=[True, False, False])
    @patch.object(OscarEMR, "_debug_port_pids_for_profile", return_value=[7890])
    def test_idle_browser_cleanup_terminates_only_verified_profile_pid(
        self, pids, port_open, kill
    ):
        OscarEMR()._stop_idle_owned_browser("/tmp/brave_oscar")

        pids.assert_called_once_with("/tmp/brave_oscar")
        kill.assert_called_once_with(7890, signal.SIGTERM)

    @patch("emr.oscar.OSCAR_URL", "https://example.invalid/oscar")
    def test_master_record_url_uses_oscar_application_root(self):
        self.assertEqual(
            OscarEMR._master_record_url("123"),
            "https://example.invalid/oscar/demographic/demographiccontrol.jsp"
            "?demographic_no=123&displaymode=edit&dboperation=search_detail",
        )

    @patch("emr.oscar.OSCAR_URL", "https://example.invalid/oscar/login.do")
    def test_master_record_url_handles_login_endpoint_configuration(self):
        self.assertEqual(
            OscarEMR._master_record_url("123"),
            "https://example.invalid/oscar/demographic/demographiccontrol.jsp"
            "?demographic_no=123&displaymode=edit&dboperation=search_detail",
        )


if __name__ == "__main__":
    unittest.main()
