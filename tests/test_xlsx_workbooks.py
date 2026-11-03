import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

import main


class BillingWorkbookListingTests(unittest.TestCase):
    def test_today_workbook_is_listed_first(self):
        today = datetime.now().date()
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)
        with tempfile.TemporaryDirectory() as directory:
            export_dir = Path(directory)
            archive_dir = export_dir / "archive"
            archive_dir.mkdir()
            self._create_workbook(export_dir / f"{today:%Y%m%d}_billing_export.xlsx")
            self._create_workbook(archive_dir / f"{yesterday:%Y%m%d}_billing_export.xlsx")
            self._create_workbook(archive_dir / f"{tomorrow:%Y%m%d}_billing_export.xlsx")

            response = self._list_workbooks(export_dir, archive_dir)

        self.assertEqual(
            response[0]["id"],
            f"current/{today:%Y%m%d}_billing_export.xlsx",
        )

    def test_latest_past_workbook_is_listed_first_when_today_is_missing(self):
        today = datetime.now().date()
        older_day = today - timedelta(days=2)
        latest_past_day = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)
        with tempfile.TemporaryDirectory() as directory:
            export_dir = Path(directory)
            archive_dir = export_dir / "archive"
            archive_dir.mkdir()
            self._create_workbook(export_dir / f"{older_day:%Y%m%d}_billing_export.xlsx")
            self._create_workbook(archive_dir / f"{latest_past_day:%Y%m%d}_billing_export.xlsx")
            self._create_workbook(archive_dir / f"{tomorrow:%Y%m%d}_billing_export.xlsx")

            response = self._list_workbooks(export_dir, archive_dir)

        self.assertEqual(
            response[0]["id"],
            f"archive/{latest_past_day:%Y%m%d}_billing_export.xlsx",
        )

    def test_saving_row_order_persists_chronological_order(self):
        with tempfile.TemporaryDirectory() as directory:
            export_dir = Path(directory)
            workbook_path = export_dir / "20261026_billing_export.xlsx"
            self._create_dated_workbook(workbook_path)
            with patch.multiple(
                main,
                BILLING_EXPORT_DIR=export_dir,
                BILLING_EXPORT_FILE=workbook_path,
            ):
                client = main.app.test_client()
                loaded = client.get(
                    "/api/xlsx/workbook?file=current/20261026_billing_export.xlsx"
                )
                self.assertEqual(loaded.status_code, 200, loaded.get_json())
                saved = client.post(
                    "/api/xlsx/workbook",
                    json={
                        "file": "current/20261026_billing_export.xlsx",
                        "sheet": "Billing Data",
                        "modified_ns": loaded.get_json()["modified_ns"],
                        "changes": [],
                        "new_rows": [],
                        "delete_rows": [],
                        "row_order": ["row:3", "row:2"],
                    },
                )

            self.assertEqual(saved.status_code, 200, saved.get_json())
            workbook = load_workbook(workbook_path, data_only=True)
            try:
                sheet = workbook["Billing Data"]
                self.assertEqual(
                    [cell.value for cell in sheet[1]],
                    ["date_of_service", "patient"],
                )
                self.assertEqual(sheet["A2"].value, "2026-10-24")
                self.assertEqual(sheet["B2"].value, "Older visit")
                self.assertEqual(sheet["A3"].value, "2026-10-26")
                self.assertEqual(sheet["B3"].value, "Newer visit")
            finally:
                workbook.close()

    @staticmethod
    def _create_workbook(path):
        workbook = Workbook()
        workbook.save(path)

    @staticmethod
    def _create_dated_workbook(path):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Billing Data"
        sheet.append(["date_of_service", "patient"])
        sheet.append(["2026-10-26", "Newer visit"])
        sheet.append(["2026-10-24", "Older visit"])
        workbook.save(path)

    @staticmethod
    def _list_workbooks(export_dir, archive_dir):
        with patch.multiple(
            main,
            BILLING_EXPORT_DIR=export_dir,
            BILLING_ARCHIVE_DIRS=(archive_dir,),
            BILLING_EXPORT_FILE=export_dir / "today.xlsx",
        ):
            response = main.app.test_client().get("/api/xlsx/workbooks")
        if response.status_code != 200:
            raise AssertionError(response.get_json())
        return response.get_json()


if __name__ == "__main__":
    unittest.main()
