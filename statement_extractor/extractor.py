"""Turn a statement PDF into the flat TranType/Amount records the template wants."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .accounts import assign_account_numbers, describe, segment
from .matcher import (ColumnModel, SectionSpec, SectionTracker,
                      detect_period_headers, normalize, score_label)
from .numbers import Amount, parse_amount, parse_dates, to_yyyymmdd
from .textlayer import Document, Line, load_document

DEFAULT_CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "field_map.json")

MATCH_THRESHOLD = 0.88


@dataclass
class Match:
    tran_type: str
    matched_label: str
    label_rank: int
    score: float
    line_label: str
    page: int
    section: str
    amounts: Dict[str, Amount]

    def describe(self) -> str:
        cells = ", ".join(f"{k}={v.excel_text()}" for k, v in sorted(self.amounts.items()))
        return (f"{self.tran_type:<38} <- p{self.page} "
                f"[{self.section or '-'}] '{self.line_label}'  ({cells})  "
                f"score={self.score:.2f}")


@dataclass
class Statement:
    pdf_path: str
    account_number: Optional[str] = None
    account_name: Optional[str] = None
    account_index: int = 0
    account_count: int = 1
    account_reason: str = "whole document"
    pages: List[int] = field(default_factory=list)
    custodian: Optional[str] = None
    report_date: Optional[int] = None
    period_start: Optional[int] = None
    period_end: Optional[int] = None
    values: Dict[Tuple[str, str], Amount] = field(default_factory=dict)
    matches: List[Match] = field(default_factory=list)
    holdings: List[dict] = field(default_factory=list)
    unmapped: List[dict] = field(default_factory=list)
    page_sources: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def amount(self, period: str, tran_type: str) -> Optional[Amount]:
        return self.values.get((period, tran_type))

    @property
    def account_label(self) -> str:
        """A short, filename-safe identifier for this account."""
        raw = self.account_number or self.account_name
        if not raw:
            return f"account{self.account_index + 1}"
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("_")
        return cleaned or f"account{self.account_index + 1}"

    def to_dict(self) -> dict:
        return {
            "pdf": os.path.basename(self.pdf_path),
            "account_number": self.account_number,
            "account_name": self.account_name,
            "account_index": self.account_index,
            "account_count": self.account_count,
            "account_detected_by": self.account_reason,
            "pages": self.pages,
            "warnings": self.warnings,
            "custodian": self.custodian,
            "report_date": self.report_date,
            "period_start": self.period_start,
            "period_end": self.period_end,
            "page_sources": self.page_sources,
            "values": {f"{p}|{t}": a.excel_text() for (p, t), a in sorted(self.values.items())},
            "holdings": self.holdings,
            "unmapped": self.unmapped,
        }


def load_config(path: Optional[str] = None) -> dict:
    with open(path or DEFAULT_CONFIG, encoding="utf-8") as fh:
        return json.load(fh)


# --------------------------------------------------------------------------- #

def _split_label_and_amounts(line: Line) -> Tuple[str, List[Amount]]:
    """Split a line into its leading text label and the amounts that follow."""
    amounts: List[Amount] = []
    first_amount_index: Optional[int] = None

    for i, tok in enumerate(line.tokens):
        amt = parse_amount(tok.text, tok.x0, tok.x1)
        if amt is not None:
            if first_amount_index is None:
                first_amount_index = i
            amounts.append(amt)
        elif first_amount_index is None:
            continue

    label_tokens = line.tokens if first_amount_index is None else line.tokens[:first_amount_index]
    label = " ".join(t.text for t in label_tokens).strip(" .:*·•")
    return label, amounts


def _is_footnote(label: str) -> bool:
    """Long prose lines (disclaimers) never carry table values."""
    return len(label.split()) > 12


def _is_date_line(line: Line, amounts: List[Amount]) -> bool:
    """True for period captions like 'July 01, 2026 - July 31, 2026'.

    Their year numbers otherwise look exactly like amounts.
    """
    if not parse_dates(line.text):
        return False
    real = [a for a in amounts if not a.is_dash and a.value is not None]
    if not real:
        return True
    # Years and day-of-month numbers only - anything else means the line is
    # carrying a genuine figure alongside a date.
    return all(a.value == a.value.to_integral_value()
               and (1900 <= a.value <= 2100 or 1 <= a.value <= 31)
               for a in real)


def _parse_label_spec(spec: str) -> Tuple[str, str]:
    """'income_summary|Total' -> ('income_summary', 'Total')."""
    if "|" in spec:
        section, text = spec.split("|", 1)
        return section.strip(), text.strip()
    return "", spec.strip()


def _extract_metadata(lines, config: dict, statement: Statement) -> None:
    """Read custodian, period and account number off a set of lines.

    A file holding several banks prints a different custodian and often a
    different reporting period for each, so this runs per account block and only
    falls back to the whole document when a block prints none of its own.
    """
    full_lines = [ln.text for ln in lines]

    # --- reporting period -------------------------------------------------- #
    ranges: List[Tuple[tuple, tuple]] = []
    singles: List[tuple] = []
    for text in full_lines:
        found = parse_dates(text)
        found = [d for d in found if 1990 <= d[0] <= 2100]
        if len(found) >= 2 and re.search(r"[-–—]|\bto\b|\bthrough\b", text, re.I):
            ranges.append((found[0], found[-1]))
        singles.extend(found)

    if ranges:
        start, end = max(ranges, key=lambda r: to_yyyymmdd(r[1]))
        statement.period_start = to_yyyymmdd(start)
        statement.period_end = to_yyyymmdd(end)
    elif singles:
        statement.period_end = to_yyyymmdd(max(singles))
    statement.report_date = statement.period_end

    # --- custodian --------------------------------------------------------- #
    # Several custodians share a name with the funds they hold, so a match that
    # runs straight into a security's name ("Fidelity Government Money Market")
    # is a holding, not the institution issuing the statement.
    blob = normalize(" ".join(full_lines))
    blocked = set(config.get("custodian_not_followed_by", []))
    for name in config.get("custodians", []):
        needle = normalize(name)
        if not needle:
            continue
        start = 0
        while True:
            at = blob.find(needle, start)
            if at < 0:
                break
            rest = blob[at + len(needle):].split()
            if not rest or rest[0] not in blocked:
                statement.custodian = name
                break
            start = at + len(needle)
        if statement.custodian:
            break

    # --- account number ---------------------------------------------------- #
    for pattern in config.get("account_number_patterns", []):
        rx = re.compile(pattern, re.I)
        for text in full_lines:
            m = rx.search(text)
            if m:
                statement.account_number = (m.group(1) if m.groups() else m.group(0)).strip()
                return


def _collect_holdings(rows: List[dict], statement: Statement) -> None:
    for row in rows:
        label = row["label"]
        amounts = row["amounts"]
        if not label or len(amounts) < 1:
            continue
        if normalize(label) in {"description", "description value percent of account"}:
            continue
        entry = {"description": label,
                 "value": amounts[0].excel_text(),
                 "percent": amounts[1].excel_text() if len(amounts) > 1 else ""}
        statement.holdings.append(entry)


def _build_rows(doc: Document, config: dict) -> Tuple[List[dict], SectionTracker]:
    """One pass over the document, keeping every line that carries figures."""
    specs = [SectionSpec(id=s["id"], patterns=s["patterns"],
                         columns=s.get("columns", "period"))
             for s in config.get("sections", [])]
    tracker = SectionTracker(specs)

    # A caption that introduces an account ("BANK 3") is not a data row: its
    # number is the bank's ordinal, not an amount.
    captions = [re.compile(p, re.I) for p in config.get("account_start_patterns", [])]

    rows: List[dict] = []
    for line in doc.lines:
        label, amounts = _split_label_and_amounts(line)
        section = tracker.section_for(line, label, bool(amounts))
        if not label or _is_footnote(label) or not amounts:
            continue
        if _is_date_line(line, amounts):
            continue
        if any(rx.search(line.text.strip()) for rx in captions):
            continue
        rows.append({"line": line, "label": label, "section": section,
                     "amounts": amounts})
    return rows, tracker


def _match_rows(rows: List[dict], config: dict, columns: ColumnModel,
                tracker: SectionTracker, threshold: float,
                statement: Statement) -> None:
    """Resolve one account's rows onto TranTypes and fill *statement*."""
    candidates: List[Tuple[float, int, float, int, int, str, dict, str]] = []
    for tran_type, cfg in config.get("tran_types", {}).items():
        for rank, spec in enumerate(cfg.get("labels", [])):
            want_section, label_text = _parse_label_spec(spec)
            for row_index, row in enumerate(rows):
                if want_section and row["section"] != want_section:
                    continue
                score = score_label(row["label"], label_text)
                if score < threshold:
                    continue
                money = [a for a in row["amounts"] if not a.is_percent]
                # Confidence first, configured priority only as a tie-break: an
                # exact match on a lower-priority synonym beats an approximate
                # match on a higher-priority one. Ranking the other way round let
                # "Taxable Interest" be claimed by "Taxable Bond Interest".
                candidates.append((-score, rank, -len(money), row["line"].page,
                                   row_index, tran_type, row, label_text))

    candidates.sort()
    used_rows: set = set()
    taken: set = set()
    for neg_score, rank, _, _page, row_index, tran_type, row, label_text in candidates:
        if tran_type in taken or row_index in used_rows:
            continue
        line = row["line"]
        money = [a for a in row["amounts"] if not a.is_percent]
        if not money:
            continue
        spec = tracker.spec(row["section"])
        if spec is not None and spec.columns == "current_prior":
            # Sections like ASSETS print "this month / last month", not
            # "this period / year to date". Only the current column is a
            # meaningful period value; the prior-month column is discarded.
            assigned = {"This Period": money[0]}
        else:
            assigned = columns.assign(line.page, line.band, line.top, money)
        if not assigned:
            continue
        taken.add(tran_type)
        used_rows.add(row_index)
        match = Match(tran_type=tran_type, matched_label=label_text, label_rank=rank,
                      score=-neg_score, line_label=row["label"], page=line.page,
                      section=row["section"], amounts=assigned)
        statement.matches.append(match)
        for period, amount in assigned.items():
            statement.values[(period, tran_type)] = amount

    statement.matches.sort(key=lambda m: (m.page, m.tran_type))

    # ---- everything the template has no home for -------------------------- #
    _collect_holdings([r for r in rows if r["section"] in {"top_holdings", "account_holdings"}],
                      statement)

    for row_index, row in enumerate(rows):
        if row_index in used_rows or row["section"] in {"top_holdings", "account_holdings"}:
            continue
        statement.unmapped.append({
            "page": row["line"].page,
            "section": row["section"],
            "label": row["label"],
            "values": [a.excel_text() for a in row["amounts"]],
        })


def extract_statements(pdf_path: str, config: Optional[dict] = None, *,
                       ocr: str = "auto", dpi: int = 600,
                       threshold: float = MATCH_THRESHOLD,
                       split: str = "auto",
                       verbose: bool = False) -> List[Statement]:
    """Extract a PDF into one :class:`Statement` per account it contains.

    ``split`` is ``auto`` (split when account boundaries are found), ``never``
    (treat the whole file as a single account) or ``always``.
    """
    config = config or load_config()
    doc = load_document(pdf_path, ocr=ocr, dpi=dpi, verbose=verbose)

    rows, tracker = _build_rows(doc, config)
    columns = detect_period_headers(doc.lines, config.get("period_synonyms", {}))

    blocks = segment(doc.lines, rows, config, split=split)
    assign_account_numbers(blocks, config)
    if verbose:
        print(f"  accounts: {describe(blocks)}", file=sys.stderr)

    # Say so when the chosen policy is about to lose data or found nothing.
    warnings: List[str] = []
    if split == "never":
        # Count what splitting would actually have produced, not raw boundaries:
        # a continuation heading is not an extra account.
        would_be = segment(doc.lines, rows, config, split="auto")
        if len(would_be) > 1:
            warnings.append(
                f"this PDF looks like it holds {len(would_be)} accounts, but "
                "--split-accounts=never was given: their figures are merged into one "
                "statement and only the first value found for each TranType is kept")
    elif split == "always" and len(blocks) == 1:
        warnings.append(
            "no account boundaries were found; the file was treated as a single "
            "account. Add this custodian's wording to account_start_patterns or "
            "account_start_labels in field_map.json if it does hold several")

    # Whole-document metadata is only the fallback: a file holding several banks
    # names a different custodian, and often a different reporting period, in
    # each block.
    shared = Statement(pdf_path=pdf_path)
    _extract_metadata(doc.lines, config, shared)

    statements: List[Statement] = []
    for block in blocks:
        statement = Statement(
            pdf_path=pdf_path,
            page_sources=doc.sources,
            account_number=block.account_number,
            account_name=block.account_name,
            account_index=block.index,
            account_count=len(blocks),
            account_reason=block.reason,
            pages=block.pages,
            warnings=list(warnings),
        )
        _extract_metadata(block.lines or doc.lines, config, statement)
        statement.account_number = block.account_number or statement.account_number
        if statement.custodian is None and len(blocks) == 1:
            # With several accounts in one file the document-wide name belongs to
            # whichever bank happened to print it; asserting it for the others
            # would label a statement with the wrong institution.
            statement.custodian = shared.custodian
        if statement.period_end is None:
            statement.period_start = shared.period_start
            statement.period_end = shared.period_end
            statement.report_date = shared.report_date
        _match_rows(block.rows, config, columns, tracker, threshold, statement)
        statements.append(statement)

    # A block that yielded nothing is page furniture, not an account.
    with_values = [s for s in statements if s.values]
    if with_values and len(with_values) < len(statements):
        statements = with_values
        for index, statement in enumerate(statements):
            statement.account_index = index
            statement.account_count = len(statements)

    return statements


def extract_statement(pdf_path: str, config: Optional[dict] = None, *,
                      ocr: str = "auto", dpi: int = 600,
                      threshold: float = MATCH_THRESHOLD,
                      verbose: bool = False) -> Statement:
    """Extract a PDF as a single account, ignoring any account boundaries."""
    return extract_statements(pdf_path, config, ocr=ocr, dpi=dpi,
                              threshold=threshold, split="never",
                              verbose=verbose)[0]
