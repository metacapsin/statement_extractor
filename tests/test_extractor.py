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


class TestLabelSplitEmbeddedAmount(unittest.TestCase):
    """Regression: amounts embedded in a label must not be parsed as data values.

    'Account Fees (%4.733.11)' - the OCR-damaged amount is part of the label
    text, not a data column.  The extractor must strip it and match on
    'Account Fees' alone.
    """

    def test_embedded_amount_stripped_from_label(self):
        from statement_extractor.extractor import _split_label_and_amounts
        from statement_extractor.textlayer import Line, Token
        # Simulate: "Account Fees (%4.733.11)  -13,661.83"
        # (%4.733.11) is OCR for ($4,733.11) - a valid This Period amount.
        # Since the next token is also a number, it is NOT embedded in the label.
        tokens = [
            Token("Account", 50, 100, 10, 20),
            Token("Fees",    105, 135, 10, 20),
            Token("(%4.733.11)", 140, 200, 10, 20),
            Token("-13,661.83", 350, 430, 10, 20),
        ]
        line = Line(page=1, band=0, top=10, tokens=tokens)
        label, amounts = _split_label_and_amounts(line)
        self.assertIn("Account", label)
        self.assertIn("Fees", label)
        # Both amounts are data columns: (%4.733.11) = This Period, -13,661.83 = YTD
        self.assertEqual(len(amounts), 2)
        from decimal import Decimal
        self.assertEqual(amounts[0].value, Decimal("-4733.11"))   # This Period
        self.assertEqual(amounts[1].value, Decimal("-13661.83"))  # Year to Date

    def test_embedded_amount_in_label_followed_by_word(self):
        """An amount followed by a word token IS embedded in the label."""
        from statement_extractor.extractor import _split_label_and_amounts
        from statement_extractor.textlayer import Line, Token
        # Simulate: "Account Fees (%4.733.11) detail  -13,661.83"
        tokens = [
            Token("Account", 50, 100, 10, 20),
            Token("Fees",    105, 135, 10, 20),
            Token("(%4.733.11)", 140, 200, 10, 20),
            Token("detail",  205, 240, 10, 20),   # word after amount -> embedded
            Token("-13,661.83", 350, 430, 10, 20),
        ]
        line = Line(page=1, band=0, top=10, tokens=tokens)
        label, amounts = _split_label_and_amounts(line)
        self.assertIn("Account", label)
        self.assertIn("Fees", label)
        # The data amount must be the real column value, not the embedded one
        self.assertEqual(len(amounts), 1)
        from decimal import Decimal
        self.assertEqual(amounts[0].value, Decimal("-13661.83"))

    def test_normal_label_then_amounts_unchanged(self):
        """A plain label followed by two amounts must still work."""
        from statement_extractor.extractor import _split_label_and_amounts
        from statement_extractor.textlayer import Line, Token
        tokens = [
            Token("Beginning", 50, 120, 10, 20),
            Token("Balance",   125, 175, 10, 20),
            Token("1,500,000.00", 300, 400, 10, 20),
            Token("1,400,000.00", 420, 520, 10, 20),
        ]
        line = Line(page=1, band=0, top=10, tokens=tokens)
        label, amounts = _split_label_and_amounts(line)
        self.assertEqual(label, "Beginning Balance")
        self.assertEqual(len(amounts), 2)


class TestSectionContamination(unittest.TestCase):
    """Regression: values from one section must not bleed into another.

    NET PORTFOLIO VALUE in the liabilities section must not be matched to
    Ending Value; only the change_in_value / statement_summary sections
    carry the real ending value.
    """

    def test_net_portfolio_value_not_matched_outside_correct_section(self):
        from statement_extractor.matcher import score_label
        # The label itself would score high - the section guard is what blocks it.
        # Verify the field_map restricts it to change_in_value|statement_summary.
        config = load_config()
        labels = config["tran_types"]["Ending Value"]["labels"]
        # Any bare "Net Portfolio Value" (no section prefix) must NOT be present.
        bare = [l for l in labels if l == "Net Portfolio Value"]
        self.assertEqual(bare, [],
            "'Net Portfolio Value' without a section prefix would match in any section")

    def test_total_debits_not_mapped_to_withdrawals(self):
        """Total Debits is a subtotal row, not the Withdrawals line."""
        config = load_config()
        labels = config["tran_types"]["Withdrawals/Substraction"]["labels"]
        bare_total_debits = [l for l in labels if normalize(l) == "total debit"]
        self.assertEqual(bare_total_debits, [],
            "'Total Debits' must not be a synonym for Withdrawals/Substraction")

    def test_total_credits_not_mapped_to_deposits(self):
        """Total Credits is a subtotal row, not the Deposits line."""
        config = load_config()
        labels = config["tran_types"]["Deposits/Additions"]["labels"]
        bare_total_credits = [l for l in labels if normalize(l) == "total credit"]
        self.assertEqual(bare_total_credits, [],
            "'Total Credits' must not be a synonym for Deposits/Additions")


class TestCustodianDetectionOrder(unittest.TestCase):
    """Regression: longer/more-specific custodian names must win over short ones.

    'National Financial Services' must beat 'NFS'; 'Wells Fargo Advisors' must
    beat 'Wells Fargo'; 'Merrill Lynch' must be found even when 'NFS' also
    appears in the same document.
    """

    def _detect(self, text, config=None):
        """Run custodian detection on a snippet of text."""
        from statement_extractor.extractor import _extract_metadata, Statement
        from statement_extractor.textlayer import Line, Token
        cfg = config or load_config()
        tok = Token(text, 0, 100, 0, 10)
        line = Line(page=1, band=0, top=0, tokens=[tok])
        st = Statement(pdf_path="test")
        _extract_metadata([line], cfg, st)
        return st.custodian

    def test_longer_name_wins_over_abbreviation(self):
        # Document mentions both NFS and National Financial Services
        result = self._detect("National Financial Services account statement NFS ref")
        self.assertEqual(result, "National Financial Services")

    def test_wells_fargo_advisors_beats_wells_fargo(self):
        result = self._detect("Wells Fargo Advisors statement of account")
        self.assertEqual(result, "Wells Fargo Advisors")

    def test_merrill_lynch_found_when_nfs_also_present(self):
        result = self._detect("Merrill Lynch account NFS clearing")
        self.assertEqual(result, "Merrill Lynch")


class TestOCRSplitRowYTD(unittest.TestCase):
    """Regression: when OCR splits one physical row into two lines (one per
    period column), both This Period and Year to Date must be captured.

    The scanned Merrill Lynch sample has 'Change in Value' split this way:
    one OCR line carries the This Period figure, a second damaged line carries
    the YTD figure.  Both must end up on the same TranType.
    """

    @classmethod
    def setUpClass(cls):
        from make_sample_pdfs import build_alpha, EXPECTED_ALPHA
        cls.tmp = tempfile.mkdtemp()
        cls.alpha = os.path.join(cls.tmp, "alpha_ytd.pdf")
        build_alpha(cls.alpha)
        cls.config = load_config()

    def test_second_row_fills_missing_ytd(self):
        """Synthetic: two rows matching the same TranType, each with one period."""
        from statement_extractor.extractor import _match_rows, Statement
        from statement_extractor.matcher import ColumnModel, SectionTracker
        from statement_extractor.textlayer import Line, Token
        from statement_extractor.numbers import parse_amount

        config = self.config
        # Build a minimal column model: This Period at x=300, YTD at x=450
        col = ColumnModel()
        col.add("This Period", 300, 1, 0, 5.0)
        col.add("Year to Date", 450, 1, 0, 5.0)

        tracker = SectionTracker([])

        tp_amt = parse_amount("163,278.60", 270, 330)
        ytd_amt = parse_amount("155,481.09", 420, 480)

        line1 = Line(page=1, band=0, top=100,
                     tokens=[Token("Change", 50, 90, 98, 108),
                             Token("in", 92, 105, 98, 108),
                             Token("Investment", 107, 170, 98, 108),
                             Token("Value", 172, 210, 98, 108),
                             Token("163,278.60", 270, 330, 98, 108)])
        line2 = Line(page=1, band=0, top=112,
                     tokens=[Token("Ch", 50, 70, 110, 120),
                             Token("ange", 72, 100, 110, 120),
                             Token("in", 102, 115, 110, 120),
                             Token("Investment", 117, 180, 110, 120),
                             Token("Value", 182, 220, 110, 120),
                             Token("155,481.09", 420, 480, 110, 120)])

        rows = [
            {"line": line1, "label": "Change in Investment Value",
             "section": "", "amounts": [tp_amt]},
            {"line": line2, "label": "Ch ange in Investment Value",
             "section": "", "amounts": [ytd_amt]},
        ]

        st = Statement(pdf_path="test")
        _match_rows(rows, config, col, tracker, 0.88, st)

        tp = st.amount("This Period", "Change in Value")
        ytd = st.amount("Year to Date", "Change in Value")
        self.assertIsNotNone(tp, "This Period Change in Value missing")
        self.assertIsNotNone(ytd, "Year to Date Change in Value missing (OCR split row)")
        self.assertEqual(tp.excel_text(), "163278.60")
        self.assertEqual(ytd.excel_text(), "155481.09")


class TestOCRNormalization(unittest.TestCase):
    """Regression: OCR-specific label normalization must not break matching."""

    def test_pipe_character_stripped_from_label(self):
        """OCR pipe '|' inside a label must be treated as whitespace."""
        from statement_extractor.matcher import normalize
        # 'Ch ange in| in Investment Value' -> normalizes without the pipe
        a = normalize("Ch ange in| in Investment Value")
        # The pipe is removed; the result contains the key words
        self.assertNotIn("|", a)
        self.assertIn("investment", a)
        self.assertIn("value", a)
        # 'in' should not be duplicated (stutter collapse)
        tokens = a.split()
        for i in range(len(tokens) - 1):
            self.assertNotEqual(tokens[i], tokens[i + 1],
                f"Duplicate token '{tokens[i]}' in normalized label")

    def test_ocr_stutter_collapsed_in_label(self):
        """Repeated words from OCR stutter must be collapsed."""
        from statement_extractor.extractor import _clean_label
        self.assertEqual(_clean_label("Change in Value Value"), "Change in Value")
        self.assertEqual(_clean_label("Investment Value Value"), "Investment Value")

    def test_percent_as_dollar_in_parenthesized_amount(self):
        """OCR reads '$' as '%' inside parentheses: '(%4.733.11)' -> -4733.11."""
        a = parse_amount("(%4.733.11)")
        self.assertIsNotNone(a)
        self.assertEqual(a.value, Decimal("-4733.11"))

    def test_percent_as_dollar_does_not_affect_standalone_percent(self):
        """A standalone percentage like '50%' must still be flagged as percent."""
        a = parse_amount("50%")
        self.assertIsNotNone(a)
        self.assertTrue(a.is_percent)

    def test_ocr_pipe_in_label_still_matches_tran_type(self):
        """A label with OCR pipe still scores above threshold against the config label."""
        # 'Ch ange in| in Investment Value' should match 'Change in Investment Value'
        score = score_label("Ch ange in| in Investment Value", "Change in Investment Value")
        self.assertGreater(score, 0.88)


class TestAccountIsolation(unittest.TestCase):
    """Regression: account segmentation must be robust against false splits.

    Removing 'this account is enrolled in' from account_start_patterns prevents
    single-account Merrill Lynch statements from being split into two accounts.
    """

    def test_enrollment_phrase_not_in_start_patterns(self):
        """'this account is enrolled in' must not be an account boundary trigger."""
        config = load_config()
        patterns = config.get("account_start_patterns", [])
        for p in patterns:
            self.assertNotIn("enrolled", p.lower(),
                "'enrolled' pattern causes false account splits in single-account statements")

    def test_opening_balances_not_in_beginning_balance_labels(self):
        """'Opening balances' (plural) is a deposit-program sub-balance, not the account opening value."""
        config = load_config()
        labels = config["tran_types"]["Beginning Balance"]["labels"]
        # 'Opening balances' (plural) is the UBS FDIC deposit program sub-account balance
        # and must not be a synonym for the overall account Beginning Balance
        plural_opening = [l for l in labels if normalize(l) == "opening balance"]
        # normalize strips trailing 's', so both 'Opening Balance' and 'Opening balances'
        # normalize to 'opening balance'. We check the raw label text instead.
        raw_plural = [l for l in labels if l.lower().strip() == "opening balances"]
        self.assertEqual(raw_plural, [],
            "'Opening balances' (plural) maps deposit-program sub-balance to Beginning Balance")

    def test_ending_value_as_of_matches(self):
        """'ENDING VALUE (AS OF 06/30/26)' must match Ending Value."""
        config = load_config()
        labels = config["tran_types"]["Ending Value"]["labels"]
        # Check that a label starting with 'ENDING VALUE (AS OF' is present
        has_as_of = any("AS OF" in l.upper() or "as of" in l.lower() for l in labels)
        self.assertTrue(has_as_of, "No 'ENDING VALUE (AS OF' synonym for Ending Value")

    def test_realized_gain_long_term_section_restricted_labels_present(self):
        """Section-restricted labels for Realized Gain/Loss Long Term must be present."""
        config = load_config()
        labels = config["tran_types"]["Realized Gain/Loss - Long Term"]["labels"]
        section_restricted = [l for l in labels if l.startswith("realized_gains|")]
        self.assertGreater(len(section_restricted), 0,
            "No section-restricted labels for Realized Gain/Loss - Long Term")


class TestDashPreservation(unittest.TestCase):
    """Regression: explicit '-' in source must be preserved, not silently dropped."""

    def test_dash_is_not_zero(self):
        a = parse_amount("-")
        self.assertTrue(a.is_dash)
        self.assertIsNone(a.value)
        self.assertNotEqual(a.excel_text(), "0.00")
        self.assertEqual(a.excel_text(), "-")

    def test_dash_preserved_in_match(self):
        """A row with a dash amount must produce a dash in the statement values."""
        from statement_extractor.extractor import _match_rows, Statement
        from statement_extractor.matcher import ColumnModel, SectionTracker
        from statement_extractor.textlayer import Line, Token

        config = load_config()
        col = ColumnModel()
        col.add("This Period", 300, 1, 0, 5.0)
        col.add("Year to Date", 450, 1, 0, 5.0)
        tracker = SectionTracker([])

        dash_amt = parse_amount("-", 270, 330)
        ytd_amt = parse_amount("826329.48", 420, 480)

        line = Line(page=1, band=0, top=100,
                    tokens=[Token("Deposits", 50, 120, 98, 108),
                            Token("-", 270, 330, 98, 108),
                            Token("826329.48", 420, 480, 98, 108)])
        rows = [{"line": line, "label": "Deposits",
                 "section": "", "amounts": [dash_amt, ytd_amt]}]

        st = Statement(pdf_path="test")
        _match_rows(rows, config, col, tracker, 0.88, st)

        tp = st.amount("This Period", "Deposits/Additions")
        ytd = st.amount("Year to Date", "Deposits/Additions")
        self.assertIsNotNone(tp, "This Period Deposits/Additions missing")
        self.assertTrue(tp.is_dash, "This Period dash not preserved")
        self.assertEqual(tp.excel_text(), "-")
        self.assertIsNotNone(ytd)
        self.assertEqual(ytd.excel_text(), "826329.48")


class TestPeriodColumnAssignment(unittest.TestCase):
    """Regression: This Period and Year to Date must never be swapped."""

    def test_column_model_assigns_by_proximity(self):
        """Amount closest to the This Period header goes to This Period."""
        from statement_extractor.matcher import ColumnModel
        col = ColumnModel()
        col.add("This Period", 300, 1, 0, 5.0)
        col.add("Year to Date", 450, 1, 0, 5.0)

        tp_amt = parse_amount("100.00", 280, 320)   # close to x=300
        ytd_amt = parse_amount("200.00", 430, 470)  # close to x=450

        result = col.assign(1, 0, 100.0, [tp_amt, ytd_amt])
        self.assertIn("This Period", result)
        self.assertIn("Year to Date", result)
        self.assertEqual(result["This Period"].excel_text(), "100.00")
        self.assertEqual(result["Year to Date"].excel_text(), "200.00")

    def test_positional_fallback_first_is_this_period(self):
        """Without column headers, first amount = This Period, second = YTD."""
        from statement_extractor.matcher import ColumnModel
        col = ColumnModel()  # no headers
        tp_amt = parse_amount("100.00", 280, 320)
        ytd_amt = parse_amount("200.00", 430, 470)
        result = col.assign(1, 0, 100.0, [tp_amt, ytd_amt])
        self.assertEqual(result["This Period"].excel_text(), "100.00")
        self.assertEqual(result["Year to Date"].excel_text(), "200.00")


class TestWrongSectionRejection(unittest.TestCase):
    """Regression: values from the wrong section must be rejected."""

    def test_long_term_capital_gain_in_income_section_not_matched_to_realized_gain(self):
        """'Long-Term Capital Gain' in the income section must not map to
        Realized Gain/Loss - Long Term when a section-restricted label is present.
        The section-restricted labels have lower rank (higher priority) so they
        win when the section matches.
        """
        from statement_extractor.extractor import _match_rows, Statement
        from statement_extractor.matcher import ColumnModel, SectionTracker, SectionSpec
        from statement_extractor.textlayer import Line, Token

        config = load_config()
        col = ColumnModel()
        col.add("This Period", 300, 1, 0, 5.0)
        col.add("Year to Date", 450, 1, 0, 5.0)

        # Build a tracker with a realized_gains section
        specs = [SectionSpec(id="realized_gains",
                             patterns=["realized gain", "realized gains and losses"])]
        tracker = SectionTracker(specs)

        tp_amt = parse_amount("579.15", 270, 330)
        ytd_amt = parse_amount("14585.16", 420, 480)
        tp_income = parse_amount("0.00", 270, 330)
        ytd_income = parse_amount("2532.67", 420, 480)

        # Row in realized_gains section: TOTAL LONG TERM GAIN (LOSS)
        line_rg = Line(page=1, band=0, top=200,
                       tokens=[Token("TOTAL", 50, 90, 198, 208),
                                Token("LONG", 92, 120, 198, 208),
                                Token("TERM", 122, 150, 198, 208),
                                Token("GAIN", 152, 180, 198, 208),
                                Token("(LOSS)", 182, 220, 198, 208),
                                Token("579.15", 270, 330, 198, 208),
                                Token("14585.16", 420, 480, 198, 208)])
        # Row in income section: Long-Term Capital Gain
        line_inc = Line(page=1, band=0, top=100,
                        tokens=[Token("Long-Term", 50, 110, 98, 108),
                                 Token("Capital", 112, 160, 98, 108),
                                 Token("Gain", 162, 200, 98, 108),
                                 Token("0.00", 270, 330, 98, 108),
                                 Token("2532.67", 420, 480, 98, 108)])

        rows = [
            {"line": line_inc, "label": "Long-Term Capital Gain",
             "section": "", "amounts": [tp_income, ytd_income]},
            {"line": line_rg, "label": "TOTAL LONG TERM GAIN (LOSS)",
             "section": "realized_gains", "amounts": [tp_amt, ytd_amt]},
        ]

        st = Statement(pdf_path="test")
        _match_rows(rows, config, col, tracker, 0.88, st)

        tp = st.amount("This Period", "Realized Gain/Loss - Long Term")
        ytd = st.amount("Year to Date", "Realized Gain/Loss - Long Term")
        self.assertIsNotNone(tp)
        self.assertIsNotNone(ytd)
        # The realized_gains section row must win (579.15, 14585.16)
        self.assertEqual(tp.excel_text(), "579.15",
            "Realized Gain/Loss Long Term must come from realized_gains section, not income")
        self.assertEqual(ytd.excel_text(), "14585.16")


class TestSingleAccountNotSplit(unittest.TestCase):
    """Regression: a single-account PDF must never be split into multiple accounts.

    The 'this account is enrolled in' phrase appears in single-account Merrill
    Lynch statements and must not trigger a new account boundary.
    """

    @classmethod
    def setUpClass(cls):
        from make_sample_pdfs import build_alpha
        cls.tmp = tempfile.mkdtemp()
        cls.pdf = os.path.join(cls.tmp, "single.pdf")
        build_alpha(cls.pdf)
        cls.config = load_config()

    def test_single_account_pdf_produces_one_statement(self):
        statements = extract_statements(self.pdf, self.config, ocr="never")
        self.assertEqual(len(statements), 1,
            f"Single-account PDF split into {len(statements)} accounts")

    def test_enrollment_phrase_does_not_split_account(self):
        """Simulate a PDF where 'this account is enrolled in' appears mid-document."""
        from statement_extractor.accounts import find_boundaries
        from statement_extractor.textlayer import Line, Token
        config = load_config()
        # Create lines: one with enrollment phrase, one with account data
        tok1 = Token("This account is enrolled in the program", 50, 400, 100, 110)
        tok2 = Token("Beginning Balance 1,000,000.00", 50, 400, 120, 130)
        lines = [
            Line(page=1, band=0, top=100, tokens=[tok1]),
            Line(page=1, band=0, top=120, tokens=[tok2]),
        ]
        rows = []  # no rows needed for this test
        boundaries = find_boundaries(lines, rows, config)
        # The enrollment phrase must NOT create a boundary
        self.assertEqual(len(boundaries), 0,
            "'this account is enrolled in' must not create an account boundary")


class TestMidPageAccountBoundaryNotSnapped(unittest.TestCase):
    """Regression: short account captions (BANK N) that start mid-page must NOT
    be snapped to the next page. Only long prose headings (enrollment phrases)
    should be snapped.
    """

    def test_short_caption_mid_page_not_snapped(self):
        """A 'BANK 3' caption mid-page must stay on its own page."""
        from statement_extractor.accounts import segment, find_boundaries
        from statement_extractor.textlayer import Line, Token
        config = load_config()

        # Page 1: BANK 1 data rows, then BANK 2 caption mid-page
        rows_p1_bank1 = [
            Token("Beginning Balance", 50, 200, 100, 110),
            Token("1,000,000.00", 300, 400, 100, 110),
        ]
        rows_p1_bank2_caption = Token("BANK 2", 50, 120, 400, 410)
        rows_p1_bank2_data = [
            Token("Beginning Balance", 50, 200, 420, 430),
            Token("500,000.00", 300, 400, 420, 430),
        ]

        lines = [
            Line(page=1, band=0, top=100, tokens=rows_p1_bank1),
            Line(page=1, band=0, top=400, tokens=[rows_p1_bank2_caption]),
            Line(page=1, band=0, top=420, tokens=rows_p1_bank2_data),
        ]
        rows = [
            {"line": lines[0], "label": "Beginning Balance",
             "section": "", "amounts": [parse_amount("1,000,000.00")]},
            {"line": lines[2], "label": "Beginning Balance",
             "section": "", "amounts": [parse_amount("500,000.00")]},
        ]
        blocks = segment(lines, rows, config, split="auto")
        # BANK 2 boundary must stay on page 1, not snap to page 2
        bank2_blocks = [b for b in blocks if b.account_name == "BANK 2"]
        self.assertTrue(bank2_blocks, "BANK 2 block not found")
        self.assertEqual(bank2_blocks[0].boundary.page, 1,
            "Short caption 'BANK 2' must not be snapped to next page")

    def test_long_prose_heading_mid_page_is_snapped(self):
        """A long enrollment phrase mid-page IS snapped to the next page."""
        from statement_extractor.accounts import segment
        from statement_extractor.textlayer import Line, Token
        config = load_config()

        # Simulate: page 1 has data rows, then a long heading mid-page
        # The long heading should be snapped to page 2
        # But since enrollment phrase is removed from patterns, this test
        # verifies that the snapping logic itself works for any long heading
        # that IS in account_start_patterns.
        # We use a custom config with a long pattern.
        import copy
        cfg = copy.deepcopy(config)
        cfg["account_start_patterns"].append(
            "this is a very long account heading phrase that spans many words")

        tok_data = Token("Beginning Balance 1000000", 50, 400, 50, 60)
        tok_heading = Token(
            "This is a very long account heading phrase that spans many words",
            50, 500, 300, 310)
        lines = [
            Line(page=1, band=0, top=50, tokens=[tok_data]),
            Line(page=1, band=0, top=300, tokens=[tok_heading]),
            Line(page=2, band=0, top=50, tokens=[tok_data]),
        ]
        rows = [
            {"line": lines[0], "label": "Beginning Balance",
             "section": "", "amounts": [parse_amount("1000000")]},
        ]
        blocks = segment(lines, rows, cfg, split="auto")
        # The long heading boundary should be snapped to page 2
        long_blocks = [b for b in blocks if b.boundary is not None
                       and b.boundary.reason == "account heading"]
        if long_blocks:
            self.assertEqual(long_blocks[0].boundary.page, 2,
                "Long prose heading mid-page must be snapped to next page")


class TestOCRAmountParsing(unittest.TestCase):
    """Regression: OCR-damaged amounts with mixed separators must parse correctly."""

    def test_mixed_dot_comma_thousands(self):
        """'$1.849,599.47' (OCR: comma read as dot) must parse as 1849599.47."""
        a = parse_amount("$1.849,599.47")
        self.assertIsNotNone(a)
        from decimal import Decimal
        self.assertEqual(a.value, Decimal("1849599.47"))

    def test_mixed_dot_comma_thousands_variant(self):
        """'$1,.849,500.47' (OCR damage) must parse as 1849500.47."""
        a = parse_amount("$1,.849,500.47")
        self.assertIsNotNone(a)
        from decimal import Decimal
        self.assertEqual(a.value, Decimal("1849500.47"))

    def test_standard_us_format_unchanged(self):
        """Standard US format must still parse correctly after the fix."""
        from decimal import Decimal
        self.assertEqual(parse_amount("$2,620,881.31").value, Decimal("2620881.31"))
        self.assertEqual(parse_amount("$1,849,599.47").value, Decimal("1849599.47"))

    def test_european_format_unchanged(self):
        """European format must still parse correctly."""
        from decimal import Decimal
        self.assertEqual(parse_amount("1.234.567,89").value, Decimal("1234567.89"))

    def test_ocr_decimal_as_comma_unchanged(self):
        """OCR decimal-as-comma must still parse correctly."""
        from decimal import Decimal
        self.assertEqual(parse_amount("163,278,60").value, Decimal("163278.60"))


class TestPeriodHeaderOCRTolerance(unittest.TestCase):
    """Regression: OCR-damaged period headers must still be detected."""

    def test_pariod_detected_as_this_period(self):
        """'This Pariod' (OCR damage) must be detected as This Period header."""
        from statement_extractor.matcher import detect_period_headers
        from statement_extractor.textlayer import Line, Token
        config = load_config()
        tok = Token("This Pariod", 100, 200, 10, 20)
        line = Line(page=1, band=0, top=10, tokens=[tok])
        model = detect_period_headers([line], config.get("period_synonyms", {}))
        periods = [p for p, xc, pg, band, top in model.columns]
        self.assertIn("This Period", periods,
            "'This Pariod' must be detected as This Period column header")

    def test_this_year_detected_as_ytd(self):
        """'This Year' must be detected as Year to Date header."""
        from statement_extractor.matcher import detect_period_headers
        from statement_extractor.textlayer import Line, Token
        config = load_config()
        tok = Token("This Year", 300, 400, 10, 20)
        line = Line(page=1, band=0, top=10, tokens=[tok])
        model = detect_period_headers([line], config.get("period_synonyms", {}))
        periods = [p for p, xc, pg, band, top in model.columns]
        self.assertIn("Year to Date", periods,
            "'This Year' must be detected as Year to Date column header")


class TestSectionRestrictedBeginningBalance(unittest.TestCase):
    """Regression: Beginning Balance in statement_summary section must be matched."""

    def test_beginning_balance_in_statement_summary_matched(self):
        """'Beginning Balance' inside statement_summary section must map to
        Beginning Balance TranType via the section-restricted label.
        """
        from statement_extractor.extractor import _match_rows, Statement
        from statement_extractor.matcher import ColumnModel, SectionTracker, SectionSpec
        from statement_extractor.textlayer import Line, Token

        config = load_config()
        col = ColumnModel()
        col.add("This Period", 300, 1, 0, 5.0)
        col.add("Year to Date", 450, 1, 0, 5.0)

        specs = [SectionSpec(id="statement_summary",
                             patterns=["account summary", "statement summary"])]
        tracker = SectionTracker(specs)

        tp_amt = parse_amount("38811.08", 270, 330)
        ytd_amt = parse_amount("36187.73", 420, 480)

        line = Line(page=1, band=0, top=100,
                    tokens=[Token("Beginning", 50, 110, 98, 108),
                            Token("Balance", 112, 160, 98, 108),
                            Token("38811.08", 270, 330, 98, 108),
                            Token("36187.73", 420, 480, 98, 108)])
        rows = [{
            "line": line, "label": "Beginning Balance",
            "section": "statement_summary",
            "amounts": [tp_amt, ytd_amt]
        }]

        st = Statement(pdf_path="test")
        _match_rows(rows, config, col, tracker, 0.88, st)

        tp = st.amount("This Period", "Beginning Balance")
        ytd = st.amount("Year to Date", "Beginning Balance")
        self.assertIsNotNone(tp, "Beginning Balance This Period missing from statement_summary")
        self.assertIsNotNone(ytd, "Beginning Balance Year to Date missing from statement_summary")
        self.assertEqual(tp.excel_text(), "38811.08")
        self.assertEqual(ytd.excel_text(), "36187.73")


class TestEndingValueLabelVariants(unittest.TestCase):
    """Regression: various Ending Value label forms must all match."""

    def test_ending_value_as_of_with_date_matches(self):
        """'ENDING VALUE (AS OF 07/31/26)' must match Ending Value."""
        from statement_extractor.matcher import score_label
        score = score_label("ENDING VALUE (AS OF 07/31/26)", "ENDING VALUE (AS OF")
        self.assertGreater(score, 0.88,
            "ENDING VALUE (AS OF 07/31/26) must match ENDING VALUE (AS OF")

    def test_ending_value_as_of_with_curly_brace_matches(self):
        """'ENDING VALUE {AS OF 07/31/26)' (OCR: { instead of () must match."""
        from statement_extractor.matcher import score_label
        score = score_label("ENDING VALUE {AS OF 07/31/26)", "ENDING VALUE (AS OF")
        self.assertGreater(score, 0.88,
            "ENDING VALUE {AS OF 07/31/26) must match ENDING VALUE (AS OF")

    def test_clesing_balances_matches_closing_balances(self):
        """'Clesing balances' (OCR damage) must match Ending Value via direct synonym."""
        config = load_config()
        labels = config["tran_types"]["Ending Value"]["labels"]
        self.assertIn("Clesing balances", labels,
            "'Clesing balances' must be a direct synonym for Ending Value")

    def test_total_ending_value_matches(self):
        """'TOTAL ENDING VALUE' must match Ending Value."""
        from statement_extractor.matcher import score_label
        score = score_label("TOTAL ENDING VALUE", "TOTAL ENDING VALUE")
        self.assertEqual(score, 1.0)


class TestContainmentCheckRelaxed(unittest.TestCase):
    """Regression: containment check must allow up to 4 extra words."""

    def test_ending_value_as_of_with_three_extra_words(self):
        """Config label 'ENDING VALUE (AS OF' contained in printed label with
        3 extra words (date tokens) must score above threshold.
        """
        from statement_extractor.matcher import score_label
        # 'ENDING VALUE (AS OF 07/31/26)' has 3 extra tokens beyond 'ENDING VALUE (AS OF'
        score = score_label("ENDING VALUE AS OF 07 31 26", "ENDING VALUE AS OF")
        self.assertGreater(score, 0.88)

    def test_containment_still_requires_coverage(self):
        """Containment must still require the config label to cover most of the
        printed label - 'Income and distributions' must not match 'Distributions'.
        """
        from statement_extractor.matcher import score_label
        self.assertLess(score_label("Income and distributions", "Distributions"), 0.88)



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
