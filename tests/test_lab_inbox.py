import os
import tempfile

# Never touch the real saved scan (sessions/lab_scan.json): point the app at a throwaway file first.
os.environ["PAB_LAB_SCAN_FILE"] = os.path.join(tempfile.mkdtemp(), "lab_scan.json")
import unittest
from unittest.mock import MagicMock, patch

import main
from emr.inbox import parse_inbox_row, signed_in_provider, surname_matches
from emr.oscar import OscarEMR, rx_names_patient
from llm.lab_triage import apply_guardrails

LAB_LINK = "javascript:parent.reportWindow('/oscar/lab/CA/ALL/labDisplay.jsp?segmentID=11&providerNo=2&searchProviderNo=2&status=N&showLatest=true')"
DOC_LINK = "reportWindow('/oscar/dms/showDocument.jsp?inWindow=true&segmentID=12&providerNo=2&searchProviderNo=2&status=N&demoName=TEST',screen.availHeight, screen.availWidth); return false;"


def row(**kw):
    base = {"id": "labdoc_11", "cls": "NormalRes AssignedRes", "link": LAB_LINK, "lab_type": "HL7",
            "patient_name": "TEST, PATIENT",
            "cells": ["9999 999 999", "*TEST, PATIENT", "F", "", "2026-12-20", "----", "Dr X", "HAEM", "Final", "0"]}
    base.update(kw)
    return base


class ParseInboxRowTests(unittest.TestCase):
    def test_lab_and_document_with_same_number_get_different_keys(self):
        lab = parse_inbox_row(row())
        doc = parse_inbox_row(row(link=DOC_LINK.replace("segmentID=12", "segmentID=11"), lab_type="DOC"))
        self.assertEqual((lab["key"], doc["key"]), ("HL7-11", "DOC-11"))

    def test_lab_row(self):
        item = parse_inbox_row(row())
        self.assertEqual(item["segment_id"], "11")
        self.assertEqual(item["kind"], "lab")
        self.assertTrue(item["view_path"].startswith("/oscar/lab/CA/ALL/labDisplay.jsp?segmentID=11"))
        self.assertEqual(item["hin"], "9999999999")
        self.assertEqual(item["priority"], "")
        self.assertFalse(item["abnormal"])

    def test_document_row_and_abnormal_flags(self):
        item = parse_inbox_row(row(id="labdoc_12", link=DOC_LINK, lab_type="DOC", cls="AbnormalRes"))
        self.assertEqual(item["kind"], "doc")
        self.assertTrue(item["abnormal"])
        cells = row()["cells"]
        cells[3] = "A"
        self.assertTrue(parse_inbox_row(row(cells=cells))["abnormal"])

    def test_rejects_rows_without_id_or_viewer(self):
        self.assertIsNone(parse_inbox_row(row(id="other_1")))
        self.assertIsNone(parse_inbox_row(row(link="")))


def item(**kw):
    base = {"text": "Hemoglobin 140 g/L (135-175)", "flagged": [], "abnormal": False,
            "can_acknowledge": True, "demographic_no": "5", "priority": ""}
    base.update(kw)
    return base


CLEAR = {"needs_followup": False, "urgency": "routine", "summary": "Normal CBC", "plan": ""}


class GuardrailTests(unittest.TestCase):
    def test_normal_result_cleared_by_model_is_pre_ticked(self):
        out = apply_guardrails(item(), CLEAR)
        self.assertFalse(out["needs_followup"])
        self.assertTrue(out["ack_default"])
        self.assertEqual(out["plan"], "Acknowledge, no action")

    def test_abnormal_result_cleared_by_model_is_not_pre_ticked(self):
        out = apply_guardrails(item(flagged=["Glucose 6.2 H"]), CLEAR)
        self.assertFalse(out["needs_followup"])
        self.assertFalse(out["ack_default"])

    def test_model_failure_unreadable_and_unlinked_force_followup(self):
        self.assertTrue(apply_guardrails(item(), None)["needs_followup"])
        self.assertTrue(apply_guardrails(item(text=""), CLEAR)["needs_followup"])
        out = apply_guardrails(item(can_acknowledge=False, demographic_no=""), CLEAR)
        self.assertTrue(out["needs_followup"])
        self.assertIn("not linked to a chart in OSCAR", out["reasons"])

    def test_critical_or_stat_is_urgent_whatever_the_model_says(self):
        for it in (item(text="Potassium 6.9 CRITICAL value phoned to clinic"),
                   item(flagged=["Potassium 6.9 HH"]),
                   item(priority="STAT")):
            out = apply_guardrails(it, CLEAR)
            self.assertTrue(out["needs_followup"])
            self.assertEqual(out["urgency"], "urgent")
            self.assertFalse(out["ack_default"])


class CriticalTriggerTests(unittest.TestCase):
    def test_ocr_footer_ll_is_not_critical(self):
        out = apply_guardrails(item(text="For \u1ea1ll inquiries, contact your Laboratory"), CLEAR)
        self.assertFalse(out["needs_followup"])
        self.assertEqual(out["trigger"], "")

    def test_trigger_names_the_line(self):
        out = apply_guardrails(item(flagged=["Potassium 6.9 HH mmol/L"]), CLEAR)
        self.assertEqual(out["trigger"], "Potassium 6.9 HH mmol/L")
        out = apply_guardrails(item(priority="STAT"), CLEAR)
        self.assertEqual(out["trigger"], "Order priority: STAT")


class PlanConsistencyTests(unittest.TestCase):
    def test_forced_followup_replaces_acknowledge_plan(self):
        out = apply_guardrails(item(priority="STAT"), {**CLEAR, "plan": "Acknowledge, no action"})
        self.assertEqual(out["plan"], "Urgent: review now and contact the patient today")

    def test_contradictory_model_answer_is_marked_unsure(self):
        out = apply_guardrails(item(), {**CLEAR, "needs_followup": True, "plan": "Acknowledge, no action"})
        self.assertTrue(out["needs_followup"])
        self.assertIn("assistant was unsure", out["reasons"])
        self.assertNotIn("Acknowledge", out["plan"])

    def test_status_text_is_not_stat(self):
        self.assertFalse(apply_guardrails(item(priority="Routine status"), CLEAR)["needs_followup"])


class NameMatchTests(unittest.TestCase):
    def test_surname_match_and_mismatch(self):
        self.assertTrue(surname_matches("SMITH-JONES, ANN", "Jones"))
        self.assertFalse(surname_matches("SMITH, ANN", "Brown"))

    def test_mismatch_forces_followup(self):
        out = apply_guardrails(item(name_mismatch=True), CLEAR)
        self.assertTrue(out["needs_followup"])
        self.assertFalse(out["ack_default"])


class AcknowledgeInputTests(unittest.TestCase):
    def test_rejects_bad_references_before_touching_browser(self):
        emr = OscarEMR()
        with patch.object(emr, "_setup_driver") as setup, \
                patch.multiple("config", OSCAR_URL="https://x.test/oscar", OSCAR_USERNAME="u"):
            for bad in ({"key": "HL7-1", "segment_id": "1", "view_path": "https://evil.test/"},
                        {"key": "HL7-1", "segment_id": "1; drop", "view_path": "/oscar/x.jsp"},
                        {"key": "", "segment_id": "1", "view_path": "/oscar/x.jsp"}):
                self.assertFalse(emr.acknowledge_results([bad])["success"])
        setup.assert_not_called()


class ProviderAndRxIdentityTests(unittest.TestCase):
    def test_signed_in_provider_ignores_other_clinicians_links(self):
        page = "var curProvider_no = '198'; <a href='x?providerNo=777'>Dr B</a> <a href='y?providerNo=198'>"
        self.assertEqual(signed_in_provider(page), "198")
        for bad in ("<a href='x?providerNo=777'>", "curProvider_no='1'; curProviderNo='2'"):
            with self.assertRaises(RuntimeError):
                signed_in_provider(bad)

    def test_signed_in_provider_from_preferences_link(self):
        page = ("<a href=\"../provider/providerpreference.jsp?provider_no=198&amp;x=1\">Pref</a>"
                "<a href='addappointment.jsp?provider_no=777'>slot</a>")
        self.assertEqual(signed_in_provider(page), "198")
        two = "providerpreference.jsp?provider_no=1 providerpreference.jsp?provider_no=2"
        clash = "var curProvider_no = '1'; providerpreference.jsp?provider_no=2"
        for bad in (two, clash, "addappointment.jsp?provider_no=777"):
            with self.assertRaises(RuntimeError):
                signed_in_provider(bad)

    def test_rx_patient_match_is_whole_word(self):
        self.assertTrue(rx_names_patient("Patient: NG, ANNA  DOB ...", "Anna Ng"))
        self.assertFalse(rx_names_patient("Patient: WONG, ANNA ... dispensing", "Anna Ng"))
        self.assertTrue(rx_names_patient("SMITH-JONES, ANN", "SMITH-JONES, ANN"))
        self.assertFalse(rx_names_patient("anything", ""))


class RxRouteGuardTests(unittest.TestCase):
    def setUp(self):
        self.client = main.app.test_client()

    def test_prefill_requires_patient_name(self):
        r = self.client.post("/api/rx/prefill", json={"demographic_no": "5", "items": [{"drug": "x"}], "patient_name": " "})
        self.assertEqual(r.status_code, 400)

    def test_fax_only_once_per_drafted_prescription(self):
        main._rx_fax_armed["patient"] = ""
        r = self.client.post("/api/rx/fax", json={"patient_name": "TEST, A"})
        self.assertEqual(r.status_code, 409)
        main._rx_fax_armed["patient"] = "TEST, A"
        oscar = MagicMock()
        oscar.fax_open_prescription.return_value = {"success": True}
        with patch.object(main, "get_oscar", return_value=oscar), patch.object(main.threading, "Thread") as thread:
            thread.side_effect = lambda target, daemon: MagicMock(start=target)
            self.assertEqual(self.client.post("/api/rx/fax", json={"patient_name": "TEST, A"}).status_code, 200)
            self.assertEqual(self.client.post("/api/rx/fax", json={"patient_name": "TEST, A"}).status_code, 409)
        oscar.fax_open_prescription.assert_called_once()


class LabRouteTests(unittest.TestCase):
    def setUp(self):
        main._lab_scan.clear()
        main._lab_scan.update({
            "HL7-11": {"key": "HL7-11", "segment_id": "11", "view_path": "/oscar/lab/a.jsp", "can_acknowledge": True},
            "DOC-11": {"key": "DOC-11", "segment_id": "11", "view_path": "/oscar/dms/b.jsp", "can_acknowledge": False},
        })
        self.addCleanup(main._lab_scan.clear)
        self.client = main.app.test_client()

    def test_only_results_from_last_scan_can_be_acknowledged(self):
        r = self.client.post("/api/labs/acknowledge", json={"keys": ["HL7-99"]})
        self.assertEqual(r.status_code, 409)

    def test_unlinked_results_are_refused(self):
        r = self.client.post("/api/labs/acknowledge", json={"keys": ["DOC-11"]})
        self.assertEqual(r.status_code, 400)

    def test_acknowledges_selected_results(self):
        oscar = MagicMock()
        oscar.acknowledge_results.return_value = {"success": True, "acknowledged": ["HL7-11"], "failed": []}
        with patch.object(main, "get_oscar", return_value=oscar), \
                patch.object(main.threading, "Thread") as thread:
            thread.side_effect = lambda target, daemon: MagicMock(start=target)
            r = self.client.post("/api/labs/acknowledge", json={"keys": ["HL7-11"], "comment": "ok"})
        self.assertEqual(r.status_code, 200)
        oscar.acknowledge_results.assert_called_once()
        self.assertEqual(oscar.acknowledge_results.call_args[0][0],
                         [{"key": "HL7-11", "segment_id": "11", "view_path": "/oscar/lab/a.jsp"}])
        self.assertNotIn("HL7-11", main._lab_scan)
        self.assertIn("DOC-11", main._lab_scan)
        self.assertFalse(main._oscar_post_lock.locked())


if __name__ == "__main__":
    unittest.main()


class SavedScanIsolationTests(unittest.TestCase):
    def test_tests_never_use_the_real_scan_file(self):
        self.assertNotIn(os.path.join("sessions", "lab_scan.json"), main.LAB_SCAN_FILE)
