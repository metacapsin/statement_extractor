#!/usr/bin/env python3
"""Regression tests.

    python3 tests/test_extractor.py                      # synthetic PDFs only
    python3 tests/test_extractor.py --pdf "/path/Data Extraction Sample.pdf"

The synthetic PDFs are generated on the fly and carry a text layer, so the whole
suite runs without Tesseract. Pass --pdf to additionally check the scanned
Merrill Lynch sample end to end, which does require OCR.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import unittest
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from statement_extractor.excel_writer import (write_combined, write_sheets,  # noqa: E402
                                              write_statement)
from statement_extractor.extractor import (extract_statement, extract_statements,  # noqa: E402
                                           load_config)
from statement_extractor.matcher import normalize, score_label        # noqa: E402
from statement_extractor.numbers import parse_amount, parse_dates     # noqa: E402

SCANNED_PDF = None      # set from the command line
TEMPLATE = None

# The figures printed on the scanned Merrill Lynch sample, read off the page by
# eye. Any change to the extractor that moves one of these is a regression.
SCANNED_EXPECTED = {
    ("This Period", "Beginning Balance"): "2457602.71",
    ("Year to Date", "Beginning Balance"): "3036364.42",
    ("This Period", "Deposits/Additions"): "-",
    ("Year to Date", "Deposits/Additions"): "826329.48",
    ("This Period", "Withdrawals/Substraction"): "-",
    ("Year to Date", "Withdrawals/Substraction"): "-1521392.68",
    ("This Period", "Change in Value"): "163278.60",
    ("Year to Date", "Change in Value"): "155481.09",
    ("This Period", "Ending Value"): "2620881.31",
    ("Year to Date", "Ending Value"): "2620881.31",
    ("This Period", "Ending Accruals"): "0.00",
    ("This Period", "Dividends and Interest"): "928.27",
    ("Year to Date", "Dividends and Interest"): "41299.66",
    ("This Period", "Taxable Dividend"): "927.62",
    ("Year to Date", "Taxable Dividend"): "41283.78",
    ("This Period", "Taxable - Interest"): "0.65",
    ("Year to Date", "Taxable - Interest"): "15.88",
    ("Year to Date", "Exchange In"): "124099.00",
    ("This Period", "Fees"): "-8303.88",
    ("Year to Date", "Fees"): "-56595.47",
    ("This Period", "Transaction Cost"): "-56.10",
    ("Year to Date", "Transaction Cost"): "-282.06",
    ("This Period", "Purchases"): "-152075.81",
    ("Year to Date", "Purchases"): "-1134349.76",
    ("This Period", "Sales"): "254513.35",
    ("Year to Date", "Sales"): "1340243.59",
    ("This Period", "Market Appreciation/(Depreciation)"): "-148942.21",
    ("Year to Date", "Market Appreciation/(Depreciation)"): "429690.07",
}


class TestNumberParsing(unittest.TestCase):

    def test_currency_and_separators(self):
        self.assertEqual(parse_amount("$2,620,881.31").value, Decimal("2620881.31"))
        self.assertEqual(parse_amount("1.234.567,89").value, Decimal("1234567.89"))
        self.assertEqual(parse_amount("332,291").value, Decimal("332291"))

    def test_parentheses_and_signs_are_negative(self):
        self.assertEqual(parse_amount("(79,798.85)").value, Decimal("-79798.85"))
        self.assertEqual(parse_amount("-1,521,392.68").value, Decimal("-1521392.68"))

    def test_dash_means_no_activity_not_zero(self):
        amount = parse_amount("-")
        self.assertTrue(amount.is_dash)
        self.assertIsNone(amount.value)
        self.assertEqual(amount.excel_text(), "-")

    def test_percent_is_flagged(self):
        self.assertTrue(parse_amount("50%").is_percent)

    def test_ocr_decimal_read_as_comma(self):
        self.assertEqual(parse_amount("163,278,60").value, Decimal("163278.60"))

    def test_ocr_thousands_comma_read_as_dot_is_not_multiplied(self):
        """($4,733.11) misread as ($4.733.11) must not become -473,311."""
        self.assertEqual(parse_amount("($4.733.11)").value, Decimal("-4733.11"))
        self.assertEqual(parse_amount("1.234.567").value, Decimal("1234567"))

    def test_tilde_is_a_minus_sign(self):
        self.assertEqual(parse_amount("~1,208.00").value, Decimal("-1208.00"))

    def test_two_digit_years(self):
        self.assertEqual(parse_dates("(7/1/26-7/31/26)"), [(2026, 7, 1), (2026, 7, 31)])

    def test_non_numbers_rejected(self):
        for text in ("Deposits", "", "N/A", "07/01"):
            self.assertIsNone(parse_amount(text), text)

    def test_dates(self):
        self.assertEqual(parse_dates("July 01, 2026 - July 31, 2026"),
                         [(2026, 7, 1), (2026, 7, 31)])
        self.assertEqual(parse_dates("July 01,2026"), [(2026, 7, 1)])   # OCR glued
        self.assertEqual(parse_dates("2026-07-31"), [(2026, 7, 31)])


class TestLabelMatching(unittest.TestCase):

    def test_exact_and_synonym(self):
        self.assertEqual(score_label("Deposits", "Deposits"), 1.0)
        self.assertGreater(score_label("Opening Value (07/01)", "Opening Value"), 0.9)

    def test_qualifier_mismatch_is_rejected(self):
        # "Interest" and "Total Taxable - Interest" are different rows.
        self.assertLess(score_label("Interest", "Total Taxable - Interest"), 0.88)
        self.assertLess(score_label("Taxable - Interest", "Tax-Exempt - Interest"), 0.88)

    def test_head_noun_must_survive(self):
        # A credit balance is not shorthand for credit balance interest.
        self.assertLess(score_label("Credit Balance", "Credit Balance Interest"), 0.88)

    def test_containment_needs_to_cover_the_printed_label(self):
        """'Income and distributions' contains 'Distributions' but is income."""
        self.assertLess(score_label("Income and distributions", "Distributions"), 0.88)
        self.assertGreater(score_label("Total federally tax-exempt income",
                                       "Total Tax-Exempt Income"), 0.88)

    def test_different_first_word_is_a_different_row(self):
        self.assertLess(score_label("Change in", "Exchange In"), 0.88)

    def test_bare_total_is_too_generic(self):
        self.assertLess(score_label("Total", "Total Expenses"), 0.88)

    def test_ocr_damage_still_matches(self):
        self.assertGreater(score_label("Ch ange in Investment Value",
                                       "Change in Investment Value"), 0.88)
        self.assertGreater(score_label("Accrued Interest (Al)",
                                       "Accrued Interest (AI)"), 0.88)

    def test_normalize(self):
        self.assertEqual(normalize("Dividends/Interest Income"), "dividend interest income")


class TestSyntheticStatements(unittest.TestCase):
    """The extractor must read layouts it has never seen, from the text layer."""

    @classmethod
    def setUpClass(cls):
        from make_sample_pdfs import build_alpha, build_beta, EXPECTED_ALPHA
        cls.expected = EXPECTED_ALPHA
        cls.tmp = tempfile.mkdtemp()
        cls.alpha = os.path.join(cls.tmp, "alpha.pdf")
        cls.beta = os.path.join(cls.tmp, "beta.pdf")
        build_alpha(cls.alpha)
        build_beta(cls.beta)
        cls.config = load_config()

    def _check(self, statement, expected):
        for (period, tran_type), want in expected.items():
            got = statement.amount(period, tran_type)
            self.assertIsNotNone(got, f"missing {period} / {tran_type}")
            self.assertEqual(got.excel_text(), want, f"{period} / {tran_type}")

    def test_single_column_layout(self):
        st = extract_statement(self.alpha, self.config, ocr="never")
        self.assertEqual(st.page_sources, ["text"])
        self.assertEqual(st.custodian, "HDFC")
        self.assertEqual(st.account_number, "482-91043")
        self.assertEqual(st.report_date, 20260731)
        self._check(st, self.expected)

    def test_two_column_layout_does_not_bleed(self):
        """A holdings table printed beside the summary must not corrupt it."""
        st = extract_statement(self.beta, self.config, ocr="never")
        self.assertEqual(st.custodian, "Fidelity")
        self.assertEqual(st.account_number, "771-40028")
        self._check(st, self.expected)
        # The neighbouring table's figures must not have leaked into any amount.
        for amount in st.values.values():
            self.assertNotIn(amount.excel_text(), {"750000.00", "500000.00", "262345.00"})

    def test_template_is_never_overwritten(self):
        if not TEMPLATE:
            self.skipTest("no --template given")
        st = extract_statement(self.alpha, self.config, ocr="never")
        with self.assertRaises(Exception):
            write_statement(st, TEMPLATE, TEMPLATE, config=self.config)

    def test_unmatched_rows_are_cleared(self):
        if not TEMPLATE:
            self.skipTest("no --template given")
        import openpyxl
        st = extract_statement(self.alpha, self.config, ocr="never")
        out = os.path.join(self.tmp, "alpha.xlsx")
        write_statement(st, TEMPLATE, out, config=self.config)
        ws = openpyxl.load_workbook(out)["Sheet1"]
        for row in range(2, ws.max_row + 1):
            tran_type, amount = ws.cell(row, 5).value, ws.cell(row, 6).value
            period = ws.cell(row, 4).value
            if amount not in (None, ""):
                self.assertIn((period, tran_type), self.expected,
                              f"row {row} kept a stale value: {tran_type}={amount}")


class TestMultiAccount(unittest.TestCase):
    """A PDF carrying several accounts must not have their figures merged."""

    @classmethod
    def setUpClass(cls):
        from make_sample_pdfs import build_multi, EXPECTED_MULTI, MULTI_NAMES
        cls.expected = EXPECTED_MULTI
        cls.names = MULTI_NAMES
        cls.tmp = tempfile.mkdtemp()
        cls.pdf = os.path.join(cls.tmp, "multi.pdf")
        build_multi(cls.pdf)
        cls.config = load_config()
        cls.statements = extract_statements(cls.pdf, cls.config, ocr="never")

    def _by_number(self):
        return {s.account_number: s for s in self.statements}

    def test_each_account_is_found(self):
        self.assertEqual(len(self.statements), 3)
        self.assertEqual(sorted(self._by_number()), sorted(self.expected))
        for st in self.statements:
            self.assertEqual(st.account_count, 3)
            self.assertEqual(st.account_reason, "account number")

    def test_account_names_are_picked_up(self):
        for number, statement in self._by_number().items():
            self.assertEqual(statement.account_name, self.names[number])

    def test_figures_land_on_the_right_account(self):
        for number, wanted in self.expected.items():
            statement = self._by_number()[number]
            for (period, tran_type), want in wanted.items():
                got = statement.amount(period, tran_type)
                self.assertIsNotNone(got, f"{number}: missing {period}/{tran_type}")
                self.assertEqual(got.excel_text(), want, f"{number}: {period}/{tran_type}")

    def test_no_figure_belongs_to_two_accounts(self):
        seen = {}
        for statement in self.statements:
            for key, amount in statement.values.items():
                text = amount.excel_text()
                if text == "-":
                    continue
                self.assertNotIn((key, text), seen,
                                 f"{text} appears in two accounts for {key}")
                seen[(key, text)] = statement.account_number

    def test_account_split_across_a_page_break_is_reunited(self):
        """Account 2 opens on page 1 and finishes on page 2."""
        statement = self._by_number()["300-22222"]
        self.assertEqual(statement.pages, [1, 2])
        self.assertEqual(statement.amount("This Period", "Beginning Balance").excel_text(),
                         "1250000.00")                       # page 1
        self.assertEqual(statement.amount("This Period", "Ending Value").excel_text(),
                         "1301750.25")                       # page 2
        # The continuation heading must not have opened a fourth account.
        self.assertEqual(len([s for s in self.statements
                              if s.account_number == "300-22222"]), 1)

    def test_split_never_treats_the_file_as_one_account(self):
        single = extract_statements(self.pdf, self.config, ocr="never", split="never")
        self.assertEqual(len(single), 1)
        self.assertEqual(single[0].account_count, 1)

    def test_split_never_warns_that_data_is_being_merged(self):
        """Silently dropping two thirds of a statement would be the worst outcome."""
        single = extract_statements(self.pdf, self.config, ocr="never", split="never")
        self.assertTrue(single[0].warnings, "no warning was raised")
        warning = single[0].warnings[0]
        self.assertIn("3 accounts", warning)      # not the raw boundary count
        self.assertIn("never", warning)

    def test_split_always_warns_when_there_is_nothing_to_split(self):
        from make_sample_pdfs import build_alpha
        alpha = os.path.join(self.tmp, "alpha_always.pdf")
        build_alpha(alpha)
        statements = extract_statements(alpha, self.config, ocr="never", split="always")
        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].warnings)
        self.assertIn("no account boundaries", statements[0].warnings[0])

    def test_auto_split_raises_no_warning(self):
        for statement in self.statements:
            self.assertEqual(statement.warnings, [])

    def test_single_account_pdf_is_unaffected(self):
        from make_sample_pdfs import build_alpha
        alpha = os.path.join(self.tmp, "alpha.pdf")
        build_alpha(alpha)
        statements = extract_statements(alpha, self.config, ocr="never")
        self.assertEqual(len(statements), 1)
        self.assertEqual(statements[0].account_number, "482-91043")

    def test_separate_workbooks_do_not_cross_contaminate(self):
        if not TEMPLATE:
            self.skipTest("no --template given")
        import openpyxl
        for statement in self.statements:
            out = os.path.join(self.tmp, f"{statement.account_label}.xlsx")
            write_statement(statement, TEMPLATE, out, config=self.config)
            ws = openpyxl.load_workbook(out)["Sheet1"]
            amounts = {ws.cell(r, 6).value for r in range(2, ws.max_row + 1)}
            amounts.discard(None)
            for other, wanted in self.expected.items():
                if other == statement.account_number:
                    continue
                for value in wanted.values():
                    self.assertNotIn(value, amounts,
                                     f"{statement.account_number} contains {other}'s {value}")

    def test_combined_workbook_stacks_and_labels_accounts(self):
        if not TEMPLATE:
            self.skipTest("no --template given")
        import openpyxl
        out = os.path.join(self.tmp, "combined.xlsx")
        write_combined(self.statements, TEMPLATE, out, config=self.config)
        ws = openpyxl.load_workbook(out)["Sheet1"]

        template_rows = openpyxl.load_workbook(TEMPLATE)["Sheet1"].max_row - 1
        self.assertEqual(ws.max_row - 1, template_rows * 3)

        per_account = {}
        for row in range(2, ws.max_row + 1):
            per_account.setdefault(ws.cell(row, 1).value, []).append(row)
        self.assertEqual(sorted(per_account), sorted(self.expected))
        for rows in per_account.values():
            self.assertEqual(len(rows), template_rows)

        # Spot-check that a figure sits in its own account's block.
        for number, rows in per_account.items():
            values = {ws.cell(r, 6).value for r in rows}
            self.assertIn(self.expected[number][("This Period", "Ending Value")], values)


class TestBankwiseBundle(unittest.TestCase):
    """A file holding several institutions, each with its own layout and name."""

    @classmethod
    def setUpClass(cls):
        from make_sample_pdfs import build_bankwise, EXPECTED_BANKWISE
        cls.expected = EXPECTED_BANKWISE
        cls.tmp = tempfile.mkdtemp()
        cls.pdf = os.path.join(cls.tmp, "bankwise.pdf")
        build_bankwise(cls.pdf)
        cls.config = load_config()
        cls.statements = extract_statements(cls.pdf, cls.config, ocr="never")

    def _by_name(self):
        """Key on the identity the statement prints, not the filename-safe form."""
        return {(s.account_number or s.account_name): s for s in self.statements}

    def test_one_block_per_bank_caption(self):
        """'BANK 1..3' captions separate the institutions."""
        self.assertEqual(len(self.statements), 3)
        self.assertEqual(sorted(self._by_name()), sorted(self.expected))

    def test_a_banks_own_opening_value_does_not_start_a_new_block(self):
        """Rule 3 must stay out of the way once a document labels its accounts.

        BANK 3 prints both an "Opening account value" and an "Opening balances";
        neither may open a fourth block.
        """
        for label, statement in self._by_name().items():
            self.assertEqual(statement.account_reason, self.expected[label]["detected_by"])
            self.assertNotEqual(statement.account_reason, "second opening value")

    def test_custodian_is_per_bank_not_document_wide(self):
        for name, statement in self._by_name().items():
            self.assertEqual(statement.custodian, self.expected[name]["custodian"])

    def test_period_is_per_bank(self):
        for name, statement in self._by_name().items():
            self.assertEqual(statement.report_date, self.expected[name]["report_date"])

    def test_figures_stay_with_their_own_bank(self):
        for name, statement in self._by_name().items():
            for (period, tran_type), want in self.expected[name]["values"].items():
                got = statement.amount(period, tran_type)
                self.assertIsNotNone(got, f"{name}: missing {period}/{tran_type}")
                self.assertEqual(got.excel_text(), want, f"{name}: {period}/{tran_type}")

    def test_one_worksheet_per_account(self):
        if not TEMPLATE:
            self.skipTest("no --template given")
        import openpyxl
        out = os.path.join(self.tmp, "sheets.xlsx")
        write_sheets(self.statements, TEMPLATE, out, config=self.config)
        wb = openpyxl.load_workbook(out)
        for name in self.expected:
            self.assertIn(name, wb.sheetnames)
        template_rows = openpyxl.load_workbook(TEMPLATE)["Sheet1"].max_row
        for name, wanted in self.expected.items():
            ws = wb[name]
            self.assertEqual(ws.max_row, template_rows)   # template shape kept
            self.assertEqual(ws.cell(2, 2).value, wanted["custodian"])
            amounts = {ws.cell(r, 6).value for r in range(2, ws.max_row + 1)}
            for other, spec in self.expected.items():
                if other == name:
                    continue
                for value in spec["values"].values():
                    if value not in wanted["values"].values():
                        self.assertNotIn(value, amounts,
                                         f"{name} holds {other}'s {value}")

    def test_unknown_custodian_is_blank_not_the_templates_placeholder(self):
        if not TEMPLATE:
            self.skipTest("no --template given")
        import openpyxl
        statement = self._by_name()["BANK 3"]
        statement.custodian = None
        out = os.path.join(self.tmp, "blank.xlsx")
        write_statement(statement, TEMPLATE, out, config=self.config)
        ws = openpyxl.load_workbook(out)["Sheet1"]
        self.assertIsNone(ws.cell(2, 2).value)


class TestScannedStatement(unittest.TestCase):
    """End-to-end on the real scanned sample. Requires Tesseract and poppler."""

    def test_scanned_pdf(self):
        if not SCANNED_PDF:
            self.skipTest("pass --pdf to run the OCR test")
        st = extract_statement(SCANNED_PDF, load_config())
        self.assertIn("ocr", st.page_sources)
        self.assertEqual(st.report_date, 20260731)
        self.assertEqual(st.custodian, "Merrill Lynch")

        wrong = []
        for (period, tran_type), want in SCANNED_EXPECTED.items():
            got = st.amount(period, tran_type)
            if got is None or got.excel_text() != want:
                wrong.append(f"{period}/{tran_type}: want {want}, got "
                             f"{got.excel_text() if got else 'MISSING'}")
        self.assertFalse(wrong, "\n".join(wrong))


def main() -> int:
    global SCANNED_PDF, TEMPLATE
    parser = argparse.ArgumentParser()
    parser.add_argument("--pdf", help="the scanned sample PDF (enables the OCR test)")
    parser.add_argument("--template", help="the Excel template (enables the writer tests)")
    args, rest = parser.parse_known_args()
    SCANNED_PDF = args.pdf
    TEMPLATE = args.template
    sys.argv = [sys.argv[0]] + rest
    unittest.main(verbosity=2, exit=False)
    return 0


if __name__ == "__main__":
    sys.path.insert(0, HERE)
    sys.exit(main())
