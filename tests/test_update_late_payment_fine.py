import unittest
import shutil
import tempfile
from pathlib import Path
import openpyxl

from report_builder.update_late_payment_fine import (
    normalize_flat,
    parse_fy_months_from_sheetnames,
    find_sheet,
    update_late_payment_fines,
    ensure_total_expense_formulas,
    ensure_iec_net_formulas,
    get_active_workbook_path
)

class TestUpdateLatePaymentFine(unittest.TestCase):

    def test_normalize_flat(self):
        self.assertEqual(normalize_flat("F1"), "F1")
        self.assertEqual(normalize_flat("f1"), "F1")
        self.assertEqual(normalize_flat("F 1"), "F1")
        self.assertEqual(normalize_flat("F01"), "F1")
        self.assertEqual(normalize_flat("G09"), "G9")
        self.assertEqual(normalize_flat("C H"), "CH")
        self.assertEqual(normalize_flat("C GYM"), "GYM")
        self.assertEqual(normalize_flat("CBR"), "BSMT")

    def test_parse_fy_months_from_sheetnames(self):
        sheets = ["Apr2026-EXPENSE", "Apr2026-COLLECTION", "May2026-EXPENSE", "Jan2027-COLLECTION"]
        months = parse_fy_months_from_sheetnames(sheets)
        self.assertEqual(len(months), 12)
        self.assertEqual(months[0], (4, 2026))   # April 2026
        self.assertEqual(months[1], (5, 2026))   # May 2026
        self.assertEqual(months[11], (3, 2027))  # March 2027

    def test_find_sheet(self):
        wb = openpyxl.Workbook()
        wb.create_sheet("June2026-COLLECTION")
        wb.create_sheet("Jul2026-EXPENSE")

        s1 = find_sheet(wb, ["Jun2026-COLLECTION", "June2026-COLLECTION"])
        self.assertEqual(s1, "June2026-COLLECTION")

        s2 = find_sheet(wb, ["Jul2026-EXPENSE", "July2026-EXPENSE"])
        self.assertEqual(s2, "Jul2026-EXPENSE")

        s3 = find_sheet(wb, ["Aug2026-COLLECTION"])
        self.assertIsNone(s3)

    def test_ensure_total_expense_formulas(self):
        active_wb_path = get_active_workbook_path()
        if not active_wb_path or not active_wb_path.exists():
            self.skipTest("Active accounts workbook not found for testing")

        test_wb_copy = Path("db/accounts/test_formula_unit.xlsx")
        shutil.copy(active_wb_path, test_wb_copy)

        try:
            wb = openpyxl.load_workbook(test_wb_copy, data_only=False)
            updates = ensure_total_expense_formulas(wb)
            wb.save(test_wb_copy)
            wb.close()

            # Verify that formula in May2026-EXPENSE row 6 includes column Q
            wb_check = openpyxl.load_workbook(test_wb_copy, data_only=False)
            ws_may = wb_check["May2026-EXPENSE"]
            headers = [ws_may.cell(2, c).value for c in range(1, ws_may.max_column + 1)]
            total_col = headers.index("TOTAL EXPENSE TO BE PAID") + 1
            formula_r6 = ws_may.cell(6, total_col).value
            self.assertIn("Q6", formula_r6)
            wb_check.close()
        finally:
            if test_wb_copy.exists():
                test_wb_copy.unlink()

    def test_end_to_end_fine_calculation_one_month_lookback(self):
        active_wb_path = get_active_workbook_path()
        if not active_wb_path or not active_wb_path.exists():
            self.skipTest("Active accounts workbook not found for testing")

        test_wb_copy = Path("db/accounts/test_fine_copy.xlsx")
        shutil.copy(active_wb_path, test_wb_copy)

        try:
            success = update_late_payment_fines(test_wb_copy, fine_per_month=1000, create_backup=False)
            self.assertTrue(success)

            wb = openpyxl.load_workbook(test_wb_copy, data_only=True)
            
            def get_flat_fine(sheet_name, flat_str):
                ws = wb[sheet_name]
                headers = [ws.cell(2, col).value for col in range(1, ws.max_column + 1)]
                fine_col = headers.index("LATE PAYMENT FINE") + 1
                for r in range(3, ws.max_row + 1):
                    if normalize_flat(ws.cell(r, 1).value) == flat_str:
                        val = ws.cell(r, fine_col).value
                        return float(val) if val is not None else 0.0
                return 0.0

            # 1. May2026-EXPENSE is within 2-month grace period -> fine = 0
            self.assertEqual(get_flat_fine("May2026-EXPENSE", "F2"), 0.0)

            # 2. F2 missed May2026-COLLECTION -> June2026-EXPENSE fine = 1000
            self.assertEqual(get_flat_fine("June2026-EXPENSE", "F2"), 1000.0)

            # 3. F2 paid June2026-COLLECTION -> July2026-EXPENSE fine = 0
            self.assertEqual(get_flat_fine("July2026-EXPENSE", "F2"), 0.0)

            wb.close()

            # Verify INCOME-EXPENSE-CYCLES synchronization
            wb_raw = openpyxl.load_workbook(test_wb_copy, data_only=False)
            ws_iec = wb_raw["INCOME-EXPENSE-CYCLES"]

            # Row 4 is F2
            # Col 15 is June 'LATE PAYMENT FEE'
            f2_june_late_fee = ws_iec.cell(4, 15).value
            self.assertEqual(f2_june_late_fee, 1000)

            # Row 3 is F1 (waived -> should be None)
            f1_june_late_fee = ws_iec.cell(3, 15).value
            self.assertIsNone(f1_june_late_fee)

            # Check formulas in neighboring columns are intact (EXPENSE col 14, NET col 16)
            f2_june_exp_formula = str(ws_iec.cell(4, 14).value)
            self.assertTrue(f2_june_exp_formula.startswith("=") or "INDIRECT" in f2_june_exp_formula)

            f2_june_net_formula = str(ws_iec.cell(4, 16).value)
            self.assertTrue(f2_june_net_formula.startswith("="))

            # Check TOTAL LATE FEE formula (Col 55) is intact
            tot_late_formula = str(ws_iec.cell(4, 55).value)
            self.assertTrue(tot_late_formula.startswith("=") and "SUM" in tot_late_formula)

            # Check net formulas do not double-count LATE PAYMENT FEE
            self.assertEqual(ws_iec.cell(4, 16).value, "=M4-N4")
            self.assertEqual(ws_iec.cell(4, 56).value, "=BA4-BB4")

            # Verify manual/compound fines in Nov2026-EXPENSE are preserved
            ws_nov = wb_raw["Nov2026-EXPENSE"]
            nov_headers = [ws_nov.cell(2, col).value for col in range(1, ws_nov.max_column + 1)]
            nov_fine_col = nov_headers.index("LATE PAYMENT FINE") + 1
            nov_fines = {
                normalize_flat(ws_nov.cell(r, 1).value): ws_nov.cell(r, nov_fine_col).value
                for r in range(3, ws_nov.max_row + 1)
            }
            self.assertEqual(nov_fines["G6"], "=1000+7500")
            self.assertEqual(nov_fines["S2"], "=1000+7500+1500")
            self.assertEqual(nov_fines["S10"], 7500)
            self.assertEqual(nov_fines["T13"], 7500)

            # Verify INCOME-EXPENSE-CYCLES Nov LATE PAYMENT FEE (Col 35 / AI) matches actual EXPENSE fines
            self.assertEqual(ws_iec.cell(24, 35).value, 8500)   # G6
            self.assertEqual(ws_iec.cell(36, 35).value, 10000)  # S2
            self.assertEqual(ws_iec.cell(44, 35).value, 7500)   # S10
            self.assertEqual(ws_iec.cell(63, 35).value, 7500)   # T13

            wb_raw.close()
        finally:
            if test_wb_copy.exists():
                test_wb_copy.unlink()

    def test_ensure_iec_net_formulas(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "INCOME-EXPENSE-CYCLES"

        # Row 1 & 2 headers for 1 month + summary block
        ws.cell(1, 5, "Apr 2026")
        ws.cell(2, 1, "FLAT#")
        ws.cell(2, 5, "COLLECTION")
        ws.cell(2, 6, "EXPENSE")
        ws.cell(2, 7, "LATE PAYMENT FEE")
        ws.cell(2, 8, "COLLECTION - EXPENSE")

        ws.cell(1, 53, "TOTAL COLLECTION")
        ws.cell(1, 54, "TOTAL EXPENSE")
        ws.cell(1, 55, "TOTAL LATE FEE")
        ws.cell(1, 56, "TOTAL COLLECTION - EXPENSE")

        # Row 3 flat with old double-counting formulas
        ws.cell(3, 1, "F1")
        ws.cell(3, 8, "=E3-(F3+G3)")
        ws.cell(3, 56, "=BA3-(BB3+BC3)")

        # Row 4 TOTAL summary row should not be modified
        ws.cell(4, 1, "TOTAL")
        ws.cell(4, 8, "=SUM(H3:H3)")
        ws.cell(4, 56, "=SUM(BD3:BD3)")

        updates = ensure_iec_net_formulas(wb)
        self.assertEqual(updates, 2)
        self.assertEqual(ws.cell(3, 8).value, "=E3-F3")
        self.assertEqual(ws.cell(3, 56).value, "=BA3-BB3")
        self.assertEqual(ws.cell(4, 8).value, "=SUM(H3:H3)")
        self.assertEqual(ws.cell(4, 56).value, "=SUM(BD3:BD3)")

        # Re-running should be a no-op
        self.assertEqual(ensure_iec_net_formulas(wb), 0)

    def test_future_months_skipped_or_zero(self):
        active_wb_path = get_active_workbook_path()
        if not active_wb_path or not active_wb_path.exists():
            self.skipTest("Active accounts workbook not found for testing")

        test_wb_copy = Path("db/accounts/test_future_fine_copy.xlsx")
        shutil.copy(active_wb_path, test_wb_copy)

        try:
            success = update_late_payment_fines(test_wb_copy, fine_per_month=1000, as_of_date="2026-08", create_backup=False)
            self.assertTrue(success)

            wb = openpyxl.load_workbook(test_wb_copy, data_only=True)
            
            def get_flat_fine(sheet_name, flat_str):
                ws = wb[sheet_name]
                headers = [ws.cell(2, col).value for col in range(1, ws.max_column + 1)]
                fine_col = headers.index("LATE PAYMENT FINE") + 1
                for r in range(3, ws.max_row + 1):
                    if normalize_flat(ws.cell(r, 1).value) == flat_str:
                        val = ws.cell(r, fine_col).value
                        return float(val) if val is not None else 0.0
                return 0.0

            # Current month (Aug2026-EXPENSE) and future months MUST have 0 fine for all flats
            self.assertEqual(get_flat_fine("Aug2026-EXPENSE", "F2"), 0.0)
            self.assertEqual(get_flat_fine("Sep2026-EXPENSE", "F1"), 0.0)
            self.assertEqual(get_flat_fine("Sep2026-EXPENSE", "F2"), 0.0)
            self.assertEqual(get_flat_fine("Jan2027-EXPENSE", "F2"), 0.0)

            wb.close()
        finally:
            if test_wb_copy.exists():
                test_wb_copy.unlink()

    def test_dry_run_and_backup_and_manual_fine_preservation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_wb = Path(tmpdir) / "test_wb.xlsx"
            wb = openpyxl.Workbook()
            ws_iec = wb.active
            ws_iec.title = "INCOME-EXPENSE-CYCLES"
            ws_iec.cell(1, 5, "Apr 2026")
            ws_iec.cell(2, 1, "FLAT#")
            ws_iec.cell(2, 5, "COLLECTION")
            ws_iec.cell(2, 6, "EXPENSE")
            ws_iec.cell(2, 7, "LATE PAYMENT FEE")
            ws_iec.cell(2, 8, "COLLECTION - EXPENSE")
            ws_iec.cell(1, 13, "Jun 2026")
            ws_iec.cell(2, 13, "COLLECTION")
            ws_iec.cell(2, 14, "EXPENSE")
            ws_iec.cell(2, 15, "LATE PAYMENT FEE")
            ws_iec.cell(2, 16, "COLLECTION - EXPENSE")
            ws_iec.cell(1, 53, "TOTAL COLLECTION")
            ws_iec.cell(1, 54, "TOTAL EXPENSE")
            ws_iec.cell(1, 55, "TOTAL LATE FEE")
            ws_iec.cell(1, 56, "TOTAL COLLECTION - EXPENSE")
            for idx_row, fid in enumerate(["F1", "F2", "F3"], start=3):
                ws_iec.cell(idx_row, 1, fid)
                ws_iec.cell(idx_row, 8, f"=E{idx_row}-(F{idx_row}+G{idx_row})")
                ws_iec.cell(idx_row, 16, f"=M{idx_row}-(N{idx_row}+O{idx_row})")
                ws_iec.cell(idx_row, 56, f"=BA{idx_row}-(BB{idx_row}+BC{idx_row})")

            for m_name, paid_f1 in [("Apr2026", True), ("May2026", True), ("June2026", False)]:
                ws_c = wb.create_sheet(f"{m_name}-COLLECTION")
                ws_c.cell(1, 1, "FLAT#")
                ws_c.cell(1, 11, "TOTAL")
                for idx_row, fid in enumerate(["F1", "F2", "F3"], start=2):
                    ws_c.cell(idx_row, 1, fid)
                    ws_c.cell(idx_row, 11, 5000 if (fid == "F1" and paid_f1) else 0)

                ws_e = wb.create_sheet(f"{m_name}-EXPENSE")
                ws_e.cell(2, 1, "FLAT #")
                ws_e.cell(2, 2, 1)
                ws_e.cell(2, 10, "WATER")
                ws_e.cell(2, 17, "LATE PAYMENT FINE")
                ws_e.cell(2, 18, "TOTAL EXPENSE TO BE PAID")
                for idx_row, fid in enumerate(["F1", "F2", "F3"], start=6):
                    ws_e.cell(idx_row, 1, fid)
                    ws_e.cell(idx_row, 10, 5000)
                    ws_e.cell(idx_row, 18, 5000)
                if m_name == "June2026":
                    ws_e.cell(7, 17, "=1000+7500")  # F2 compound manual formula
                    ws_e.cell(8, 17, 7500)          # F3 custom manual amount

            wb.save(tmp_wb)
            wb.close()

            # 1. Dry-run must NOT overwrite the cell or create a backup
            self.assertTrue(update_late_payment_fines(tmp_wb, fine_per_month=1000, as_of_date="2026-07", dry_run=True, create_backup=True))
            wb_check = openpyxl.load_workbook(tmp_wb, data_only=False)
            self.assertEqual(wb_check["INCOME-EXPENSE-CYCLES"].cell(3, 8).value, "=E3-(F3+G3)")
            self.assertEqual(wb_check["June2026-EXPENSE"].cell(7, 17).value, "=1000+7500")
            self.assertEqual(wb_check["June2026-EXPENSE"].cell(8, 17).value, 7500)
            wb_check.close()
            self.assertFalse((Path(tmpdir) / "backups").exists())

            # 2. Normal run with create_backup=True must fix IEC formulas, preserve manual fines, and create backup
            self.assertTrue(update_late_payment_fines(tmp_wb, fine_per_month=1000, as_of_date="2026-07", dry_run=False, create_backup=True))
            wb_after = openpyxl.load_workbook(tmp_wb, data_only=False)
            self.assertEqual(wb_after["INCOME-EXPENSE-CYCLES"].cell(3, 8).value, "=E3-F3")
            self.assertEqual(wb_after["INCOME-EXPENSE-CYCLES"].cell(3, 16).value, "=M3-N3")
            self.assertEqual(wb_after["INCOME-EXPENSE-CYCLES"].cell(3, 56).value, "=BA3-BB3")
            self.assertEqual(wb_after["INCOME-EXPENSE-CYCLES"].cell(4, 15).value, 8500)
            self.assertEqual(wb_after["INCOME-EXPENSE-CYCLES"].cell(5, 15).value, 7500)
            self.assertEqual(wb_after["June2026-EXPENSE"].cell(7, 17).value, "=1000+7500")
            self.assertEqual(wb_after["June2026-EXPENSE"].cell(8, 17).value, 7500)
            wb_after.close()
            backups = list((Path(tmpdir) / "backups").glob("test_wb.backup.*.xlsx"))
            self.assertEqual(len(backups), 1)

if __name__ == "__main__":
    unittest.main()

