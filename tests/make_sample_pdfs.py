#!/usr/bin/env python3
"""Generate synthetic statement PDFs used by test_extractor.py.

These deliberately look nothing like the Merrill Lynch sample: different
custodian, different colours, different column captions, different label
wording and a different running order. If the extractor still finds the same
concepts, the matching really is layout-independent.

    python3 tests/make_sample_pdfs.py
"""

from __future__ import annotations

import os

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

HERE = os.path.dirname(os.path.abspath(__file__))
WIDTH, HEIGHT = A4

# What the generated PDFs are expected to yield, so the test can assert on it.
EXPECTED_ALPHA = {
    ("This Period", "Beginning Balance"): "1500000.00",
    ("This Period", "Deposits/Additions"): "25000.00",
    ("This Period", "Withdrawals/Substraction"): "-40000.00",
    ("This Period", "Ending Value"): "1512345.67",
    ("This Period", "Fees"): "-1250.00",
    ("This Period", "Taxable Dividend"): "3210.99",
    ("This Period", "Taxable - Interest"): "45.10",
    ("Year to Date", "Beginning Balance"): "1400000.00",
    ("Year to Date", "Deposits/Additions"): "125000.00",
    ("Year to Date", "Withdrawals/Substraction"): "-90000.00",
    ("Year to Date", "Ending Value"): "1512345.67",
    ("Year to Date", "Fees"): "-8750.00",
    ("Year to Date", "Taxable Dividend"): "21400.55",
    ("Year to Date", "Taxable - Interest"): "612.40",
}


def _row(c, y, label, this_period, ytd, bold=False, indent=0):
    c.setFont("Helvetica-Bold" if bold else "Helvetica", 9)
    c.drawString(60 + indent, y, label)
    c.drawRightString(400, y, this_period)
    c.drawRightString(520, y, ytd)


def build_alpha(path: str) -> None:
    """A single-column statement in a different house style."""
    c = canvas.Canvas(path, pagesize=A4)

    c.setFillColor(colors.HexColor("#1f4e79"))
    c.rect(0, HEIGHT - 70, WIDTH, 70, stroke=0, fill=1)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(60, HEIGHT - 45, "HDFC Securities")
    c.setFont("Helvetica", 10)
    c.drawString(400, HEIGHT - 45, "Statement of Account")

    c.setFillColor(colors.black)
    c.setFont("Helvetica", 9)
    c.drawString(60, HEIGHT - 95, "Account Number: 482-91043")
    c.drawString(60, HEIGHT - 110, "Statement Period: 01 July 2026 to 31 July 2026")

    y = HEIGHT - 150
    c.setFont("Helvetica-Bold", 12)
    c.setFillColor(colors.HexColor("#1f4e79"))
    c.drawString(60, y, "Portfolio Value Summary")
    c.setFillColor(colors.black)

    y -= 20
    c.setFont("Helvetica-Bold", 9)
    c.drawRightString(400, y, "Current Period")
    c.drawRightString(520, y, "YTD")
    c.line(60, y - 4, 520, y - 4)

    y -= 18
    for label, tp, ytd in [
        ("Opening Value", "1,500,000.00", "1,400,000.00"),
        ("Contributions", "25,000.00", "125,000.00"),
        ("Distributions", "(40,000.00)", "(90,000.00)"),
        ("Management Fees", "(1,250.00)", "(8,750.00)"),
        ("Closing Value", "1,512,345.67", "1,512,345.67"),
    ]:
        _row(c, y, label, tp, ytd, bold=label.endswith("Value"))
        y -= 16

    y -= 20
    c.setFont("Helvetica-Bold", 12)
    c.setFillColor(colors.HexColor("#1f4e79"))
    c.drawString(60, y, "Income Summary")
    c.setFillColor(colors.black)
    y -= 20
    c.setFont("Helvetica-Bold", 9)
    c.drawRightString(400, y, "Current Period")
    c.drawRightString(520, y, "YTD")
    y -= 18
    for label, tp, ytd in [
        ("Dividends", "3,210.99", "21,400.55"),
        ("Interest", "45.10", "612.40"),
    ]:
        _row(c, y, label, tp, ytd, indent=10)
        y -= 16

    c.showPage()
    c.save()


def build_beta(path: str) -> None:
    """The same figures in a two-column layout with a holdings table beside them.

    Exercises the column-band splitting on a PDF that has a real text layer.
    """
    c = canvas.Canvas(path, pagesize=A4)
    c.setFont("Helvetica-Bold", 14)
    c.drawString(50, HEIGHT - 60, "Fidelity Investments")
    c.setFont("Helvetica", 9)
    c.drawString(50, HEIGHT - 78, "Account No. 771-40028")
    c.drawString(50, HEIGHT - 92, "Reporting Period: 2026-07-01 - 2026-07-31")

    # left column: value summary
    y = HEIGHT - 130
    c.setFont("Helvetica-Bold", 11)
    c.drawString(50, y, "Change in Account Value")
    y -= 18
    c.setFont("Helvetica-Bold", 8)
    c.drawRightString(200, y, "This Statement")
    c.drawRightString(270, y, "Year to Date")
    y -= 14
    c.setFont("Helvetica", 8)
    for label, tp, ytd in [
        ("Beginning Market Value", "1,500,000.00", "1,400,000.00"),
        ("Deposits", "25,000.00", "125,000.00"),
        ("Withdrawals", "(40,000.00)", "(90,000.00)"),
        ("Advisory Fees", "(1,250.00)", "(8,750.00)"),
        ("Ending Market Value", "1,512,345.67", "1,512,345.67"),
    ]:
        c.drawString(50, y, label)
        c.drawRightString(200, y, tp)
        c.drawRightString(270, y, ytd)
        y -= 13

    # right column: an independent holdings table at the same heights
    y = HEIGHT - 130
    c.setFont("Helvetica-Bold", 11)
    c.drawString(330, y, "Top Holdings")
    y -= 18
    c.setFont("Helvetica-Bold", 8)
    c.drawString(330, y, "Description")
    c.drawRightString(500, y, "Value")
    c.drawRightString(545, y, "%")
    y -= 14
    c.setFont("Helvetica", 8)
    for name, value, pct in [
        ("Acme Industries Ltd", "750,000", "50%"),
        ("Global Bond Fund", "500,000", "33%"),
        ("Cash Reserve", "262,345", "17%"),
    ]:
        c.drawString(330, y, name)
        c.drawRightString(500, y, value)
        c.drawRightString(545, y, pct)
        y -= 13

    y -= 30
    c.setFont("Helvetica-Bold", 11)
    c.drawString(330, y, "Income Summary")
    y -= 18
    c.setFont("Helvetica-Bold", 8)
    c.drawRightString(500, y, "This Statement")
    c.drawRightString(560, y, "Year to Date")
    y -= 14
    c.setFont("Helvetica", 8)
    for label, tp, ytd in [("Dividends", "3,210.99", "21,400.55"),
                           ("Interest", "45.10", "612.40")]:
        c.drawString(330, y, label)
        c.drawRightString(500, y, tp)
        c.drawRightString(560, y, ytd)
        y -= 13

    c.showPage()
    c.save()


# Three accounts on one statement, as a custodian normally bundles them.
EXPECTED_MULTI = {
    "300-11111": {
        ("This Period", "Beginning Balance"): "800000.00",
        ("Year to Date", "Beginning Balance"): "780000.00",
        ("This Period", "Ending Value"): "812500.00",
        ("This Period", "Fees"): "-500.00",
    },
    "300-22222": {
        ("This Period", "Beginning Balance"): "1250000.00",
        ("Year to Date", "Beginning Balance"): "1190000.00",
        ("This Period", "Ending Value"): "1301750.25",
        ("This Period", "Fees"): "-975.00",
    },
    "300-33333": {
        ("This Period", "Beginning Balance"): "45000.00",
        ("Year to Date", "Beginning Balance"): "44000.00",
        ("This Period", "Ending Value"): "46120.80",
        ("This Period", "Fees"): "-125.00",
    },
}

MULTI_NAMES = {
    "300-11111": "SMITH FAMILY TRUST",
    "300-22222": "ACME PENSION FUND",
    "300-33333": "J DOE ROLLOVER IRA",
}


def build_multi(path: str) -> None:
    """One PDF, three accounts, each with its own number, name and figures.

    Account 2 is split across a page break on purpose: its rows must stay with
    account 2 rather than being swept into whatever the next page starts with.
    """
    c = canvas.Canvas(path, pagesize=A4)

    def header():
        c.setFont("Helvetica-Bold", 13)
        c.drawString(50, HEIGHT - 50, "Northern Trust")
        c.setFont("Helvetica", 8)
        c.drawString(50, HEIGHT - 64, "Reporting Period: 01 July 2026 to 31 July 2026")

    def account_block(y, number, rows, title_only=False):
        c.setFont("Helvetica-Bold", 11)
        c.drawString(50, y, MULTI_NAMES[number])
        y -= 14
        c.setFont("Helvetica", 8)
        c.drawString(50, y, f"Account Number: {number}")
        y -= 18
        if not title_only:
            c.setFont("Helvetica-Bold", 8)
            c.drawRightString(360, y, "This Period")
            c.drawRightString(470, y, "Year to Date")
            y -= 13
        c.setFont("Helvetica", 8)
        for label, tp, ytd in rows:
            c.drawString(50, y, label)
            c.drawRightString(360, y, tp)
            c.drawRightString(470, y, ytd)
            y -= 13
        return y - 22

    header()
    y = HEIGHT - 100
    y = account_block(y, "300-11111", [
        ("Beginning Value", "800,000.00", "780,000.00"),
        ("Deposits", "10,000.00", "30,000.00"),
        ("Withdrawals", "(2,000.00)", "(9,000.00)"),
        ("Advisory Fees", "(500.00)", "(3,500.00)"),
        ("Ending Value", "812,500.00", "812,500.00"),
    ])
    # Account 2 starts on page 1 and continues onto page 2.
    c.setFont("Helvetica-Bold", 11)
    c.drawString(50, y, MULTI_NAMES["300-22222"])
    y -= 14
    c.setFont("Helvetica", 8)
    c.drawString(50, y, "Account Number: 300-22222")
    y -= 18
    c.setFont("Helvetica-Bold", 8)
    c.drawRightString(360, y, "This Period")
    c.drawRightString(470, y, "Year to Date")
    y -= 13
    c.setFont("Helvetica", 8)
    for label, tp, ytd in [("Beginning Value", "1,250,000.00", "1,190,000.00"),
                           ("Deposits", "25,000.00", "95,000.00")]:
        c.drawString(50, y, label)
        c.drawRightString(360, y, tp)
        c.drawRightString(470, y, ytd)
        y -= 13

    c.showPage()
    header()
    y = HEIGHT - 100
    c.setFont("Helvetica-Bold", 9)
    c.drawString(50, y, "Account Number: 300-22222 (continued)")
    y -= 20
    c.setFont("Helvetica-Bold", 8)
    c.drawRightString(360, y, "This Period")
    c.drawRightString(470, y, "Year to Date")
    y -= 13
    c.setFont("Helvetica", 8)
    for label, tp, ytd in [("Withdrawals", "(4,000.00)", "(18,000.00)"),
                           ("Advisory Fees", "(975.00)", "(6,825.00)"),
                           ("Ending Value", "1,301,750.25", "1,301,750.25")]:
        c.drawString(50, y, label)
        c.drawRightString(360, y, tp)
        c.drawRightString(470, y, ytd)
        y -= 13
    y -= 30

    account_block(y, "300-33333", [
        ("Beginning Value", "45,000.00", "44,000.00"),
        ("Deposits", "1,000.00", "4,000.00"),
        ("Withdrawals", "(300.00)", "(1,200.00)"),
        ("Advisory Fees", "(125.00)", "(875.00)"),
        ("Ending Value", "46,120.80", "46,120.80"),
    ])

    c.showPage()
    c.save()


def main() -> None:
    build_alpha(os.path.join(HERE, "sample_alpha.pdf"))
    build_beta(os.path.join(HERE, "sample_beta.pdf"))
    build_multi(os.path.join(HERE, "sample_multi.pdf"))
    build_bankwise(os.path.join(HERE, "sample_bankwise.pdf"))
    print("wrote sample_alpha/beta/multi/bankwise PDFs in", HERE)




# Three institutions in one file, each with its own house style, vocabulary and
# reporting period - the shape of a "bankwise" bundle.
EXPECTED_BANKWISE = {
    "4400-3562": {          # names itself, so its number wins over the caption
        "custodian": "Wells Fargo Advisors", "report_date": 20260630,
        "detected_by": "account number",
        "values": {
            ("This Period", "Beginning Balance"): "7999202.23",
            ("Year to Date", "Beginning Balance"): "7603185.17",
            ("This Period", "Withdrawals/Substraction"): "-45000.00",
            ("This Period", "Ending Value"): "8103896.00",
        },
    },
    "BANK 2": {
        "custodian": "Baird", "report_date": 20260731,
        "detected_by": "account heading",
        "values": {
            ("This Period", "Beginning Balance"): "38811.08",
            ("Year to Date", "Beginning Balance"): "36187.73",
            ("This Period", "Change in Value"): "-121.36",
        },
    },
    "BANK 3": {
        "custodian": "UBS", "report_date": 20260731,
        "detected_by": "account heading",
        "values": {
            ("This Period", "Beginning Balance"): "221921.13",
            ("This Period", "Fees"): "-4733.11",     # the misread-decimal case
        },
    },
}


def build_bankwise(path: str) -> None:
    c = canvas.Canvas(path, pagesize=A4)

    def caption(y, text):
        c.setFont("Helvetica", 11)
        c.drawCentredString(WIDTH / 2, y, text)

    def table(y, rows, left="This Period", right="Year to Date"):
        c.setFont("Helvetica-Bold", 8)
        c.drawRightString(360, y, left)
        c.drawRightString(470, y, right)
        y -= 13
        c.setFont("Helvetica", 8)
        for label, tp, ytd in rows:
            c.drawString(50, y, label)
            c.drawRightString(360, y, tp)
            if ytd:
                c.drawRightString(470, y, ytd)
            y -= 13
        return y

    # --- BANK 1: Wells Fargo, June, "This Period / This Year" ----------------
    caption(HEIGHT - 60, "BANK 1")
    c.setFont("Helvetica-Bold", 12)
    c.drawString(50, HEIGHT - 100, "WELLS FARGO Advisors")
    c.setFont("Helvetica", 8)
    c.drawString(50, HEIGHT - 116, "ACCOUNT NUMBER: 4400-3562")
    c.drawString(50, HEIGHT - 128, "JUNE 1, 2026 - JUNE 30, 2026")
    table(HEIGHT - 155, [
        ("Opening value", "7,999,202.23", "7,603,185.17"),
        ("Cash deposited", "0.00", "0.00"),
        ("Cash withdrawn", "-45,000.00", "-244,862.93"),
        ("Closing value", "8,103,896.00", "8,103,896.00"),
    ], left="This Period", right="This Year")

    # --- BANK 2: Baird, July --------------------------------------------------
    caption(HEIGHT - 300, "BANK 2")
    c.setFont("Helvetica-Bold", 12)
    c.drawString(50, HEIGHT - 335, "Baird PREMIER CLIENT STATEMENT")
    c.setFont("Helvetica", 8)
    c.drawString(50, HEIGHT - 350, "Statement Period: July 1, 2026 to July 31, 2026")
    table(HEIGHT - 375, [
        ("Beginning Balance", "38,811.08", "36,187.73"),
        ("Income and Distributions", "25.13", "401.23"),
        ("Change in Value", "-121.36", "2,296.82"),
    ])

    # --- BANK 3: UBS, July. Its own opening value must not split the block ----
    caption(HEIGHT - 520, "BANK 3")
    c.setFont("Helvetica-Bold", 12)
    c.drawString(50, HEIGHT - 555, "UBS Financial Services")
    c.setFont("Helvetica", 8)
    c.drawString(50, HEIGHT - 570, "Reporting Period: (7/1/26-7/31/26)")
    y = table(HEIGHT - 595, [
        ("Opening account value", "221,921.13", "220,863.81"),
        ("Account Fees", "($4.733.11)", "($13,661.83)"),   # OCR-style misread
    ])
    # A second opening-ish row inside the same bank.
    c.setFont("Helvetica", 8)
    c.drawString(50, y - 10, "Opening balances")
    c.drawRightString(360, y - 10, "145,045.13")
    c.drawRightString(470, y - 10, "136,623.81")

    c.showPage()
    c.save()


if __name__ == "__main__":
    main()
