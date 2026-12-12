import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from report_builder import report_builder


class TestRetroSnapshots(unittest.TestCase):
    def test_parse_account_workbook_filename_with_variant(self):
        parsed = report_builder.parse_account_workbook_filename(
            "2026-2027-INCOME-EXPENDITURE-ACCOUNT-11.09.26-gold.xlsx"
        )
        self.assertEqual(
            parsed,
            ("2026-27", "11.09.26-gold", "2026-11-09", "09 Nov 2026 (gold)"),
        )

    def test_parse_account_workbook_filename_without_variant(self):
        parsed = report_builder.parse_account_workbook_filename(
            "2025-2026-INCOME-EXPENDITURE-ACCOUNT-4.3.26.xlsx"
        )
        self.assertEqual(
            parsed,
            ("2025-26", "4.3.26", "2026-04-03", "03 Apr 2026"),
        )

    def test_parse_account_workbook_filename_ignores_non_account_files(self):
        self.assertIsNone(
            report_builder.parse_account_workbook_filename(
                "Annotated-Flatwise-Balances-Mana-Pristine.xlsx"
            )
        )

    def test_discover_retro_workbooks_excludes_active_and_sorts_newest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            accounts = root / "db" / "accounts"
            accounts.mkdir(parents=True)

            active = accounts / "2026-2027-INCOME-EXPENDITURE-ACCOUNT-12.10.26-gold.xlsx"
            older = accounts / "2026-2027-INCOME-EXPENDITURE-ACCOUNT-9.10.26-gold.xlsx"
            newer = accounts / "2026-2027-INCOME-EXPENDITURE-ACCOUNT-11.09.26-gold.xlsx"
            temp_lock = accounts / "~$2026-2027-INCOME-EXPENDITURE-ACCOUNT-11.09.26-gold.xlsx"
            other = accounts / "Annotated-Flatwise-Balances-Mana-Pristine.xlsx"

            for f in (active, older, newer, temp_lock, other):
                f.write_bytes(b"")

            config = {
                "portal_password": "secret",
                "2026-27": {
                    "workbook": "db/accounts/2026-2027-INCOME-EXPENDITURE-ACCOUNT-12.10.26-gold.xlsx",
                    "cutoff-date-for-collection": "2026-11-30",
                },
            }

            with patch.object(report_builder, "PROJECT_ROOT", root):
                discovered = report_builder.discover_retro_workbooks(config)

            items = discovered["2026-27"]
            self.assertEqual(
                [i["source"] for i in items],
                [
                    "2026-2027-INCOME-EXPENDITURE-ACCOUNT-11.09.26-gold.xlsx",
                    "2026-2027-INCOME-EXPENDITURE-ACCOUNT-9.10.26-gold.xlsx",
                ],
            )
            self.assertEqual(items[0]["slug"], "2026-27--11.09.26-gold")


if __name__ == "__main__":
    unittest.main()
