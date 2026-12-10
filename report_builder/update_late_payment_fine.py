"""
Late Payment Fine Update Script

Overview:
---------
This script automates the calculation and application of late payment fines in society
financial workbooks. It inspects flat-wise maintenance payments in the immediately preceding
month collection sheet ('<prev_month>-COLLECTION') and updates the 'LATE PAYMENT FINE' column in
the current month expense sheet ('<curr_month>-EXPENSE').

It also verifies and updates the Excel formula in the 'TOTAL EXPENSE TO BE PAID' column across
all expense sub-sheets so that 'LATE PAYMENT FINE' is fully included alongside all other expense heads,
updates the 'LATE PAYMENT FEE' column in the 'INCOME-EXPENSE-CYCLES' sheet, and ensures the
'COLLECTION - EXPENSE' and 'TOTAL COLLECTION - EXPENSE' formulas in 'INCOME-EXPENSE-CYCLES'
do not subtract 'LATE PAYMENT FEE' a second time.

Rule & Policy:
--------------
- 1-Month Look Back: Evaluates payment status in the immediately preceding month.
- Fixed Fine: If payment was missed in the previous month's COLLECTION sheet AND the flat has net
  outstanding dues (cumulative collections < cumulative expenses up to that month), a fine of
  Rs 1,000 (or configured fine amount) is applied in the current month's EXPENSE sheet.
- Excess Payment Fine Waiver: If payment was missed in the previous month BUT the flat has an excess
  amount paid (cumulative collections >= cumulative expenses up to that month, including opening
  balance from last FY), the late payment fine is WAIVED (Rs 0).
- On-Time Payment: If payment was received in the previous month, the fine is Rs 0.

Pre-conditions:
---------------
1. Workbook Structure:
   The target society financial workbook MUST exist and contain paired monthly collection and
   expense sheets (e.g., 'Apr2026-COLLECTION' and 'May2026-EXPENSE').

2. Collection Sheet Structure:
   Each '<month>-COLLECTION' sheet MUST contain flat numbers in Column A (1) and payment amount cells
   (Columns 3, 5, 7, 9) / 'Total' column indicating the total maintenance received for that flat in that month.

3. Expense Sheet Structure:
   Each '<month>-EXPENSE' sheet header row (Row 2) MUST contain a column named 'LATE PAYMENT FINE'
   and a column named 'TOTAL EXPENSE TO BE PAID'.

4. File Lock / Write Access:
   The target society financial workbook MUST NOT be open in Microsoft Excel or locked by another application.

Key Configurations & Assumptions:
---------------------------------
- DEFAULT_FINE_PER_MONTH: Rs 1,000 per month of non-payment.
- Unpaid Determination: A flat is considered unpaid in a collection month if its 'Total' cell value
  and payment amount cells (Columns C, E, G, I) are None, empty, or 0.

CLI Usage:
----------
1. Basic Usage (uses default active workbook from db/workbooks.json):
   python report_builder/update_late_payment_fine.py

2. Dry Run (preview changes without modifying the workbook):
   python report_builder/update_late_payment_fine.py --dry-run

3. Explicit Workbook Path:
   python report_builder/update_late_payment_fine.py "db/accounts/2026-2027-INCOME-EXPENDITURE-ACCOUNT-12.10.26-gold.xlsx"

4. Custom Fine Amount (e.g. Rs 500 per month):
   python report_builder/update_late_payment_fine.py "path/to/workbook.xlsx" --fine 500

5. Help Menu:
   python report_builder/update_late_payment_fine.py --help

Exit Codes:
-----------
  0: Success (workbook updated successfully)
  1: Failure (missing file, missing sheet/column, permission error)
"""

import os
import re
import ast
import sys
import json
import shutil
import operator
import argparse
from datetime import datetime
from pathlib import Path
from collections import defaultdict
import openpyxl
from openpyxl.utils import get_column_letter

# Project Root and Default Configuration
PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKBOOKS_JSON = PROJECT_ROOT / "db" / "workbooks.json"
DEFAULT_FINE_PER_MONTH = 1000  # Rs 1,000 flat fine for missed payment in previous month

from enum import Enum

class LateFineReason(str, Enum):
    NONE = ""
    MISSED_PAYMENT = "Missed"
    CUMULATIVE_DEFICIT = "Past Dues"



def normalize_flat(flat):
    """Normalize flat identifiers to consistent uppercase standard (e.g. F1, G16, CH)."""
    if flat is None:
        return ""
    flat = str(flat).strip().upper()
    mapping = {
        'C H': 'CH',
        'C GYM': 'GYM',
        'CBR': 'BSMT'
    }
    flat = mapping.get(flat, flat.replace(" ", ""))
    flat = re.sub(r'^([A-Z])0+(\d+)$', r'\1\2', flat)
    return flat

def get_active_workbook_path():
    """Retrieve default active financial workbook path from db/workbooks.json."""
    if not WORKBOOKS_JSON.exists():
        print(f"Error: workbooks.json not found at {WORKBOOKS_JSON}")
        return None
    with open(WORKBOOKS_JSON, 'r', encoding='utf-8') as f:
        data = json.load(f)
    
    for fy_key in ["2026-27", "2025-26"]:
        if fy_key in data and "workbook" in data[fy_key]:
            wb_rel = data[fy_key]["workbook"]
            wb_path = PROJECT_ROOT / wb_rel
            if wb_path.exists():
                return wb_path
    
    for fy_key, cfg in data.items():
        if isinstance(cfg, dict) and "workbook" in cfg:
            wb_path = PROJECT_ROOT / cfg["workbook"]
            if wb_path.exists():
                return wb_path
    return None

def find_sheet(wb, candidates):
    """Find sheet name in workbook matching candidate list."""
    for cand in candidates:
        if cand in wb.sheetnames:
            return cand
    return None

def parse_fy_months_from_sheetnames(sheetnames):
    """Detect start year and return full 12-month FY sequence (April to March) as (month, year) tuples."""
    years = sorted({int(y) for s in sheetnames for y in re.findall(r'\d{4}', s)})
    if not years:
        start_year = datetime.now().year
    else:
        start_year = years[0]
    
    seq = [(m, start_year) for m in range(4, 13)] + [(m, start_year + 1) for m in range(1, 4)]
    return seq

def is_flat_paid_in_collection_row(ws_c, row_idx, total_col_idx):
    """Determine if maintenance payment was received for flat in collection sheet row."""
    total_val = ws_c.cell(row=row_idx, column=total_col_idx).value
    
    # 1. Check direct numeric total cell value if available
    if isinstance(total_val, (int, float)):
        return total_val > 0

    # 2. If Total cell contains formula string or None, inspect payment amount columns (3, 5, 7, 9)
    pmt_sum = 0.0
    for col_idx in (3, 5, 7, 9):
        val = ws_c.cell(row=row_idx, column=col_idx).value
        if isinstance(val, (int, float)) and val > 0:
            pmt_sum += float(val)
        elif isinstance(val, str):
            clean_str = re.sub(r'[^0-9.]', '', val.strip())
            if clean_str:
                try:
                    num = float(clean_str)
                    if num > 0:
                        pmt_sum += num
                except ValueError:
                    pass
    
    return pmt_sum > 0

def ensure_total_expense_formulas(wb):
    """
    Ensure the formula in 'TOTAL EXPENSE TO BE PAID' column includes all expense heads
    (from Column 10/J up to the LATE PAYMENT FINE column) across all EXPENSE sheets.

    :param wb: openpyxl Workbook object
    :return: int number of formula cells updated
    """
    formula_updates = 0
    non_flat_ids = {"TOTAL", "CH", "GYM", "BSMT", "MPFOWA"}

    for s in wb.sheetnames:
        if 'EXPENSE' in s and s != 'ANNUAL-EXPENSE-DETAILS' and 'INCOME-EXPENSE' not in s:
            ws = wb[s]
            headers = [ws.cell(2, c).value for c in range(1, ws.max_column + 1)]
            
            total_col_idx = None
            for idx, h in enumerate(headers, start=1):
                if h and 'TOTAL EXPENSE TO BE PAID' in str(h).upper():
                    total_col_idx = idx
                    break
            
            if total_col_idx and total_col_idx > 10:
                last_head_col_letter = get_column_letter(total_col_idx - 1)
                
                for r in range(3, ws.max_row + 1):
                    flat_val = ws.cell(r, 1).value
                    flat_id = normalize_flat(flat_val)
                    if not flat_id or flat_id in non_flat_ids:
                        continue

                    # Build Excel sum formula: =SUM(J{r}:{last_head_col_letter}{r})*$B$2
                    target_formula = f"=SUM(J{r}:{last_head_col_letter}{r})*$B$2"
                    curr_formula = str(ws.cell(r, total_col_idx).value or "").strip().upper()

                    if curr_formula != target_formula.upper():
                        ws.cell(r, total_col_idx).value = target_formula
                        formula_updates += 1

    return formula_updates

def ensure_iec_net_formulas(wb):
    """
    Ensure 'COLLECTION - EXPENSE' and 'TOTAL COLLECTION - EXPENSE' formulas in
    INCOME-EXPENSE-CYCLES equal '<COLLECTION>-<EXPENSE>' and '<TOTAL COLLECTION>-<TOTAL EXPENSE>',
    so that LATE PAYMENT FEE (already included in EXPENSE) is not double-counted.

    :param wb: openpyxl Workbook object
    :return: int number of formula cells updated
    """
    if "INCOME-EXPENSE-CYCLES" not in wb.sheetnames:
        return 0

    ws = wb["INCOME-EXPENSE-CYCLES"]
    non_flat_ids = {"TOTAL", "CH", "GYM", "BSMT", "MPFOWA"}

    # Identify monthly (net_col, coll_col, exp_col) triples from Row 2 headers
    col_pairs = []
    for c in range(4, ws.max_column + 1):
        h2 = str(ws.cell(2, c).value or "").strip().upper()
        if h2 == "COLLECTION - EXPENSE":
            h_coll = str(ws.cell(2, c - 3).value or "").strip().upper()
            h_exp = str(ws.cell(2, c - 2).value or "").strip().upper()
            if h_coll == "COLLECTION" and h_exp == "EXPENSE":
                col_pairs.append((c, get_column_letter(c - 3), get_column_letter(c - 2)))

    # Identify summary TOTAL COLLECTION, TOTAL EXPENSE, TOTAL COLLECTION - EXPENSE from Row 1
    tot_coll_col = None
    tot_exp_col = None
    tot_net_col_idx = None
    for c in range(1, ws.max_column + 1):
        h1 = str(ws.cell(1, c).value or "").strip().upper()
        if h1 == "TOTAL COLLECTION":
            tot_coll_col = get_column_letter(c)
        elif h1 == "TOTAL EXPENSE":
            tot_exp_col = get_column_letter(c)
        elif h1 == "TOTAL COLLECTION - EXPENSE":
            tot_net_col_idx = c

    if tot_net_col_idx and tot_coll_col and tot_exp_col:
        col_pairs.append((tot_net_col_idx, tot_coll_col, tot_exp_col))

    if not col_pairs:
        return 0

    formula_updates = 0
    for r in range(3, ws.max_row + 1):
        flat_id = normalize_flat(ws.cell(r, 1).value)
        if not flat_id or flat_id in non_flat_ids:
            continue

        for net_col_idx, coll_letter, exp_letter in col_pairs:
            target_formula = f"={coll_letter}{r}-{exp_letter}{r}"
            curr_formula = str(ws.cell(r, net_col_idx).value or "").strip().upper()
            if curr_formula != target_formula.upper():
                ws.cell(r, net_col_idx).value = target_formula
                formula_updates += 1

    return formula_updates

def get_iec_late_fee_column(ws_iec, curr_m, curr_yr, month_idx):
    """
    Find the 1-based column index in INCOME-EXPENSE-CYCLES for 'LATE PAYMENT FEE'
    corresponding to a given month and year.
    """
    for c in range(1, ws_iec.max_column + 1):
        h2 = str(ws_iec.cell(2, c).value or "").strip().upper()
        if h2 == "LATE PAYMENT FEE":
            for col_hdr in (c - 2, c - 1, c):
                v1 = ws_iec.cell(1, col_hdr).value
                if isinstance(v1, datetime):
                    if v1.year == curr_yr and v1.month == curr_m:
                        return c
                elif isinstance(v1, str):
                    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%b %Y", "%B %Y"):
                        try:
                            dt_parsed = datetime.strptime(v1.strip(), fmt)
                            if dt_parsed.year == curr_yr and dt_parsed.month == curr_m:
                                return c
                        except ValueError:
                            pass

    # Fallback to standard 4-column layout starting at Col 7 (Apr:7, May:11, Jun:15...)
    col_candidate = 7 + month_idx * 4
    if col_candidate <= ws_iec.max_column:
        h2 = str(ws_iec.cell(2, col_candidate).value or "").strip().upper()
        if "LATE PAYMENT" in h2:
            return col_candidate

    return None

def _is_formula(val):
    """Return True if cell value is an Excel formula string."""
    return isinstance(val, str) and val.strip().startswith("=")


_SAFE_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_SAFE_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _eval_simple_arithmetic_formula(formula):
    """Evaluate a literal arithmetic Excel formula (e.g. '=1000+7500'); return None if non-literal."""
    if not _is_formula(formula):
        return None
    expr = formula.strip()[1:].strip()
    if not expr:
        return None
    try:
        node = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def _eval(n):
        if isinstance(n, ast.Expression):
            return _eval(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
            return float(n.value)
        if isinstance(n, ast.BinOp) and type(n.op) in _SAFE_BIN_OPS:
            return _SAFE_BIN_OPS[type(n.op)](_eval(n.left), _eval(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _SAFE_UNARY_OPS:
            return _SAFE_UNARY_OPS[type(n.op)](_eval(n.operand))
        raise ValueError("Unsupported formula node")

    try:
        return float(_eval(node))
    except Exception:
        return None


def _resolve_actual_fine_value(ws_e_data, row_idx, col_idx, raw_val):
    """Resolve the numeric fine value from a monthly EXPENSE cell (plain number or formula)."""
    if _is_formula(raw_val):
        if ws_e_data is not None:
            raw_cached = ws_e_data.cell(row=row_idx, column=col_idx).value
            if raw_cached is not None:
                cached = _parse_plain_number(raw_cached)
                if cached is not None:
                    return cached
        return _eval_simple_arithmetic_formula(raw_val)
    return _parse_plain_number(raw_val)


def _parse_plain_number(val):
    """
    Parse a plain numeric cell value (int/float or simple numeric string).
    Returns None for formulas or non-numeric strings instead of stripping operators.
    """
    if val is None or isinstance(val, bool):
        return 0.0 if val is None else None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return 0.0
        if s.startswith("="):
            return None
        try:
            return float(s.replace(",", ""))
        except ValueError:
            return None
    return None


def _should_preserve_manual_fine(existing_val, fine_per_month):
    """
    Preserve existing LATE PAYMENT FINE cell if it contains a formula (e.g. '=1000+7500')
    or a custom non-standard numeric amount (e.g. 7500 instead of 0 or fine_per_month).
    """
    if _is_formula(existing_val):
        return True
    parsed = _parse_plain_number(existing_val)
    if parsed is None:
        return True
    return parsed != 0.0 and parsed != float(fine_per_month)


def _create_backup(wb_path):
    """Create a timestamped backup of wb_path inside a 'backups' sibling folder."""
    backups_dir = wb_path.parent / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = backups_dir / f"{wb_path.stem}.backup.{ts}{wb_path.suffix}"
    shutil.copy2(wb_path, backup_path)
    return backup_path


def _refresh_excel_cache(wb_path):
    """Evaluate all formulas and refresh cached values via an isolated Excel COM instance."""
    if sys.platform != "win32":
        return False
    excel = None
    wb_com = None
    try:
        import win32com.client
        excel = win32com.client.DispatchEx("Excel.Application")
        excel.Visible = False
        excel.DisplayAlerts = False
        wb_com = excel.Workbooks.Open(str(wb_path.resolve()))
        excel.CalculateFull()
        wb_com.Save()
        return True
    except Exception as exc:
        print(f"Warning: Could not refresh Excel formula cache via COM for '{wb_path.name}': {exc}", file=sys.stderr)
        return False
    finally:
        if wb_com is not None:
            try:
                wb_com.Close(SaveChanges=False)
            except Exception:
                pass
        if excel is not None:
            try:
                excel.Quit()
            except Exception:
                pass


def update_late_payment_fines(
    workbook_path,
    fine_per_month=DEFAULT_FINE_PER_MONTH,
    as_of_date=None,
    dry_run=False,
    create_backup=True,
):
    """
    Inspect immediately preceding month collection sheet and update LATE PAYMENT FINE in expense sheets.
    Does NOT update late payment fines for the current month or future months beyond as_of_date,
    as collection amounts received in current month are for the previous month.
    Waives late payment fine if flat has excess amount paid (cumulative collections >= cumulative expenses).
    Preserves manual formulas or custom fine amounts in LATE PAYMENT FINE without overwriting them.
    Also ensures formulas in TOTAL EXPENSE TO BE PAID include LATE PAYMENT FINE across all expense sub-sheets,
    synchronizes LATE PAYMENT FEE into INCOME-EXPENSE-CYCLES, and ensures net collection-expense formulas in
    INCOME-EXPENSE-CYCLES do not subtract LATE PAYMENT FEE a second time.

    :param workbook_path: Path to Excel financial workbook.
    :param fine_per_month: Late fee for missed payment in previous month (default: Rs 1000).
    :param as_of_date: Reference cutoff date string in 'YYYY-MM' format (default: current month).
    :param dry_run: If True, compute and report changes without modifying or saving the workbook.
    :param create_backup: If True, save a timestamped backup copy before overwriting the workbook.
    :return: bool success
    """
    wb_path = Path(workbook_path)
    if not wb_path.exists() and not wb_path.is_absolute():
        alt_path = PROJECT_ROOT / workbook_path
        if alt_path.exists():
            wb_path = alt_path

    if not wb_path.exists():
        print(f"Error: Workbook file not found: {wb_path}")
        return False

    if as_of_date:
        try:
            dt = datetime.strptime(as_of_date, "%Y-%m")
            as_of_yr, as_of_m = dt.year, dt.month
        except ValueError:
            print(f"Error: Invalid --as-of date format '{as_of_date}'. Expected YYYY-MM.")
            return False
    else:
        now = datetime.now()
        as_of_yr, as_of_m = now.year, now.month

    print(f"Opening workbook: {wb_path.name}")
    print(f"Late fine calculation cutoff month: {as_of_yr}-{as_of_m:02d} (Current & future months skipped)")

    try:
        wb = openpyxl.load_workbook(wb_path)
        wb_data = openpyxl.load_workbook(wb_path, data_only=True)
    except PermissionError:
        print(f"Error: Permission denied opening '{wb_path.name}'. Ensure file is closed in Excel.")
        return False

    month_seq = parse_fy_months_from_sheetnames(wb.sheetnames)
    updates_total = 0
    iec_updates_total = 0
    sheet_summaries = []
    non_flat_ids = {"TOTAL", "CH", "GYM", "BSMT", "MPFOWA"}

    ws_iec = wb['INCOME-EXPENSE-CYCLES'] if 'INCOME-EXPENSE-CYCLES' in wb.sheetnames else None
    iec_flat_rows = {}
    if ws_iec:
        for r in range(3, ws_iec.max_row + 1):
            fid = normalize_flat(ws_iec.cell(r, 1).value)
            if fid and fid not in non_flat_ids:
                iec_flat_rows[fid] = r

    # Load carryover balance from INCOME-EXPENSE-CYCLES ('Balance from last FY year')
    carryover_balances = {}
    if 'INCOME-EXPENSE-CYCLES' in wb_data.sheetnames:
        ws_iec_data = wb_data['INCOME-EXPENSE-CYCLES']
        row1 = [ws_iec_data.cell(1, col).value for col in range(1, ws_iec_data.max_column + 1)]
        bal_col_idx = 4
        for idx_c, val in enumerate(row1, start=1):
            if val and 'BALANCE FROM LAST FY YEAR' in str(val).upper():
                bal_col_idx = idx_c
                break
        for r in range(3, ws_iec_data.max_row + 1):
            flat_val = ws_iec_data.cell(row=r, column=1).value
            flat_id = normalize_flat(flat_val)
            if not flat_id or flat_id in non_flat_ids:
                continue
            bal_val = ws_iec_data.cell(row=r, column=bal_col_idx).value
            if isinstance(bal_val, (int, float)):
                carryover_balances[flat_id] = float(bal_val)

    cum_collections = defaultdict(float)
    cum_expenses = defaultdict(float)
    monthly_missed_status = defaultdict(dict)

    # Pre-read all monthly collection and expense totals from wb_data
    monthly_colls = defaultdict(lambda: defaultdict(float))
    monthly_exps = defaultdict(lambda: defaultdict(float))

    for m, yr in month_seq:
        dt_m = datetime(yr, m, 1)
        m_abbr, m_full = dt_m.strftime('%b'), dt_m.strftime('%B')
        coll_sname = find_sheet(wb_data, [f"{m_abbr}{yr}-COLLECTION", f"{m_full}{yr}-COLLECTION"])
        exp_sname = find_sheet(wb_data, [f"{m_abbr}{yr}-EXPENSE", f"{m_full}{yr}-EXPENSE"])

        if coll_sname:
            ws_c = wb_data[coll_sname]
            t_col = 11
            header_c = [str(ws_c.cell(1, c).value).strip().upper() if ws_c.cell(1, c).value else "" for c in range(1, ws_c.max_column + 1)]
            if "TOTAL" in header_c:
                t_col = header_c.index("TOTAL") + 1
            for r in range(2, ws_c.max_row + 1):
                fid = normalize_flat(ws_c.cell(r, 1).value)
                if fid and fid not in non_flat_ids:
                    amt = 0.0
                    t_val = ws_c.cell(r, t_col).value
                    if isinstance(t_val, (int, float)):
                        amt = float(t_val)
                    else:
                        for c_idx in (3, 5, 7, 9):
                            v = ws_c.cell(r, c_idx).value
                            if isinstance(v, (int, float)):
                                amt += float(v)
                    monthly_colls[(m, yr)][fid] = amt

        if exp_sname:
            ws_e = wb_data[exp_sname]
            tot_exp_col = 19
            header_e = [str(ws_e.cell(2, c).value).strip().upper() if ws_e.cell(2, c).value else "" for c in range(1, ws_e.max_column + 1)]
            for c_idx, h in enumerate(header_e, start=1):
                if "TOTAL EXPENSE TO BE PAID" in h:
                    tot_exp_col = c_idx
                    break

            for r in range(3, ws_e.max_row + 1):
                fid = normalize_flat(ws_e.cell(r, 1).value)
                if fid and fid not in non_flat_ids:
                    e_val = ws_e.cell(r, tot_exp_col).value
                    if e_val is None or not isinstance(e_val, (int, float)):
                        raise ValueError(
                            f"Null or missing cached formula value for 'TOTAL EXPENSE TO BE PAID' in workbook '{wb_path.name}', "
                            f"sheet '{exp_sname}', flat '{fid}'. Please open the workbook in Excel, save it, close it, and re-run."
                        )
                    monthly_exps[(m, yr)][fid] = float(e_val)

    try:
        # Iterate sequentially through FY months
        for idx in range(len(month_seq)):
            curr_m, curr_yr = month_seq[idx]
            dt_curr = datetime(curr_yr, curr_m, 1)
            curr_abbr = dt_curr.strftime('%b')
            curr_full = dt_curr.strftime('%B')

            collection_sheet_name = find_sheet(wb_data, [f"{curr_abbr}{curr_yr}-COLLECTION", f"{curr_full}{curr_yr}-COLLECTION"])
            expense_sheet_name = find_sheet(wb_data, [f"{curr_abbr}{curr_yr}-EXPENSE", f"{curr_full}{curr_yr}-EXPENSE"])

            # 1. Process late fee application for current month's EXPENSE sheet
            if expense_sheet_name and expense_sheet_name in wb.sheetnames:
                is_current = (curr_yr, curr_m) == (as_of_yr, as_of_m)
                is_future = (curr_yr, curr_m) > (as_of_yr, as_of_m)
                is_first_two_months = (idx < 2)  # April and May get 0 fine under 2-month grace rule
                skip_late_fee = is_current or is_future or is_first_two_months

                prev_month_missed = {}
                has_collection_data = False
                prev_collection_sheet_name = None

                if idx > 0:
                    prev_m, prev_yr = month_seq[idx - 1]
                    dt_prev = datetime(prev_yr, prev_m, 1)
                    prev_abbr = dt_prev.strftime('%b')
                    prev_full = dt_prev.strftime('%B')
                    prev_collection_sheet_name = find_sheet(wb_data, [f"{prev_abbr}{prev_yr}-COLLECTION", f"{prev_full}{prev_yr}-COLLECTION"])

                    if prev_collection_sheet_name:
                        ws_pc = wb_data[prev_collection_sheet_name]
                        total_col_idx = 11
                        header_c = [str(ws_pc.cell(1, col).value).strip().upper() if ws_pc.cell(1, col).value else "" for col in range(1, ws_pc.max_column + 1)]
                        if "TOTAL" in header_c:
                            total_col_idx = header_c.index("TOTAL") + 1

                        for r in range(2, ws_pc.max_row + 1):
                            flat_val = ws_pc.cell(row=r, column=1).value
                            flat_id = normalize_flat(flat_val)
                            if not flat_id or flat_id in non_flat_ids:
                                continue

                            paid = is_flat_paid_in_collection_row(ws_pc, r, total_col_idx)
                            prev_month_missed[flat_id] = not paid
                            monthly_missed_status[flat_id][idx - 1] = not paid
                            if paid:
                                has_collection_data = True

                ws_e = wb[expense_sheet_name]
                ws_e_data = wb_data[expense_sheet_name] if expense_sheet_name in wb_data.sheetnames else None
                header_e = [str(ws_e.cell(2, col).value).strip().upper() if ws_e.cell(2, col).value else "" for col in range(1, ws_e.max_column + 1)]

                if "LATE PAYMENT FINE" in header_e:
                    fine_col_idx = header_e.index("LATE PAYMENT FINE") + 1
                    
                    iec_late_col_idx = None
                    if ws_iec:
                        iec_late_col_idx = get_iec_late_fee_column(ws_iec, curr_m, curr_yr, idx)

                    if "LATE PAYMENT FINE REASON" in header_e:
                        reason_col_idx = header_e.index("LATE PAYMENT FINE REASON") + 1
                    else:
                        reason_col_idx = len(header_e) + 1
                        ws_e.cell(row=2, column=reason_col_idx).value = "LATE PAYMENT FINE REASON"

                    sheet_updates = 0
                    flagged_in_sheet = []
                    waived_in_sheet = []
                    preserved_in_sheet = []

                    for r in range(3, ws_e.max_row + 1):
                        flat_val = ws_e.cell(row=r, column=1).value
                        flat_id = normalize_flat(flat_val)
                        if not flat_id or flat_id in non_flat_ids:
                            continue

                        if skip_late_fee or not has_collection_data:
                            fine_amount = 0
                            reason_str = LateFineReason.NONE.value
                        else:
                            paid_prev = not prev_month_missed.get(flat_id, True)
                            net_pos = cum_collections[flat_id] - cum_expenses[flat_id]
                            
                            # Count trailing streak of consecutive missed months in current FY
                            consecutive_missed_count = 0
                            for prev_i in range(idx - 1, -1, -1):
                                if monthly_missed_status[flat_id].get(prev_i, False):
                                    consecutive_missed_count += 1
                                else:
                                    break
                            
                            if net_pos < 0 and consecutive_missed_count >= 2:
                                fine_amount = fine_per_month
                                reason_str = LateFineReason.MISSED_PAYMENT.value if not paid_prev else LateFineReason.CUMULATIVE_DEFICIT.value
                                flagged_in_sheet.append((flat_id, fine_amount, net_pos, paid_prev, reason_str))
                            else:
                                fine_amount = 0
                                reason_str = LateFineReason.NONE.value
                                waived_in_sheet.append((flat_id, net_pos, paid_prev))



                        fine_cell = ws_e.cell(row=r, column=fine_col_idx)
                        reason_cell = ws_e.cell(row=r, column=reason_col_idx)

                        existing_val = fine_cell.value
                        if _should_preserve_manual_fine(existing_val, fine_per_month):
                            preserved_in_sheet.append((flat_id, existing_val, fine_amount))
                            actual_fine = _resolve_actual_fine_value(ws_e_data, r, fine_col_idx, existing_val)
                        else:
                            existing_num = _parse_plain_number(existing_val)
                            fine_changed = (existing_num != float(fine_amount))
                            reason_changed = (str(reason_cell.value or "") != reason_str)

                            if fine_changed or reason_changed:
                                fine_cell.value = fine_amount
                                reason_cell.value = reason_str
                                sheet_updates += 1
                                updates_total += 1
                            actual_fine = float(fine_amount)

                        # Sync actual EXPENSE 'LATE PAYMENT FINE' into INCOME-EXPENSE-CYCLES 'LATE PAYMENT FEE'
                        if ws_iec and iec_late_col_idx and flat_id in iec_flat_rows and actual_fine is not None:
                            iec_r = iec_flat_rows[flat_id]
                            iec_cell = ws_iec.cell(row=iec_r, column=iec_late_col_idx)
                            existing_iec_val = iec_cell.value
                            if not _is_formula(existing_iec_val):
                                if actual_fine > 0:
                                    target_iec_val = int(actual_fine) if float(actual_fine).is_integer() else actual_fine
                                else:
                                    target_iec_val = None

                                iec_changed = False
                                if target_iec_val is None:
                                    if existing_iec_val is not None:
                                        iec_changed = True
                                else:
                                    existing_iec_num = _parse_plain_number(existing_iec_val)
                                    if existing_iec_num != float(target_iec_val):
                                        iec_changed = True

                                if iec_changed:
                                    iec_cell.value = target_iec_val
                                    iec_updates_total += 1

                    sheet_summaries.append((expense_sheet_name, prev_collection_sheet_name, sheet_updates, flagged_in_sheet, waived_in_sheet, preserved_in_sheet, is_current, is_future, has_collection_data))


            # 2. Accumulate current month collections & expenses into running cumulative totals for subsequent months
            all_flats = set(list(monthly_colls[(curr_m, curr_yr)].keys()) + list(monthly_exps[(curr_m, curr_yr)].keys()))
            for fid in all_flats:
                cum_collections[fid] += monthly_colls[(curr_m, curr_yr)][fid]
                cum_expenses[fid] += monthly_exps[(curr_m, curr_yr)][fid]

        wb_data.close()

        # 4. Ensure all TOTAL EXPENSE TO BE PAID formulas include LATE PAYMENT FINE
        formula_updates = ensure_total_expense_formulas(wb)

        # 5. Ensure INCOME-EXPENSE-CYCLES net formulas do not double-count LATE PAYMENT FEE
        iec_formula_updates = ensure_iec_net_formulas(wb)

        has_changes = (
            updates_total > 0
            or iec_updates_total > 0
            or formula_updates > 0
            or iec_formula_updates > 0
        )

        if dry_run:
            print(f"\n[DRY RUN] No changes written to '{wb_path.name}'.")
            print(f"Planned EXPENSE Late Payment Fine updates: {updates_total}")
            print(f"Planned INCOME-EXPENSE-CYCLES Late Payment Fee updates: {iec_updates_total}")
            print(f"Planned EXPENSE formula updates: {formula_updates}")
            print(f"Planned INCOME-EXPENSE-CYCLES net formula updates: {iec_formula_updates}\n")
        elif has_changes:
            try:
                if create_backup:
                    backup_path = _create_backup(wb_path)
                    print(f"\nCreated backup: '{backup_path}'")
                wb.save(wb_path)
                print(f"Successfully saved updated workbook: '{wb_path.name}'")
                print(f"Total EXPENSE Late Payment Fine updates applied: {updates_total}")
                print(f"Total INCOME-EXPENSE-CYCLES Late Payment Fee updates applied: {iec_updates_total}")
                print(f"Total EXPENSE formula updates applied: {formula_updates}")
                print(f"Total INCOME-EXPENSE-CYCLES net formula updates applied: {iec_formula_updates}\n")

                if _refresh_excel_cache(wb_path):
                    print(f"Successfully evaluated and refreshed formula cache via Excel COM for '{wb_path.name}'.\n")
            except PermissionError:
                print(f"Error: Could not save '{wb_path.name}'. File is locked/open in Excel.")
                return False
        else:
            print("\nNo updates were required.\n")

        for sheet_name, col_name, count, flagged, waived, preserved, is_curr, is_fut, has_data in sheet_summaries:
            print(f"--- Sheet: {sheet_name} (Based on {col_name or 'N/A'}) ---")
            if is_curr:
                print("  Skipped: Current month (collections still underway for previous month).")
            elif is_fut:
                print("  Skipped: Future month beyond cutoff date.")
            elif not has_data:
                print("  Skipped: Previous month has no recorded collection data.")
            else:
                if flagged:
                    print(f"  {'Flat':<8} | {'Prev Payment':<15} | {'Net Position (Rs)':<20} | {'Late Fine (Rs)':<15} | {'Enum Reason':<20}")
                    print("  " + "-" * 92)
                    for fid, fine, net, paid_prev, reason_str in flagged:
                        pmt_str = "PAID" if paid_prev else "MISSED"
                        print(f"  {fid:<8} | {pmt_str:<15} | Rs {net:<17,.2f} | Rs {fine:<13,d} | {reason_str:<20}")
                if preserved:
                    print(f"\n  [PRESERVED - Manual / Compound Fine]")
                    for fid, existing_val, auto_fine in preserved:
                        print(f"  {fid:<8} | Existing: {existing_val!r} (Automated calc: Rs {auto_fine})")
                if waived:
                    print(f"\n  [WAIVED - No Net Dues / Excess Credit]")
                    print(f"  {'Flat':<8} | {'Prev Payment':<15} | {'Net Position (Rs)':<20} | {'Late Fine (Rs)':<15}")
                    print("  " + "-" * 70)
                    for fid, net, paid_prev in waived:
                        pmt_str = "PAID" if paid_prev else "MISSED"
                        print(f"  {fid:<8} | {pmt_str:<15} | +Rs {net:<16,.2f} | Rs 0 (WAIVED)")
                if not flagged and not waived and not preserved:
                    print("  No late payment fines applicable (All flats have positive credit balance).")
            print()
        return True
    finally:
        wb.close()



def main():
    parser = argparse.ArgumentParser(description="Update LATE PAYMENT FINE column in expense sheets based on 1-month lookback collection status.")
    parser.add_argument(
        "accounts_file",
        nargs="?",
        default=None,
        help="Path to the society financial accounts Excel workbook file."
    )
    parser.add_argument(
        "--fine", "-f",
        type=int,
        default=DEFAULT_FINE_PER_MONTH,
        help=f"Late payment fine amount for missed payment in previous month in Rupees (default: Rs {DEFAULT_FINE_PER_MONTH})."
    )
    parser.add_argument(
        "--as-of", "-a",
        default=None,
        help="Reference cutoff month in YYYY-MM format (e.g. 2026-08). Defaults to current month."
    )
    parser.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="Preview planned updates without modifying or saving the workbook."
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip creating a timestamped backup copy before saving."
    )
    args = parser.parse_args()

    wb_path = args.accounts_file
    if wb_path is None:
        wb_path = get_active_workbook_path()
        if wb_path is None:
            print("Error: Could not resolve default workbook path from db/workbooks.json")
            sys.exit(1)

    success = update_late_payment_fines(
        wb_path,
        fine_per_month=args.fine,
        as_of_date=args.as_of,
        dry_run=args.dry_run,
        create_backup=not args.no_backup,
    )
    sys.exit(0 if success else 1)

if __name__ == "__main__":
    main()
