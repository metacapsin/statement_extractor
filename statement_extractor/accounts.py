"""Splitting a PDF that carries more than one account.

Custodians routinely bundle several accounts into one statement, and a montage
of separate statements can arrive as a single file too. Their figures must not
be merged: two accounts each print a "Beginning Value", and whichever the
matcher happened to reach first would silently win.

Accounts stack **down** the page while columns run across it, so a boundary is a
vertical position - ``(page, y)`` - that applies to every column from there on.
Segmenting a linear list of lines would interleave a two-column page's accounts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .matcher import normalize, score_label
from .textlayer import Line

# Two boundaries closer together than this describe the same account heading.
MERGE_WITHIN_POINTS = 40.0

# How far above a boundary to look for the account's name.
NAME_LOOKBACK_POINTS = 45.0

# A block with fewer amount-bearing rows than this is a stray heading, not an
# account, and is folded back into the block above it.
MIN_ROWS_PER_ACCOUNT = 3


@dataclass
class Boundary:
    page: int
    top: float
    reason: str
    account_number: Optional[str] = None
    account_name: Optional[str] = None
    heading: Optional[str] = None

    @property
    def key(self) -> Tuple[int, float]:
        return (self.page, self.top)


@dataclass
class AccountBlock:
    index: int
    boundary: Optional[Boundary]
    rows: List[dict] = field(default_factory=list)
    lines: List[Line] = field(default_factory=list)
    account_number: Optional[str] = None
    account_name: Optional[str] = None
    reason: str = "whole document"

    @property
    def pages(self) -> List[int]:
        return sorted({r["line"].page for r in self.rows})

    @property
    def label(self) -> str:
        return self.account_number or self.account_name or f"account {self.index + 1}"


def _looks_like_name(text: str) -> bool:
    """A statement titles an account with a short line of words and no figures."""
    stripped = text.strip(" .:|")
    if not stripped or any(c.isdigit() for c in stripped):
        return False
    words = stripped.split()
    if not 1 <= len(words) <= 6:
        return False
    letters = [c for c in stripped if c.isalpha()]
    if len(letters) < 4:
        return False
    upper = sum(1 for c in letters if c.isupper()) / float(len(letters))
    return upper > 0.6 or stripped.istitle()


def _find_name_above(lines: Sequence[Line], boundary: Boundary) -> Optional[str]:
    best: Optional[Tuple[float, str]] = None
    for line in lines:
        if line.page != boundary.page:
            continue
        distance = boundary.top - line.top
        if 0 <= distance <= NAME_LOOKBACK_POINTS and _looks_like_name(line.text):
            if best is None or distance < best[0]:
                best = (distance, line.text.strip(" .:|"))
    return best[1] if best else None


def find_boundaries(lines: Sequence[Line], rows: Sequence[dict],
                    config: dict) -> List[Boundary]:
    """Locate every point in the document where a new account starts."""
    found: List[Boundary] = []

    number_patterns = [re.compile(p, re.I) for p in config.get("account_number_patterns", [])]
    start_patterns = [re.compile(p, re.I) for p in config.get("account_start_patterns", [])]
    start_labels = config.get("account_start_labels", [])
    account_section_ids = set(config.get("account_section_ids", []))

    # 1. an explicit account number
    for line in lines:
        for rx in number_patterns:
            match = rx.search(line.text)
            if match:
                number = (match.group(1) if match.groups() else match.group(0)).strip()
                found.append(Boundary(line.page, line.top, "account number", number))
                break

    # 2. wording that introduces an account
    for line in lines:
        text = line.text.strip()
        for rx in start_patterns:
            if rx.search(text):
                found.append(Boundary(line.page, line.top, "account heading",
                                      heading=text))
                break

    # 3. Fallback only. When the document labels its accounts explicitly there is
    #    nothing to guess at, and guessing anyway splits a single account in two:
    #    each bank announces itself and *then* prints its opening value, and some
    #    print more than one ("Opening account value" and "Opening balances").
    if found:
        found.sort(key=lambda b: b.key)
        return _merge_and_name(found, lines)

    #    Otherwise: every account opens its value summary exactly once, so the
    #    second and later beginning-value rows must belong to further accounts.
    anchors: List[Line] = []
    for row in rows:
        if not row["amounts"]:
            continue
        for label in start_labels:
            if score_label(row["label"], label) >= 0.9:
                anchors.append(row["line"])
                break
    anchors.sort(key=lambda ln: (ln.page, ln.top))
    for line in anchors[1:]:
        found.append(Boundary(line.page, line.top, "second opening value"))

    found.sort(key=lambda b: b.key)
    return _merge_and_name(found, lines)


def _merge_and_name(found: List[Boundary], lines: Sequence[Line]) -> List[Boundary]:
    """Collapse boundaries describing one heading, then title each account."""
    merged: List[Boundary] = []
    for boundary in found:
        if (merged and merged[-1].page == boundary.page
                and boundary.top - merged[-1].top <= MERGE_WITHIN_POINTS):
            previous = merged[-1]
            previous.account_number = previous.account_number or boundary.account_number
            previous.top = min(previous.top, boundary.top)
            continue
        merged.append(boundary)

    for boundary in merged:
        # A short heading names the account better than anything above it can:
        # "BANK 3" is the caption that introduces this block, whereas the line
        # above it is the previous account's last row.
        if boundary.heading and len(boundary.heading.split()) <= 4:
            boundary.account_name = boundary.heading.strip()
        else:
            boundary.account_name = _find_name_above(lines, boundary)
    return merged


def segment(lines: Sequence[Line], rows: Sequence[dict], config: dict,
            split: str = "auto") -> List[AccountBlock]:
    """Divide the document's rows into one block per account.

    ``split`` is ``auto`` (split when boundaries are found), ``never`` (treat the
    file as a single account) or ``always`` (same as auto, but reports when it
    finds nothing to split on).
    """
    if split == "never":
        return [AccountBlock(index=0, boundary=None, rows=list(rows),
                             lines=list(lines))]

    boundaries = find_boundaries(lines, rows, config)
    starts = [b for b in boundaries]

    # When a boundary falls mid-page and there are already data rows on that
    # page before the boundary, snap it forward to the start of the next page.
    # This prevents a footnote or enrollment phrase that appears after the main
    # summary from stealing that page's data into the new account.
    if starts and rows:
        pages_with_rows: Dict[int, float] = {}  # page -> top of first row
        for row in rows:
            p = row["line"].page
            t = row["line"].top
            if p not in pages_with_rows or t < pages_with_rows[p]:
                pages_with_rows[p] = t

        all_pages = sorted({ln.page for ln in lines})
        snapped: List[Boundary] = []
        for boundary in starts:
            first_row_top = pages_with_rows.get(boundary.page)
            # Only snap prose-style headings (enrollment phrases, long captions)
            # that appear mid-page after existing data rows. Short account
            # captions like "BANK 3" legitimately start mid-page and must NOT
            # be snapped - doing so would merge two accounts on the same page.
            heading_words = len((boundary.heading or "").split())
            is_short_caption = heading_words <= 4
            if (first_row_top is not None
                    and first_row_top < boundary.top
                    and boundary.reason == "account heading"
                    and not is_short_caption):
                # There are data rows on this page before the boundary.
                # Snap to the start of the next page.
                next_pages = [p for p in all_pages if p > boundary.page]
                if next_pages:
                    next_page = next_pages[0]
                    # Find the top of the first line on the next page.
                    next_top = min(
                        (ln.top for ln in lines if ln.page == next_page),
                        default=0.0
                    )
                    snapped.append(Boundary(
                        page=next_page, top=next_top,
                        reason=boundary.reason,
                        account_number=boundary.account_number,
                        account_name=boundary.account_name,
                        heading=boundary.heading,
                    ))
                    continue
            snapped.append(boundary)
        starts = snapped

    blocks: List[AccountBlock] = [AccountBlock(index=0, boundary=None)]
    for boundary in starts:
        blocks.append(AccountBlock(index=len(blocks), boundary=boundary,
                                   account_number=boundary.account_number,
                                   account_name=boundary.account_name,
                                   reason=boundary.reason))

    def owner(page: int, top: float) -> AccountBlock:
        target = blocks[0]
        for block in blocks[1:]:
            if block.boundary is not None and (page, top) >= block.boundary.key:
                target = block
            else:
                break
        return target

    for row in rows:
        owner(row["line"].page, row["line"].top).rows.append(row)
    for line in lines:
        owner(line.page, line.top).lines.append(line)

    # An account continued on a later page reprints its number, which would
    # otherwise open a second block. Blocks naming the same account are one
    # account, however many times the statement announces it.
    by_identity: Dict[str, AccountBlock] = {}
    reunited: List[AccountBlock] = []
    for block in blocks:
        identity = block.account_number or block.account_name
        if identity and identity in by_identity:
            by_identity[identity].rows.extend(block.rows)
            by_identity[identity].lines.extend(block.lines)
            continue
        if identity:
            by_identity[identity] = block
        reunited.append(block)

    # Drop or fold back blocks too small to be an account in their own right -
    # but never one that named itself, since that is a real account whose rows
    # simply live elsewhere.
    kept: List[AccountBlock] = []
    carry_rows: List[dict] = []
    carry_lines: List[Line] = []
    for block in reunited:
        named = bool(block.account_number or block.account_name)
        if named or len(block.rows) >= MIN_ROWS_PER_ACCOUNT:
            if carry_rows or carry_lines:
                # Anything before the first account is that account's letterhead -
                # which is exactly where the custodian's name is printed - so it
                # is folded forwards rather than discarded.
                block.rows = carry_rows + block.rows
                block.lines = carry_lines + block.lines
                carry_rows, carry_lines = [], []
            kept.append(block)
        elif kept:
            kept[-1].rows.extend(block.rows)
            kept[-1].lines.extend(block.lines)
        else:
            carry_rows.extend(block.rows)
            carry_lines.extend(block.lines)
    if (carry_rows or carry_lines) and not kept:
        kept.append(AccountBlock(index=0, boundary=None, rows=carry_rows,
                                 lines=carry_lines))

    # A block holding no figures at all is a caption or a letterhead announcing
    # the account below it - and the letterhead is where the custodian's name is
    # printed - so its lines and any identity it carries move forwards.
    final: List[AccountBlock] = []
    pending: List[AccountBlock] = []
    for block in kept:
        if not block.rows:
            pending.append(block)
            continue
        for stub in pending:
            block.lines = stub.lines + block.lines
            block.account_number = block.account_number or stub.account_number
            block.account_name = block.account_name or stub.account_name
        pending = []
        final.append(block)
    if pending and final:
        for stub in pending:
            final[-1].lines.extend(stub.lines)
    kept = final or kept

    if not kept:
        kept = [AccountBlock(index=0, boundary=None, rows=list(rows),
                             lines=list(lines))]

    for index, block in enumerate(kept):
        block.index = index
    return kept


def assign_account_numbers(blocks: Sequence[AccountBlock], config: dict) -> None:
    """Fill in any account number printed inside a block but not at its heading."""
    patterns = [re.compile(p, re.I) for p in config.get("account_number_patterns", [])]
    for block in blocks:
        if block.account_number:
            continue
        for row in block.rows:
            for rx in patterns:
                match = rx.search(row["line"].text)
                if match:
                    block.account_number = (match.group(1) if match.groups()
                                            else match.group(0)).strip()
                    break
            if block.account_number:
                break


def describe(blocks: Sequence[AccountBlock]) -> str:
    parts = []
    for block in blocks:
        pages = ", ".join(f"p{p}" for p in block.pages)
        parts.append(f"[{block.index + 1}] {block.label} ({pages}; {block.reason}, "
                     f"{len(block.rows)} rows)")
    return "; ".join(parts)
