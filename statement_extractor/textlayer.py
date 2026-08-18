"""Turn a PDF page into positioned text lines, whatever the PDF is made of.

Two sources are supported and produce the same structure:

* a native text layer, read with pdfplumber (exact, fast);
* OCR of a rendered page image, for scanned/printed-to-image statements.

The page is then split into column bands so that a two-column statement does not
glue an unrelated right-hand table onto every left-hand row.
"""

from __future__ import annotations

import csv
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from typing import List, Optional, Sequence

PT_PER_INCH = 72.0


@dataclass
class Token:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float

    @property
    def xc(self) -> float:
        return (self.x0 + self.x1) / 2.0


@dataclass
class Line:
    page: int
    band: int
    top: float
    tokens: List[Token] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(t.text for t in self.tokens)

    @property
    def x0(self) -> float:
        return min(t.x0 for t in self.tokens) if self.tokens else 0.0


@dataclass
class Page:
    number: int
    width: float
    height: float
    lines: List[Line]
    source: str          # "text" or "ocr"
    bands: List[tuple]   # (x_start, x_end) of each column band


@dataclass
class Document:
    path: str
    pages: List[Page]

    @property
    def lines(self) -> List[Line]:
        return [ln for p in self.pages for ln in p.lines]

    @property
    def text(self) -> str:
        return "\n".join(ln.text for ln in self.lines)

    @property
    def sources(self) -> List[str]:
        return [p.source for p in self.pages]


class ExtractionError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# line assembly
# --------------------------------------------------------------------------- #

def _merge_split_numbers(tokens: List[Token], median_height: float) -> List[Token]:
    """Re-join a number that OCR broke into pieces.

    Tesseract quite often reports "$2,457,602.71" as "$2,457," + "602.71". Left
    alone, the first fragment parses as the plausible-looking but badly wrong
    value 2457, so fragments that touch each other are glued back together.
    """
    if not tokens:
        return tokens
    max_gap = max(2.0, median_height * 0.35)

    merged = [tokens[0]]
    for tok in tokens[1:]:
        prev = merged[-1]
        gap = tok.x0 - prev.x1
        # Only join across a thousands separator - the break can fall on either
        # side of it ("$2,457," + "602.71" or "$2,457" + ",602.71"). Requiring the
        # separator keeps two genuinely separate figures, such as a value and its
        # percentage, from being glued into one nonsense number.
        # A thousands group is always exactly three digits, which distinguishes
        # a broken number from a date such as "01," + "2026".
        if prev.text[-1:] in (",", ".", "'"):
            tail = tok.text
        elif tok.text[:1] in (",", ".", "'"):
            tail = tok.text[1:]
        else:
            tail = None

        joins = (gap <= max_gap and tail is not None
                 and any(c.isdigit() for c in prev.text)
                 and len(tail) >= 3 and tail[:3].isdigit()
                 and not tail[3:4].isdigit())
        if joins:
            merged[-1] = Token(text=prev.text + tok.text, x0=prev.x0, x1=tok.x1,
                               top=min(prev.top, tok.top),
                               bottom=max(prev.bottom, tok.bottom))
        else:
            merged.append(tok)
    return merged


def _recover_dashes(tokens: List[Token], median_height: float) -> List[Token]:
    """Restore dashes that OCR read as a colon.

    The thin rule a statement prints for "no activity" is frequently returned as
    ':' or ';'. Real punctuation hugs the word it follows, so only a lone mark
    standing well clear of the previous token - out in an amount column - is
    reinterpreted.
    """
    min_gap = max(4.0, median_height * 0.8)
    out: List[Token] = []
    for index, tok in enumerate(tokens):
        if index > 0 and tok.text in {":", ";"} and tok.x0 - tokens[index - 1].x1 > min_gap:
            tok = Token(text="-", x0=tok.x0, x1=tok.x1, top=tok.top, bottom=tok.bottom)
        out.append(tok)
    return out


def _group_tokens_into_lines(tokens: Sequence[Token], page_no: int, band: int,
                             tolerance: float = 3.0) -> List[Line]:
    """Cluster tokens that share a baseline into lines, left to right.

    Rows are grouped by how much the tokens overlap vertically rather than by a
    fixed distance between their tops: a statement routinely sets a row's amount
    in a different size from its label, which moves the top of the box while the
    two are plainly on the same line.
    """
    if not tokens:
        return []
    heights = sorted(t.bottom - t.top for t in tokens)
    median_h = heights[len(heights) // 2] or 10.0
    tol = max(tolerance, median_h * 0.6)

    lines: List[Line] = []
    spans: List[List[float]] = []          # [top, bottom] of each line so far
    for tok in sorted(tokens, key=lambda t: (t.top, t.x0)):
        placed = False
        for index in range(len(lines) - 1, -1, -1):
            top, bottom = spans[index]
            overlap = min(bottom, tok.bottom) - max(top, tok.top)
            smaller = min(bottom - top, tok.bottom - tok.top) or 1.0
            if overlap / smaller >= 0.45 or abs(top - tok.top) <= tol:
                lines[index].tokens.append(tok)
                lines[index].top = min(top, tok.top)
                spans[index] = [min(top, tok.top), max(bottom, tok.bottom)]
                placed = True
                break
        if not placed:
            lines.append(Line(page=page_no, band=band, top=tok.top, tokens=[tok]))
            spans.append([tok.top, tok.bottom])

    for ln in lines:
        ln.tokens.sort(key=lambda t: t.x0)
        ln.tokens = _recover_dashes(_merge_split_numbers(ln.tokens, median_h), median_h)
    lines.sort(key=lambda l: l.top)
    return lines


def _looks_numeric(text: str) -> bool:
    return any(c.isdigit() for c in text)


def _zero_runs(occupied: Sequence[int], lo: int, hi: int, min_len: int) -> List[tuple]:
    """Ranges inside [lo, hi] where nothing is printed, at least *min_len* long."""
    runs = []
    start = None
    for pos in range(lo, hi + 1):
        if pos < len(occupied) and occupied[pos] == 0:
            if start is None:
                start = pos
        else:
            if start is not None and pos - start >= min_len:
                runs.append((start, pos))
            start = None
    if start is not None and hi - start >= min_len:
        runs.append((start, hi))
    return runs


def _is_self_contained(tokens: Sequence[Token]) -> bool:
    """True when a token group holds enough labels and numbers to be its own table.

    This is the guard that stops an ordinary "label .......... amount" table from
    being torn in half at the whitespace between its two columns: the left half
    of such a table has no numbers of its own, so the cut is rejected.
    """
    words = sum(1 for t in tokens if t.text.isalpha() and len(t.text) > 2)
    nums = sum(1 for t in tokens if _looks_numeric(t.text))
    rows = len({round(t.top / 4.0) for t in tokens})
    return words >= 3 and nums >= 2 and rows >= 2


def _rows(tokens: Sequence[Token], tol: float = 3.5) -> List[List[Token]]:
    """Cluster tokens into rows by vertical position, each row sorted left to right."""
    grouped: List[tuple] = []
    for tok in sorted(tokens, key=lambda t: (t.top, t.x0)):
        if grouped and tok.top - grouped[-1][0] <= tol:
            grouped[-1][1].append(tok)
        else:
            grouped.append((tok.top, [tok]))
    return [sorted(row, key=lambda t: t.x0) for _, row in grouped]


def _label_row_fraction(tokens: Sequence[Token]) -> float:
    """Share of rows that *start* with a word rather than a number."""
    rows = _rows(tokens)
    if not rows:
        return 0.0
    labelled = sum(1 for row in rows
                   if any(c.isalpha() for c in row[0].text)
                   and not any(c.isdigit() for c in row[0].text))
    return labelled / float(len(rows))


def _columns_are_independent(lo: Sequence[Token], hi: Sequence[Token],
                             min_label_rows: float = 0.45) -> bool:
    """Decide whether a vertical gap separates two tables or one table's columns.

    The gap between a table's labels and its amounts looks exactly like a column
    gutter, and cutting there would divorce every figure from its label. The
    difference is what sits to the right of the gap: an amount column is nearly
    all numbers, while a genuine second column carries its own row labels.
    """
    return (_label_row_fraction(lo) >= min_label_rows
            and _label_row_fraction(hi) >= min_label_rows)


def _horizontal_blocks(tokens: Sequence[Token], min_gap: float = 11.0) -> List[List[Token]]:
    """Split a region at horizontal whitespace bands (an XY-cut on the y axis)."""
    if len(tokens) < 8:
        return [list(tokens)]
    top = int(min(t.top for t in tokens))
    bottom = int(max(t.bottom for t in tokens)) + 1
    occupied = [0] * (bottom + 2)
    for t in tokens:
        for y in range(max(0, int(t.top)), min(len(occupied) - 1, int(t.bottom) + 1)):
            occupied[y] += 1

    cuts = [(a + b) / 2.0 for a, b in _zero_runs(occupied, top, bottom, int(min_gap))]
    if not cuts:
        return [list(tokens)]

    bounds = [float(top)] + cuts + [float(bottom) + 1]
    blocks = []
    for i in range(len(bounds) - 1):
        group = [t for t in tokens if bounds[i] <= t.top < bounds[i + 1]]
        if group:
            blocks.append(group)
    return blocks


def _collect_vertical_cuts(tokens: Sequence[Token], cuts: List[float],
                           depth: int = 0, min_gutter: float = 14.0) -> None:
    """Recursively look for column gutters, descending through row blocks.

    A page often holds several stacked two-column regions whose gutters do not
    line up with any single full-height band of whitespace, so a whole-page scan
    finds nothing. Cutting the page into row blocks first exposes them.
    """
    if depth > 4 or len(tokens) < 10:
        return

    left = int(min(t.x0 for t in tokens))
    right = int(max(t.x1 for t in tokens)) + 1
    occupied = [0] * (right + 2)
    for t in tokens:
        for x in range(max(0, int(t.x0)), min(len(occupied) - 1, int(t.x1) + 1)):
            occupied[x] += 1

    found = False
    for start, end in _zero_runs(occupied, left, right, int(min_gutter)):
        cut = (start + end) / 2.0
        lo = [t for t in tokens if t.xc < cut]
        hi = [t for t in tokens if t.xc >= cut]
        if (_is_self_contained(lo) and _is_self_contained(hi)
                and _columns_are_independent(lo, hi)):
            cuts.append(cut)
            found = True
            _collect_vertical_cuts(lo, cuts, depth + 1, min_gutter)
            _collect_vertical_cuts(hi, cuts, depth + 1, min_gutter)

    if not found:
        blocks = _horizontal_blocks(tokens)
        if len(blocks) > 1:
            for block in blocks:
                _collect_vertical_cuts(block, cuts, depth + 1, min_gutter)


def _find_column_bands(tokens: Sequence[Token], page_width: float) -> List[tuple]:
    """Return the page's column bands as (x_start, x_end) intervals.

    Cuts discovered anywhere on the page are applied page-wide, so a heading in
    the left column keeps governing the rows below it even when an intervening
    row block was analysed separately.
    """
    if not tokens:
        return [(0.0, page_width)]

    raw: List[float] = []
    _collect_vertical_cuts(tokens, raw)

    merged: List[float] = []
    for cut in sorted(raw):
        if not merged or cut - merged[-1] > 25.0:
            merged.append(cut)

    left = float(min(t.x0 for t in tokens))
    right = float(max(t.x1 for t in tokens)) + 1.0
    bounds = [left] + [c for c in merged if left < c < right] + [right]
    return [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)]


# --------------------------------------------------------------------------- #
# native text layer
# --------------------------------------------------------------------------- #

def _tokens_from_pdfplumber(page) -> List[Token]:
    words = page.extract_words(use_text_flow=False, keep_blank_chars=False,
                               extra_attrs=[])
    return [Token(text=w["text"], x0=float(w["x0"]), x1=float(w["x1"]),
                  top=float(w["top"]), bottom=float(w["bottom"])) for w in words]


# --------------------------------------------------------------------------- #
# OCR path
# --------------------------------------------------------------------------- #

def _require(binary: str, hint: str) -> str:
    path = shutil.which(binary)
    if not path:
        raise ExtractionError(
            f"'{binary}' is required for OCR of scanned PDFs but was not found.\n{hint}")
    return path


def _render_page(pdf_path: str, page_no: int, dpi: int, outdir: str) -> str:
    _require("pdftoppm", "Install poppler:  brew install poppler   (or: apt install poppler-utils)")
    prefix = os.path.join(outdir, f"page{page_no}")
    subprocess.run(
        ["pdftoppm", "-r", str(dpi), "-f", str(page_no), "-l", str(page_no),
         "-png", pdf_path, prefix],
        check=True, capture_output=True,
    )
    for name in sorted(os.listdir(outdir)):
        if name.startswith(f"page{page_no}") and name.endswith(".png"):
            return os.path.join(outdir, name)
    raise ExtractionError(f"pdftoppm produced no image for page {page_no}")


def _preprocess(image_path: str, target_height: int = 3300) -> str:
    """Upscale and clean the render so Tesseract sees crisp glyphs.

    Statements printed to image are often 120-220 ppi; OCR accuracy on small
    financial digits improves sharply after upscaling and contrast stretching.
    """
    try:
        from PIL import Image, ImageOps, ImageFilter
    except ImportError:
        return image_path

    img = Image.open(image_path).convert("L")
    if img.height < target_height:
        scale = min(3.0, target_height / float(img.height))
        img = img.resize((int(img.width * scale), int(img.height * scale)),
                         Image.LANCZOS)
    img = ImageOps.autocontrast(img, cutoff=1)
    img = img.filter(ImageFilter.SHARPEN)
    out = image_path.replace(".png", "_prep.png")
    img.save(out)
    return out


def _tokens_from_tesseract(image_path: str, dpi: int, page_height_pt: float,
                           image_height_px: int, psm: int = 6,
                           min_conf: float = 35.0) -> List[Token]:
    _require("tesseract", "Install Tesseract:  brew install tesseract   (or: apt install tesseract-ocr)")
    with tempfile.TemporaryDirectory() as td:
        base = os.path.join(td, "out")
        subprocess.run(
            ["tesseract", image_path, base, "--psm", str(psm), "--oem", "1",
             "-c", "preserve_interword_spaces=1", "tsv"],
            check=True, capture_output=True,
        )
        with open(base + ".tsv", newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh, delimiter="\t", quoting=csv.QUOTE_NONE))

    # Map image pixels back onto PDF points so both paths share one coordinate space.
    scale = page_height_pt / float(image_height_px) if image_height_px else PT_PER_INCH / dpi

    tokens: List[Token] = []
    for row in rows:
        text = (row.get("text") or "").strip()
        if not text:
            continue
        try:
            conf = float(row.get("conf", -1))
        except ValueError:
            conf = -1.0
        # A dash is the statement's way of saying "no activity in this column".
        # It is one or two pixels tall, so OCR always reports it with low
        # confidence - dropping it would silently shift a value into the wrong
        # reporting-period column.
        is_dash_glyph = text in {"-", "~", "_", "—", "–", "="}
        if conf < min_conf and not _looks_numeric(text) and not is_dash_glyph:
            continue
        if is_dash_glyph:
            text = "-"
        left, top = float(row["left"]), float(row["top"])
        width, height = float(row["width"]), float(row["height"])
        tokens.append(Token(text=text, x0=left * scale, x1=(left + width) * scale,
                            top=top * scale, bottom=(top + height) * scale))
    return tokens


def _ocr_page(pdf_path: str, page_no: int, page_width: float, page_height: float,
              dpi: int) -> List[Token]:
    with tempfile.TemporaryDirectory() as td:
        raw = _render_page(pdf_path, page_no, dpi, td)
        prepped = _preprocess(raw)
        try:
            from PIL import Image
            with Image.open(prepped) as image:
                height_px = image.height
        except ImportError:
            height_px = int(page_height * dpi / PT_PER_INCH)
        return _tokens_from_tesseract(prepped, dpi, page_height, height_px)


# --------------------------------------------------------------------------- #
# public entry point
# --------------------------------------------------------------------------- #

def load_document(pdf_path: str, ocr: str = "auto", dpi: int = 600,
                  min_text_tokens: int = 25, verbose: bool = False) -> Document:
    """Read *pdf_path* into positioned lines.

    ``ocr`` is one of ``auto`` (text layer first, OCR when a page has none),
    ``force`` (always OCR) or ``never``.
    """
    try:
        import pdfplumber
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise ExtractionError(
            "pdfplumber is required.  pip install -r requirements.txt") from exc

    pages: List[Page] = []
    with pdfplumber.open(pdf_path) as pdf:
        for index, ppage in enumerate(pdf.pages, start=1):
            width, height = float(ppage.width), float(ppage.height)
            tokens: List[Token] = []
            source = "text"

            if ocr != "force":
                tokens = _tokens_from_pdfplumber(ppage)

            if ocr == "force" or (ocr == "auto" and len(tokens) < min_text_tokens):
                if ocr == "never":
                    pass
                else:
                    if verbose:
                        why = "forced" if ocr == "force" else f"only {len(tokens)} text tokens"
                        print(f"  page {index}: OCR ({why}) at {dpi} dpi", file=sys.stderr)
                    tokens = _ocr_page(pdf_path, index, width, height, dpi)
                    source = "ocr"

            bands = _find_column_bands(tokens, width)
            lines: List[Line] = []
            for band_index, (start, end) in enumerate(bands):
                in_band = [t for t in tokens if start <= t.xc < end]
                lines.extend(_group_tokens_into_lines(in_band, index, band_index))

            pages.append(Page(number=index, width=width, height=height,
                              lines=lines, source=source, bands=bands))

    if not any(p.lines for p in pages):
        raise ExtractionError(
            f"No text could be extracted from {pdf_path}. "
            "If it is a scan, check that tesseract and poppler are installed.")
    return Document(path=pdf_path, pages=pages)
