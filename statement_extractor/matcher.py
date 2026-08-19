"""Label matching and column resolution.

The extractor never relies on where a value sits on the page - it finds the
*label* and then reads the numbers to its right. This is what makes the same
code work across custodians whose statements differ in layout and colour.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Dict, List, Optional, Sequence

# Words that change the meaning of an otherwise identical label. "Interest" and
# "Total Interest" are different rows, so a mismatch on one of these disqualifies
# the match rather than merely lowering its score.
QUALIFIERS = {"total", "subtotal", "net", "gross", "estimated", "less", "plus",
              "beginning", "ending", "opening", "closing", "exempt", "taxable",
              "short", "long", "unrealized", "realized", "realised", "accrued"}

# Expanded on whole words only. As substring replacements these would corrupt
# ordinary text ("dividends" -> "dividendidends").
_ABBREV = {
    "yr": "year",
    "ytd": "year to date",
    "int": "interest",
    "div": "dividend",
    "divs": "dividend",
    "acct": "account",
    "amt": "amount",
    "mkt": "market",
    "bal": "balance",
}

_PUNCT_RE = re.compile(r"[^a-z0-9 ]+")
_WS_RE = re.compile(r"\s+")


def normalize(text: str) -> str:
    """Lower-case, de-punctuate and singularise a label for comparison."""
    s = (text or "").lower().strip()
    s = s.replace("&", " and ")
    s = s.replace(".", "")      # u.s. -> us, so it stays one token
    # Strip OCR pipe characters that appear mid-label (e.g. "Ch ange in| in Investment")
    s = s.replace("|", " ")
    s = _PUNCT_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()

    words: List[str] = []
    for raw in s.split():
        for w in _ABBREV.get(raw, raw).split():
            if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
                w = w[:-1]      # dividends -> dividend, fees -> fee
            if words and words[-1] == w:
                continue        # OCR stutter: "Value Value" -> "Value"
            words.append(w)
    return " ".join(words)


def _qualifier_set(tokens: Sequence[str]) -> frozenset:
    return frozenset(t for t in tokens if t in QUALIFIERS)


def score_label(line_label: str, candidate: str) -> float:
    """Similarity in [0, 1] between a label seen on the page and a config label."""
    a, b = normalize(line_label), normalize(candidate)
    if not a or not b:
        return 0.0

    ta, tb = a.split(), b.split()
    if _qualifier_set(ta) != _qualifier_set(tb):
        return 0.0                                   # "Interest" != "Total Interest"

    if a == b:
        return 1.0

    sa, sb = set(ta), set(tb)
    if sb and sb <= sa and len(ta) - len(tb) <= 4:
        # The config label is contained in the printed one. It must still account
        # for most of what is printed: "Income and distributions" contains the
        # word "Distributions", but it is income, not a withdrawal.
        words = [w for w in ta if w.isalpha()] or ta
        if len(tb) / float(len(words)) >= 0.6:
            return 0.95
    if (sa and sa <= sb and len(tb) - len(ta) <= 1 and len(ta) >= 2
            and ta[-1] == tb[-1]):
        # The printed label may be an abbreviation of the config label, but a
        # single bare word ("Total") is far too generic to accept this way, and
        # the head noun must survive: "Credit Balance" is not a shortening of
        # "Credit Balance Interest" - it is a different figure entirely.
        return 0.92

    ratio = SequenceMatcher(None, a, b).ratio()
    # OCR frequently breaks a word in two ("Ch ange in Investment Value"), which
    # wrecks token-level comparison but leaves the letter sequence intact.
    despaced = SequenceMatcher(None, a.replace(" ", ""), b.replace(" ", "")).ratio()
    overlap = len(sa & sb) / float(max(len(sa), len(sb)))
    score = max(ratio, despaced, (ratio + overlap) / 2.0)

    # Two labels that begin with different words are different rows, however
    # similar the rest reads: "Change in" is not "Exchange In". A truncated OCR
    # first word ("Ch" for "Change") is still allowed through as a prefix.
    if len(ta) > 1 and len(tb) > 1 and ta[0] != tb[0]:
        if not (ta[0].startswith(tb[0]) or tb[0].startswith(ta[0])):
            score = min(score, 0.85)
    return score


@dataclass
class SectionSpec:
    id: str
    patterns: List[str]
    columns: str = "period"

    def matches(self, label: str) -> bool:
        norm = normalize(label)
        if not norm:
            return False
        for pat in self.patterns:
            p = normalize(pat)
            if norm == p or (norm.startswith(p) and len(norm) - len(p) <= 12):
                return True
        return False


class SectionTracker:
    """Assigns a section id to each line, per page and per column band.

    Sections flow down a column; a heading in the left column must not relabel
    the rows in the right column.
    """

    # A section stops applying once the statement leaves that many points of
    # blank space below the last row - by then a new block has started.
    GAP_RESETS_SECTION = 26.0

    def __init__(self, specs: Sequence[SectionSpec]):
        self.specs = list(specs)
        self._current: Dict[tuple, str] = {}
        self._last_top: Dict[tuple, float] = {}

    def section_for(self, line, label: str, has_numbers: bool) -> str:
        key = (line.page, line.band)
        previous = self._last_top.get(key)
        if previous is not None and line.top - previous > self.GAP_RESETS_SECTION:
            self._current.pop(key, None)
        self._last_top[key] = line.top

        # Only a line carrying no figures can be a heading: "Debit Balance -"
        # is a data row that would otherwise look like a "Debits" heading.
        if not has_numbers:
            for spec in self.specs:
                if spec.matches(label):
                    self._current[key] = spec.id
                    return spec.id
        return self._current.get(key, "")

    def spec(self, section_id: str) -> Optional[SectionSpec]:
        for spec in self.specs:
            if spec.id == section_id:
                return spec
        return None


class ColumnModel:
    """Maps an amount's x position onto a reporting-period column.

    Built from the column headers printed on the page ("This Period",
    "Year-to-Date", ...). When a statement prints no usable header the model
    stays empty and the extractor falls back to left-to-right order, which is
    the same convention every statement in this family uses.
    """

    def __init__(self):
        self.columns: List[tuple] = []      # (period_name, x_center, page, band, top)

    def add(self, period: str, xc: float, page: int, band: int, top: float) -> None:
        self.columns.append((period, xc, page, band, top))

    def periods_for(self, page: int, band: int, top: float) -> List[tuple]:
        """Header columns that govern a given line: same band, printed above it."""
        above = [c for c in self.columns if c[2] == page and c[3] == band and c[4] <= top + 2]
        if not above:
            above = [c for c in self.columns if c[2] == page and c[3] == band]
        if not above:
            return []
        newest = max(c[4] for c in above)
        return [(c[0], c[1]) for c in above if c[4] >= newest - 4]

    def assign(self, page: int, band: int, top: float, amounts: List) -> Dict[str, object]:
        """Return {period_name: Amount} for the amounts on one line."""
        headers = self.periods_for(page, band, top)
        result: Dict[str, object] = {}

        if headers and len(headers) >= 2:
            for amt in amounts:
                period, _ = min(headers, key=lambda h: abs(h[1] - amt.xc))
                result.setdefault(period, amt)
            if len(result) >= 2 or len(amounts) == 1:
                return result
            result = {}

        # Positional fallback: first column is the current period, second is YTD.
        order = ["This Period", "Year to Date"]
        for i, amt in enumerate(amounts[:2]):
            result[order[i]] = amt
        return result


def detect_period_headers(lines, period_synonyms: Dict[str, List[str]]) -> ColumnModel:
    model = ColumnModel()
    lookup = []
    for canonical, variants in period_synonyms.items():
        for v in variants:
            lookup.append((normalize(v), canonical))
    lookup.sort(key=lambda kv: -len(kv[0]))

    for line in lines:
        tokens = line.tokens
        n = len(tokens)
        for start in range(n):
            for size in (4, 3, 2, 1):
                if start + size > n:
                    continue
                chunk = tokens[start:start + size]
                phrase = normalize(" ".join(t.text for t in chunk))
                if not phrase:
                    continue
                for norm_variant, canonical in lookup:
                    if phrase == norm_variant:
                        xc = (chunk[0].x0 + chunk[-1].x1) / 2.0
                        model.add(canonical, xc, line.page, line.band, line.top)
                        break
                else:
                    continue
                break
    return model
