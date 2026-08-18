"""Write an extracted statement into the Excel template.

The template's own layout is authoritative: its 54 TranType rows x 2 reporting
periods are never reordered, renamed or added to. Only column F (Amount) and the
identifying columns A-C are filled in, so downstream consumers of the workbook
see exactly the shape they already expect.
"""

from __future__ import annotations

import os
import re
from typing import Dict, List, Optional, Sequence, Tuple

from openpyxl import load_workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from .extractor import Statement
from .matcher import normalize

HEADER_ALIASES = {
    "account number": "account",
    "account no": "account",
    "account": "account",
    "custodian": "custodian",
    "bank": "custodian",
    "report date": "report_date",
    "date": "report_date",
    "reporting period": "period",
    "period": "period",
    "trantype": "trantype",
    "tran type": "trantype",
    "transaction type": "trantype",
    "amount": "amount",
    "value": "amount",
}


class TemplateError(RuntimeError):
    pass


def _find_header_row(ws, max_scan: int = 10) -> Tuple[int, Dict[str, int]]:
    """Locate the header row and map logical names onto column indices."""
    for row_index in range(1, min(max_scan, ws.max_row) + 1):
        mapping: Dict[str, int] = {}
        for cell in ws[row_index]:
            if not isinstance(cell.value, str):
                continue
            key = HEADER_ALIASES.get(normalize(cell.value))
            if key and key not in mapping:
                mapping[key] = cell.column
        if {"period", "trantype", "amount"} <= set(mapping):
            return row_index, mapping
    raise TemplateError(
        "Could not find a header row with 'Reporting Period', 'TranType' and "
        "'Amount' columns in the template.")


def _canonical_period(text: str, period_synonyms: Dict[str, List[str]]) -> str:
    """Map whatever the template calls a period onto the canonical name."""
    norm = normalize(text or "")
    for canonical, variants in period_synonyms.items():
        if norm == normalize(canonical):
            return canonical
        for v in variants:
            if norm == normalize(v):
                return canonical
    return text or ""


def _fill_sheet(ws, statement: Statement, *, config: dict,
                account_number: Optional[str] = None,
                custodian: Optional[str] = None,
                report_date: Optional[int] = None,
                numeric: bool = False,
                keep_existing: bool = False) -> dict:
    """Fill one worksheet in place from one account. Shared by both writers."""
    header_row, cols = _find_header_row(ws)

    period_synonyms = config.get("period_synonyms", {})
    known_tran_types = {normalize(k): k for k in config.get("tran_types", {})}

    account = account_number or statement.account_number
    cust = custodian or statement.custodian
    date_value = report_date or statement.report_date

    filled = 0
    dashes = 0
    blanks = 0
    unknown_rows: List[str] = []

    for row_index in range(header_row + 1, ws.max_row + 1):
        tran_cell = ws.cell(row=row_index, column=cols["trantype"])
        period_cell = ws.cell(row=row_index, column=cols["period"])
        if not tran_cell.value or not period_cell.value:
            continue

        tran_type = str(tran_cell.value).strip()
        period = _canonical_period(str(period_cell.value), period_synonyms)

        # Identifying columns follow the same rule as the amounts: write what
        # this statement says, clear what it does not. Leaving the template's own
        # placeholder would label the sheet with the wrong bank or account.
        for key, value in (("account", account), ("custodian", cust),
                           ("report_date", date_value)):
            if key in cols and (value is not None or not keep_existing):
                ws.cell(row=row_index, column=cols[key]).value = value

        amount = statement.amount(period, tran_type)
        if amount is None:
            # Tolerate small spelling differences between template and config.
            canonical = known_tran_types.get(normalize(tran_type))
            if canonical:
                amount = statement.amount(period, canonical)
        cell = ws.cell(row=row_index, column=cols["amount"])
        if amount is None:
            # The template ships with example figures from another statement.
            # Leaving them in place would silently mix two statements' data in
            # one workbook, so every row this PDF did not supply is cleared.
            if not keep_existing:
                cell.value = None
            blanks += 1
            unknown_rows.append(f"{period} | {tran_type}")
            continue

        if amount.is_dash or amount.value is None:
            cell.value = "-"
            dashes += 1
        elif numeric:
            cell.value = float(amount.value)
            cell.number_format = "#,##0.00"
            filled += 1
        else:
            cell.value = amount.excel_text()
            filled += 1

    return {"filled": filled, "dashes": dashes, "blank": blanks,
            "unfilled_rows": unknown_rows}


def write_statement(statement: Statement, template_path: str, output_path: str, *,
                    config: dict, account_number: Optional[str] = None,
                    custodian: Optional[str] = None,
                    report_date: Optional[int] = None,
                    numeric: bool = False,
                    extra_sheets: bool = True,
                    keep_existing: bool = False,
                    sheet_name: Optional[str] = None) -> dict:
    """Fill the template with a single account and save it to *output_path*."""
    if os.path.abspath(template_path) == os.path.abspath(output_path):
        raise TemplateError("Refusing to overwrite the template; choose a different --out path.")

    wb = load_workbook(template_path)
    ws = wb[sheet_name] if sheet_name else wb[wb.sheetnames[0]]
    report = _fill_sheet(ws, statement, config=config, account_number=account_number,
                         custodian=custodian, report_date=report_date,
                         numeric=numeric, keep_existing=keep_existing)

    if extra_sheets:
        _write_holdings(wb, [statement])
        _write_unmapped(wb, [statement])
        _write_audit(wb, [statement])

    wb.save(output_path)
    report["output"] = output_path
    return report


def write_combined(statements: Sequence[Statement], template_path: str, output_path: str, *,
                   config: dict, account_number: Optional[str] = None,
                   custodian: Optional[str] = None,
                   report_date: Optional[int] = None,
                   numeric: bool = False,
                   extra_sheets: bool = True,
                   sheet_name: Optional[str] = None) -> dict:
    """Write several accounts into one workbook, stacked.

    The template's block of TranType rows is repeated once per account, in the
    template's own order. Column A tells the accounts apart, which is what it is
    there for.
    """
    if os.path.abspath(template_path) == os.path.abspath(output_path):
        raise TemplateError("Refusing to overwrite the template; choose a different --out path.")
    if not statements:
        raise TemplateError("No statements to write.")

    wb = load_workbook(template_path)
    ws = wb[sheet_name] if sheet_name else wb[wb.sheetnames[0]]
    header_row, cols = _find_header_row(ws)
    period_synonyms = config.get("period_synonyms", {})

    # Capture the template's row skeleton before clearing it.
    skeleton: List[Tuple[str, str]] = []
    for row_index in range(header_row + 1, ws.max_row + 1):
        tran = ws.cell(row=row_index, column=cols["trantype"]).value
        period = ws.cell(row=row_index, column=cols["period"]).value
        if tran and period:
            skeleton.append((str(period), str(tran).strip()))
    if not skeleton:
        raise TemplateError("The template has no TranType rows to repeat.")

    if ws.max_row > header_row:
        ws.delete_rows(header_row + 1, ws.max_row - header_row)

    filled = dashes = blanks = 0
    out_row = header_row
    for statement in statements:
        # In a combined workbook column A is the only thing separating one
        # account's rows from the next, so it always gets a value - falling back
        # to a positional label when the statement never printed an identifier.
        account = (account_number or statement.account_number
                   or statement.account_name or statement.account_label)
        cust = custodian or statement.custodian
        date_value = report_date or statement.report_date

        for period_raw, tran_type in skeleton:
            out_row += 1
            period = _canonical_period(period_raw, period_synonyms)
            if "account" in cols:
                ws.cell(row=out_row, column=cols["account"]).value = account
            if "custodian" in cols:
                ws.cell(row=out_row, column=cols["custodian"]).value = cust
            if "report_date" in cols:
                ws.cell(row=out_row, column=cols["report_date"]).value = date_value
            ws.cell(row=out_row, column=cols["period"]).value = period_raw
            ws.cell(row=out_row, column=cols["trantype"]).value = tran_type

            amount = statement.amount(period, tran_type)
            cell = ws.cell(row=out_row, column=cols["amount"])
            if amount is None:
                blanks += 1
            elif amount.is_dash or amount.value is None:
                cell.value = "-"
                dashes += 1
            elif numeric:
                cell.value = float(amount.value)
                cell.number_format = "#,##0.00"
                filled += 1
            else:
                cell.value = amount.excel_text()
                filled += 1

    if extra_sheets:
        _write_holdings(wb, statements)
        _write_unmapped(wb, statements)
        _write_audit(wb, statements)

    wb.save(output_path)
    return {"filled": filled, "dashes": dashes, "blank": blanks,
            "output": output_path, "accounts": len(statements), "unfilled_rows": []}


def _fresh_sheet(wb, title: str):
    if title in wb.sheetnames:
        del wb[title]
    return wb.create_sheet(title)


def _write_header(ws, headers: List[str]) -> None:
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)


def _autosize(ws, max_width: int = 60) -> None:
    for column in ws.columns:
        length = max((len(str(c.value)) for c in column if c.value is not None), default=8)
        ws.column_dimensions[get_column_letter(column[0].column)].width = min(length + 2, max_width)


def _account_column(statements: Sequence[Statement]) -> bool:
    """Only label rows with their account when the workbook holds more than one."""
    return len(statements) > 1


def _write_holdings(wb, statements: Sequence[Statement]) -> None:
    if not any(s.holdings for s in statements):
        return
    ws = _fresh_sheet(wb, "Holdings")
    prefix = ["Account"] if _account_column(statements) else []
    _write_header(ws, prefix + ["Description", "Value", "Percent of Account"])
    for statement in statements:
        lead = [statement.account_label] if prefix else []
        for row in statement.holdings:
            ws.append(lead + [row["description"], row["value"], row["percent"]])
    _autosize(ws)


def _write_unmapped(wb, statements: Sequence[Statement]) -> None:
    if not any(s.unmapped for s in statements):
        return
    ws = _fresh_sheet(wb, "Unmapped")
    prefix = ["Account"] if _account_column(statements) else []
    _write_header(ws, prefix + ["Page", "Section", "Label",
                                "Value 1", "Value 2", "Value 3"])
    for statement in statements:
        lead = [statement.account_label] if prefix else []
        for row in statement.unmapped:
            values = (row["values"] + ["", "", ""])[:3]
            ws.append(lead + [row["page"], row["section"], row["label"], *values])
    _autosize(ws)


def _write_audit(wb, statements: Sequence[Statement]) -> None:
    ws = _fresh_sheet(wb, "Audit")
    prefix = ["Account"] if _account_column(statements) else []
    _write_header(ws, prefix + ["TranType", "Matched PDF label", "Line as printed",
                                "Page", "Section", "Score", "This Period", "Year to Date"])
    for statement in statements:
        lead = [statement.account_label] if prefix else []
        for m in statement.matches:
            ws.append(lead + [
                m.tran_type, m.matched_label, m.line_label, m.page, m.section,
                round(m.score, 3),
                m.amounts["This Period"].excel_text() if "This Period" in m.amounts else "",
                m.amounts["Year to Date"].excel_text() if "Year to Date" in m.amounts else "",
            ])

    first = statements[0]
    ws.append([])
    ws.append(["PDF", os.path.basename(first.pdf_path)])
    ws.append(["Source", ", ".join(f"page {i+1}: {s}"
                                   for i, s in enumerate(first.page_sources))])
    ws.append(["Detected period", f"{first.period_start} - {first.period_end}"])
    ws.append(["Accounts found", len(statements)])
    for statement in statements:
        ws.append([f"  account {statement.account_index + 1}", statement.account_label,
                   f"pages {', '.join(str(p) for p in statement.pages)}",
                   f"detected by: {statement.account_reason}"])
    _autosize(ws)


def _sheet_title(statement: Statement, used: set) -> str:
    """A worksheet name Excel will accept: <=31 chars, no []:*?/\\, unique."""
    raw = statement.account_number or statement.account_name or statement.account_label
    title = re.sub(r"[\[\]:*?/\\]+", " ", str(raw)).strip() or statement.account_label
    title = re.sub(r"\s+", " ", title)[:31]
    base, suffix = title, 2
    while title.lower() in used:
        tail = f" ({suffix})"
        title = base[:31 - len(tail)] + tail
        suffix += 1
    used.add(title.lower())
    return title


def write_sheets(statements: Sequence[Statement], template_path: str, output_path: str, *,
                 config: dict, account_number: Optional[str] = None,
                 custodian: Optional[str] = None,
                 report_date: Optional[int] = None,
                 numeric: bool = False,
                 extra_sheets: bool = True,
                 keep_existing: bool = False,
                 sheet_name: Optional[str] = None) -> dict:
    """One workbook, one worksheet per account, each keeping the template's shape.

    The template sheet is duplicated so every account gets the same 54 TranType
    rows x 2 periods in the same order, named after the account it holds.
    """
    if os.path.abspath(template_path) == os.path.abspath(output_path):
        raise TemplateError("Refusing to overwrite the template; choose a different --out path.")
    if not statements:
        raise TemplateError("No statements to write.")

    wb = load_workbook(template_path)
    source = wb[sheet_name] if sheet_name else wb[wb.sheetnames[0]]

    # Duplicate the template sheet once per account before filling any of them.
    sheets = [source]
    for _ in statements[1:]:
        sheets.append(wb.copy_worksheet(source))

    used: set = set()
    totals = {"filled": 0, "dashes": 0, "blank": 0}
    for statement, ws in zip(statements, sheets):
        ws.title = _sheet_title(statement, used)
        report = _fill_sheet(ws, statement, config=config, account_number=account_number,
                             custodian=custodian, report_date=report_date,
                             numeric=numeric, keep_existing=keep_existing)
        for key in totals:
            totals[key] += report[key]

    if extra_sheets:
        _write_holdings(wb, statements)
        _write_unmapped(wb, statements)
        _write_audit(wb, statements)

    wb.save(output_path)
    totals.update({"output": output_path, "accounts": len(statements), "unfilled_rows": []})
    return totals
