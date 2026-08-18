#!/usr/bin/env python3
"""Extract custodial-statement figures from PDF and write them into the Excel template.

    python3 extract_statement.py statement.pdf --template HDFC_Account_Summary.xlsx

Works on PDFs with a real text layer and on scanned/printed-to-image PDFs (via
Tesseract OCR). Layout, colour and position are irrelevant - matching is done on
the printed labels, so a new custodian usually needs only new label synonyms in
field_map.json.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys

from statement_extractor.extractor import extract_statements, load_config
from statement_extractor.excel_writer import (write_combined, write_sheets,
                                             write_statement)
from statement_extractor.textlayer import ExtractionError


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="extract_statement.py",
        description="Extract financial data from custodial statement PDFs into the Excel template.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("pdf", nargs="+", help="statement PDF(s); glob patterns are accepted")
    p.add_argument("-t", "--template", required=True, help="the Excel template to fill")
    p.add_argument("-o", "--out", help="output .xlsx (default: <pdf name>_extracted.xlsx)")
    p.add_argument("--outdir", help="directory for outputs when processing many PDFs")
    p.add_argument("-c", "--config", help="field_map.json to use (default: alongside this script)")

    p.add_argument("--account", help="override the account number written to column A")
    p.add_argument("--custodian", help="override the custodian written to column B")
    p.add_argument("--report-date", type=int, help="override the report date (YYYYMMDD)")

    p.add_argument("--split-accounts", choices=["auto", "never", "always"], default="auto",
                   help="split a PDF that carries several accounts (default: auto). "
                        "'never' treats the whole file as one account.")
    p.add_argument("--multi-account-output", choices=["sheets", "files", "stacked"],
                   default="sheets",
                   help="how to lay out a PDF holding several accounts: 'sheets' (default) "
                        "one workbook with a worksheet per account; 'files' a separate "
                        "workbook per account; 'stacked' one sheet with the template's rows "
                        "repeated per account")
    p.add_argument("--combine", action="store_true",
                   help="shorthand for --multi-account-output stacked")

    p.add_argument("--ocr", choices=["auto", "force", "never"], default="auto",
                   help="OCR policy for pages without a text layer (default: auto)")
    p.add_argument("--dpi", type=int, default=600, help="render resolution for OCR (default: 600)")
    p.add_argument("--threshold", type=float, default=0.88,
                   help="label match confidence, 0-1 (default: 0.88)")

    p.add_argument("--numeric", action="store_true",
                   help="write real numbers instead of the template's text amounts")
    p.add_argument("--no-extra-sheets", action="store_true",
                   help="skip the Holdings / Unmapped / Audit sheets")
    p.add_argument("--keep-existing", action="store_true",
                   help="leave the template's existing amounts in rows this PDF did not supply "
                        "(default: clear them, so one workbook never mixes two statements)")
    p.add_argument("--json", dest="json_out", action="store_true",
                   help="also write the full extraction next to the workbook as .json")
    p.add_argument("--audit", action="store_true", help="print every match to the console")
    p.add_argument("--dump-lines", help="write the parsed PDF lines to this file (layout debugging)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def expand_inputs(patterns) -> list:
    files = []
    for pattern in patterns:
        hits = sorted(glob.glob(pattern)) if any(ch in pattern for ch in "*?[") else [pattern]
        for h in hits:
            if not os.path.isfile(h):
                raise SystemExit(f"error: no such file: {h}")
            files.append(h)
    if not files:
        raise SystemExit("error: no input PDFs matched")
    return files


def output_path_for(pdf: str, args, suffix: str = "") -> str:
    """Where one workbook goes. *suffix* names the account when a PDF holds several."""
    if args.out and len(expand_inputs(args.pdf)) == 1 and not suffix:
        return args.out
    stem = os.path.splitext(os.path.basename(pdf))[0]
    if args.out and len(expand_inputs(args.pdf)) == 1:
        stem = os.path.splitext(os.path.basename(args.out))[0]
        directory = os.path.dirname(os.path.abspath(args.out))
    else:
        directory = args.outdir or os.path.dirname(os.path.abspath(pdf))
    os.makedirs(directory, exist_ok=True)
    name = f"{stem}_{suffix}_extracted.xlsx" if suffix else f"{stem}_extracted.xlsx"
    return os.path.join(directory, name)


def dump_lines(doc_lines, path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for ln in doc_lines:
            fh.write(f"p{ln.page} b{ln.band} y={ln.top:7.1f}  {ln.text}\n")


def report_account(statement, indent: str = "  ") -> None:
    print(f"{indent}matched        : {len(statement.matches)} TranTypes, "
          f"{len(statement.values)} period values")
    if statement.account_count > 1:
        pages = ", ".join(f"p{p}" for p in statement.pages)
        print(f"{indent}pages          : {pages}  (found by: {statement.account_reason})")


def print_audit(statement, indent: str = "  ") -> None:
    print(f"\n{indent}--- matches ---")
    for m in statement.matches:
        print(indent + " " + m.describe())
    if statement.unmapped:
        print(f"\n{indent}--- lines with numbers that no TranType claimed ---")
        for row in statement.unmapped:
            vals = ", ".join(row["values"])
            print(f"{indent} p{row['page']} [{row['section'] or '-'}] {row['label']}  ({vals})")


def process(pdf: str, args, config: dict) -> int:
    print(f"\n=== {os.path.basename(pdf)} ===")
    statements = extract_statements(pdf, config, ocr=args.ocr, dpi=args.dpi,
                                    threshold=args.threshold,
                                    split=args.split_accounts, verbose=args.verbose)
    first = statements[0]

    sources = ", ".join(f"p{i+1}:{s}" for i, s in enumerate(first.page_sources))
    print(f"  pages          : {sources}")
    if len(statements) == 1:
        print(f"  custodian      : {first.custodian or '(not found - use --custodian)'}")
        print(f"  period         : {first.period_start} - {first.period_end}")
    for warning in first.warnings:
        print(f"  WARNING        : {warning}")

    if len(statements) == 1:
        print(f"  account number : "
              f"{first.account_number or '(not found - use --account)'}")
        report_account(first)
        if args.audit:
            print_audit(first)
    else:
        print(f"  accounts       : {len(statements)} found in this PDF")
        for statement in statements:
            print(f"\n  [{statement.account_index + 1}/{len(statements)}] "
                  f"{statement.account_label}")
            print(f"      custodian      : {statement.custodian or '(not found)'}")
            print(f"      period         : {statement.period_start} - {statement.period_end}")
            report_account(statement, indent="      ")
            if args.audit:
                print_audit(statement, indent="      ")

    mode = "stacked" if args.combine else args.multi_account_output
    shared = dict(config=config, account_number=args.account, custodian=args.custodian,
                  report_date=args.report_date, numeric=args.numeric,
                  extra_sheets=not args.no_extra_sheets)

    written = []
    if len(statements) == 1:
        out = output_path_for(pdf, args)
        report = write_statement(first, args.template, out,
                                 keep_existing=args.keep_existing, **shared)
        written.append((out, report, statements))
    elif mode == "files":
        for statement in statements:
            out = output_path_for(pdf, args, suffix=statement.account_label)
            report = write_statement(statement, args.template, out,
                                     keep_existing=args.keep_existing, **shared)
            written.append((out, report, [statement]))
    elif mode == "stacked":
        out = output_path_for(pdf, args)
        report = write_combined(statements, args.template, out, **shared)
        written.append((out, report, statements))
    else:                                   # one worksheet per account
        out = output_path_for(pdf, args)
        report = write_sheets(statements, args.template, out,
                              keep_existing=args.keep_existing, **shared)
        written.append((out, report, statements))

    print()
    for out, report, group in written:
        names = ", ".join(s.account_label for s in group)
        who = "" if len(statements) == 1 else f" [{names}]"
        print(f"  written        : {report['filled']} amounts, {report['dashes']} dashes, "
              f"{report['blank']} rows left blank{who}")
        print(f"  output         : {out}")

        if args.json_out:
            json_path = os.path.splitext(out)[0] + ".json"
            payload = [s.to_dict() for s in group]
            with open(json_path, "w", encoding="utf-8") as fh:
                json.dump(payload if len(payload) > 1 else payload[0], fh, indent=2)
            print(f"  json           : {json_path}")

    if args.dump_lines:
        from statement_extractor.textlayer import load_document
        dump_lines(load_document(pdf, ocr=args.ocr, dpi=args.dpi).lines, args.dump_lines)
        print(f"  lines dumped   : {args.dump_lines}")

    return 0 if any(s.values for s in statements) else 1


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if not os.path.isfile(args.template):
        raise SystemExit(f"error: template not found: {args.template}")

    config = load_config(args.config)
    status = 0
    for pdf in expand_inputs(args.pdf):
        try:
            status |= process(pdf, args, config)
        except ExtractionError as exc:
            print(f"  FAILED: {exc}", file=sys.stderr)
            status |= 2
    return status


if __name__ == "__main__":
    sys.exit(main())
