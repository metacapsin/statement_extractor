# Custodial statement extractor

Reads financial data out of custodial statement PDFs and writes it into the
`HDFC_Account_Summary.xlsx` template.

Statements arrive from many custodians in many designs. The extractor therefore
keys on **what the statement says**, not on where it says it: it finds a printed
label such as *Beginning Net Account Value*, then reads the figures on that
line. Colour, font, position and page order are irrelevant, and supporting a new
custodian is usually a matter of adding label synonyms to `field_map.json`
rather than writing code.

Both kinds of PDF are handled:

* **digital PDFs** with a real text layer are read directly (fast and exact);
* **scanned or printed-to-image PDFs** are rendered and OCR'd.

The supplied `Data Extraction Sample.pdf` is the second kind - it contains no
text at all, only JPEG images - so OCR is not optional for it.

## Install

```bash
brew install tesseract poppler          # macOS; Linux: apt install tesseract-ocr poppler-utils
pip3 install -r requirements.txt
```

`reportlab` is only needed to regenerate the test PDFs.

## Use

```bash
python3 extract_statement.py "Data Extraction Sample.pdf" --template HDFC_Account_Summary.xlsx
```

The workbook is written next to the PDF as `<name>_extracted.xlsx`. The template
itself is never modified.

A whole folder at once:

```bash
python3 extract_statement.py "statements/*.pdf" --template HDFC_Account_Summary.xlsx --outdir out/
```

Useful options:

| Option | Purpose |
| --- | --- |
| `--audit` | print every match, and every line with figures that no TranType claimed |
| `--account` / `--custodian` / `--report-date` | supply identifiers the PDF does not print |
| `--numeric` | write real numbers instead of the template's text amounts |
| `--json` | dump the full extraction beside the workbook for diffing |
| `--dump-lines FILE` | write the parsed lines with their coordinates, for diagnosing a new layout |
| `--ocr force\|never` | override OCR auto-detection |
| `--dpi` | OCR render resolution (default 600; lower is faster, less accurate) |
| `--keep-existing` | leave the template's own amounts in rows this PDF did not supply |
| `--split-accounts never` | treat a multi-account PDF as a single account |
| `--multi-account-output` | `sheets` (default), `files`, or `stacked` |

## PDFs holding several accounts

Custodians bundle several accounts into one statement, and a "bankwise" file can
hold several *institutions*. This must not be ignored: two accounts each print a
"Beginning Value", and whichever the matcher reached first would silently win.
Accounts are detected and extracted separately, with no configuration needed.

```
=== Sample Stmt Bankwise.pdf ===
  accounts       : 6 found in this PDF
  [1/6] 4400-3562   Wells Fargo Advisors   20260601-20260630   13 TranTypes
  [2/6] BANK_2      Baird                          -20260731    3 TranTypes
  [3/6] BANK_3      (not found)            20260701-20260731    9 TranTypes
```

**One worksheet per account** is the default: a single workbook whose sheets are
named after each account, every sheet keeping the template's own 54 TranType
rows x 2 periods. `--multi-account-output files` writes a separate workbook per
account instead; `stacked` puts everything on one sheet with the rows repeated
per account (column A tells them apart).

Each account carries **its own** custodian, reporting period and account number.
Nothing is inherited across accounts: a bank that does not print its name leaves
the cell blank rather than borrowing its neighbour's, and the template's own
placeholder is never left in place.

A new account is recognised by any of, in order of confidence:

1. **an account number** on the page (`account_number_patterns`);
2. **wording that introduces an account** (`account_start_patterns`) - including
   plain captions such as `BANK 3`, and phrases like *"This account is enrolled
   in ..."*;
3. **a second beginning-value row** (`account_start_labels`).

Rule 3 is a *fallback only*, used when the document labels nothing itself.
Applying it to a labelled document splits single accounts in two, because a bank
announces itself and then prints its opening value - and some print more than
one ("Opening account value" *and* "Opening balances").

All three lists live in `field_map.json`; add your custodian's wording there.

Three details that matter in practice. Accounts stack **down** the page while
columns run across it, so a boundary is a vertical position applying to every
column below it. An account continued onto a later page reprints its number, so
blocks naming the same account are reunited rather than counted twice. And a
block holding no figures is a caption or letterhead for the account *below* it -
which is where the custodian's name is printed - so it is folded forwards.

Use `--split-accounts never` to force single-account behaviour, or `--audit` to
see which rows went to which account. Either policy warns when it is about to
cost you data:

```
WARNING : this PDF looks like it holds 3 accounts, but --split-accounts=never
          was given: their figures are merged into one statement and only the
          first value found for each TranType is kept
```

## How it works

```
PDF ──> text layer (pdfplumber)  ─┐
   └──> render + OCR (Tesseract) ─┴─> positioned tokens
                                        │
                        column segmentation (recursive XY-cut)
                                        │
                             lines, grouped per column band
                                        │
                    label ──── fuzzy match ────> TranType (field_map.json)
                    figures ── column model ──> This Period / Year to Date
                                        │
                                 Excel template
```

Two parts are worth knowing about when debugging:

**Column segmentation.** A statement that prints two tables side by side would
otherwise glue an unrelated row onto every line. Gutters are found by looking
for vertical whitespace, descending into row blocks when no full-height gutter
exists. A gap is only treated as a gutter when both sides carry their own row
labels - the gap between a table's labels and its amounts looks identical
otherwise, and cutting there would divorce every figure from its label.

**Label matching.** Comparison is on normalised text, tolerant of OCR damage
(`Ch ange in Investment Value`, `Accrued Interest (Al)`), but deliberately
strict about words that change meaning: `Interest` never matches
`Total Taxable - Interest`, and `Credit Balance` never matches
`Credit Balance Interest`.

## OCR accuracy

OCR is not perfect on low-resolution scans. On the supplied sample, at the
default 600 dpi, 16 TranTypes and 30 period values are recovered correctly, and
one row is lost because Tesseract does not recognise the word *Taxable* in the
Income Summary heading at all. Always spot-check the **Audit** sheet before
relying on a batch. Raising `--dpi` helps; below 400 dpi accuracy degrades
sharply on small figures.

Guards against the ways OCR corrupts money in particular:

* numbers split across tokens are rejoined (`$2,457` + `,602.71`), and only
  across a thousands separator, so a value and its percentage are never merged;
* a thousands comma misread as a decimal point is repaired: `($4,733.11)` read
  as `($4.733.11)` must not silently become -473,311, so a final group of
  exactly two digits is treated as cents;
* a leading `~` is read as the minus sign it almost always is;
* a `-` that OCR reads as `:` is restored when it stands alone in an amount
  column, so the figure does not shift into the wrong period column;
* rows are grouped by vertical overlap rather than a fixed gap, so an amount set
  in a different size from its label stays on the same row.

## Tests

```bash
python3 tests/test_extractor.py \
    --pdf "Data Extraction Sample.pdf" \
    --template HDFC_Account_Summary.xlsx
```

The synthetic PDFs are generated on the fly with deliberately unfamiliar
layouts, wording and column captions, and run without Tesseract. `--pdf` adds an
end-to-end check of the scanned sample against 28 figures read off the page by
eye; `--template` adds the workbook-writing checks.

## Known limits

* **Account identity depends on the statement printing it.** Where a statement
  prints an account number it is used; otherwise the caption that introduces the
  block (`BANK 3`) names it, and failing that the accounts are numbered
  positionally. Pass `--account` when you know which is which.
* Custodian and period are only filled when that account prints them - blank
  means "this account did not say", not "unknown bank". A custodian name that
  runs into a security's name (*Fidelity Government Money Market*) is treated as
  a holding, not the institution.
* Around 36 of the 54 TranTypes have no source on statements of this shape and
  stay blank until a custodian that prints them is encountered.
* OCR quality is the main limit on scanned files - see above.
