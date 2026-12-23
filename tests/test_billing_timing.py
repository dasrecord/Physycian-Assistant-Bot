import os
import tempfile

# Never touch the real saved scan (sessions/lab_scan.json): point the app at a throwaway file first.
os.environ["PAB_LAB_SCAN_FILE"] = os.path.join(tempfile.mkdtemp(), "lab_scan.json")
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

import main
from billing import (
    BILLING_EXPORT_HEADERS,
    _interval_for_row,
    add_elapsed_time,
    append_billing_export_row,
    round_billing_time,
)
from main import _billing_export_file_for, _billing_service_times


class BillingTimingTests(unittest.TestCase):
    def test_subminute_visit_rounds_to_a_positive_interval(self):
        start_time = "09:32"
        end_time = add_elapsed_time(start_time, 35)

        self.assertEqual(round_billing_time(start_time), "09:30")
        self.assertEqual(end_time, "09:35")
        start, end = _interval_for_row("2026-10-19", "09:30", end_time)
        self.assertGreater(end, start)

    def test_positive_duration_keeps_existing_rounding_when_already_distinct(self):
        self.assertEqual(add_elapsed_time("09:32", 180), "09:35")

    def test_zero_duration_is_not_inflated(self):
        self.assertEqual(add_elapsed_time("09:32", 0), "09:30")

    def test_compact_hhmm_times_are_accepted_in_saved_billing_rows(self):
        start, end = _interval_for_row("2026-10-19", "1315", "1330")

        self.assertEqual(start.strftime("%H:%M"), "13:15")
        self.assertEqual(end.strftime("%H:%M"), "13:30")

    def test_standard_visit_uses_five_minutes_regardless_of_elapsed_timer(self):
        service_date, start, end, duration = _billing_service_times(
            {
                "service_date": "2026-10-19",
                "service_time": "12:45",
                "duration_seconds": 360,
                "visit_type": "standard",
            }
        )

        self.assertEqual((service_date, start, end, duration), (
            "2026-10-19", "12:45", "12:50", 300
        ))

    def test_counselling_visit_at_twenty_minutes_uses_twenty_minute_interval(self):
        _, start, end, duration = _billing_service_times(
            {
                "service_date": "2026-10-19",
                "service_time": "12:45",
                "duration_seconds": 20 * 60,
                "visit_type": "counselling",
            }
        )

        self.assertEqual((start, end, duration), ("12:45", "13:05", 1200))

    def test_checked_prolonged_counselling_uses_twenty_minutes(self):
        _, start, end, duration = _billing_service_times(
            {
                "service_date": "2026-10-19",
                "service_time": "12:45",
                "duration_seconds": 30,
                "visit_type": "counselling",
                "prolonged_counselling": True,
            }
        )

        self.assertEqual((start, end, duration), ("12:45", "13:05", 1200))

    def test_export_path_is_named_for_service_date(self):
        self.assertEqual(
            _billing_export_file_for("2026-10-19").name,
            "20261019_billing_export.xlsx",
        )

    def test_append_creates_new_dated_workbook_with_expected_headers(self):
        row = {
            "date_of_service": "2026-10-19",
            "start_time": "12:45",
            "end_time": "12:50",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "20261019_billing_export.xlsx"
            row_number = append_billing_export_row(row, str(path))

            self.assertEqual(row_number, 2)
            self.assertTrue(path.is_file())
            workbook = load_workbook(path, read_only=True, data_only=True)
            try:
                sheet = workbook["Billing Data"]
                self.assertEqual(
                    tuple(cell.value for cell in sheet[1]),
                    BILLING_EXPORT_HEADERS,
                )
                self.assertEqual(sheet["L2"].value, "12:45")
                self.assertEqual(sheet["M2"].value, "12:50")
            finally:
                workbook.close()

    def test_export_endpoint_creates_the_service_date_workbook(self):
        with tempfile.TemporaryDirectory() as directory:
            export_dir = Path(directory)
            with patch.object(main, "BILLING_EXPORT_DIR", export_dir):
                response = main.app.test_client().post(
                    "/api/export-billing",
                    json={
                        "soap_note": {"icd9_codes": ["786.2"]},
                        "patient_name": "Test Patient",
                        "patient_dob": "1980-01-01",
                        "service_date": "2026-10-19",
                        "service_time": "12:45",
                        "duration_seconds": 30,
                        "visit_type": "standard",
                    },
                )

            self.assertEqual(response.status_code, 200, response.get_json())
            self.assertEqual(response.get_json()["workbook"], "20261019_billing_export.xlsx")
            workbook = load_workbook(
                export_dir / "20261019_billing_export.xlsx",
                read_only=True,
                data_only=True,
            )
            try:
                self.assertEqual(workbook["Billing Data"]["L2"].value, "12:45")
                self.assertEqual(workbook["Billing Data"]["M2"].value, "12:50")
            finally:
                workbook.close()

    def test_export_endpoint_uses_icd9_codes_added_from_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            export_dir = Path(directory)
            with patch.object(main, "BILLING_EXPORT_DIR", export_dir):
                response = main.app.test_client().post(
                    "/api/export-billing",
                    json={
                        "soap_note": {"icd9_codes": []},
                        "icd9_codes": ["786.2"],
                        "patient_name": "Test Patient",
                        "patient_dob": "1980-01-01",
                        "service_date": "2026-10-19",
                        "service_time": "12:45",
                        "duration_seconds": 30,
                        "visit_type": "standard",
                    },
                )

            self.assertEqual(response.status_code, 200, response.get_json())
            workbook = load_workbook(
                export_dir / "20261019_billing_export.xlsx",
                read_only=True,
                data_only=True,
            )
            try:
                self.assertEqual(workbook["Billing Data"]["I2"].value, "7862")
            finally:
                workbook.close()

    def test_export_endpoint_still_rejects_export_without_any_icd9_codes(self):
        response = main.app.test_client().post(
            "/api/export-billing",
            json={
                "soap_note": {"icd9_codes": []},
                "icd9_codes": [],
                "patient_name": "Test Patient",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("no ICD-9", response.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
