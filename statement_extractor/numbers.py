"""Parsing of the money amounts and dates printed on custodial statements.

Everything here is defensive: the text may come from a clean PDF text layer or
from OCR of a low-resolution scan, so the same value can arrive as
``$2,620,881.31``, ``(79,798.85)``, ``-1,521,392.68`` or ``2.620.881,31``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import List, Optional

# A dash in the amount column means "nothing happened this period". The template
# keeps it as a literal '-', so it is preserved rather than turned into 0.
DASH_CHARS = {"-", "‐", "‑", "‒", "–", "—", "―", "--", "−"}

# Digits that OCR habitually confuses with letters, applied only to tokens that
# already look numeric.
OCR_DIGIT_FIXES = str.maketrans({"O": "0", "o": "0", "D": "0", "Q": "0",
                                 "l": "1", "I": "1", "|": "1", "!": "1",
                                 "S": "5", "s": "5", "B": "8", "Z": "2",
                                 "§": "5"})

CURRENCY_CHARS = "$€£¥₹"

# One numeric token, optionally parenthesised (negative), signed, with a currency
# symbol and thousands separators. Trailing % is captured so percentages can be
# told apart from money.
NUMBER_RE = re.compile(
    r"""
    (?P<open>\()?                      # opening paren -> negative
    \s*
    (?P<sign>[-+−~])?             # explicit sign (~ is OCR for -)
    \s*
    [%s]?\s*                           # currency symbol
    (?P<body>\d[\d,. ' ]*\d|\d)   # the digits themselves
    \s*
    (?P<close>\))?                     # closing paren
    (?P<pct>\s*%%)?                    # trailing percent
    """ % CURRENCY_CHARS,
    re.VERBOSE,
)

MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

_MONTH_ALT = "|".join(sorted(MONTHS, key=len, reverse=True))

# "July 31, 2026" / "31 July 2026" / "07/31/2026" / "2026-07-31"
DATE_RES = [
    re.compile(r"\b(?P<mon>%s)\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s*(?P<year>\d{4})\b" % _MONTH_ALT, re.I),
    re.compile(r"\b(?P<day>\d{1,2})(?:st|nd|rd|th)?\s+(?P<mon>%s)\.?,?\s*(?P<year>\d{4})\b" % _MONTH_ALT, re.I),
    re.compile(r"\b(?P<m>\d{1,2})[/-](?P<day>\d{1,2})[/-](?P<year>\d{4})\b"),
    re.compile(r"\b(?P<year>\d{4})-(?P<m>\d{1,2})-(?P<day>\d{1,2})\b"),
    # Two-digit years, as in a column caption like "(7/1/26-7/31/26)".
    re.compile(r"(?<![\d/])(?P<m>\d{1,2})/(?P<day>\d{1,2})/(?P<yy>\d{2})(?![\d/])"),
]


@dataclass
class Amount:
    """A single money value lifted off a statement line."""

    raw: str
    value: Optional[Decimal] = None   # None when the cell was a dash
    is_dash: bool = False
    is_percent: bool = False
    x0: float = 0.0
    x1: float = 0.0

    @property
    def xc(self) -> float:
        return (self.x0 + self.x1) / 2.0

    def excel_text(self, decimals: int = 2) -> str:
        """Render the way the Excel template stores amounts: plain text, 2dp."""
        if self.is_dash or self.value is None:
            return "-"
        return f"{self.value:.{decimals}f}"


def is_dash(text: str) -> bool:
    return text.strip() in DASH_CHARS


def _repair_separators(body: str) -> Optional[str]:
    """Normalise thousands/decimal separators into a plain Python number string.

    Handles US (1,234.56), European (1.234,56) and OCR damage where the decimal
    point was read as a comma (163,278,60).
    """
    body = body.replace(" ", "").replace("'", "").replace(" ", "")
    if not body:
        return None

    has_dot, has_comma = "." in body, "," in body
    if has_dot and has_comma:
        # Whichever separator comes last is the decimal one.
        if body.rfind(",") > body.rfind("."):
            candidate = body.replace(".", "").replace(",", ".")
        else:
            candidate = body.replace(",", "")
        if re.fullmatch(r"\d+(\.\d+)?", candidate):
            body = candidate
        else:
            # Primary interpretation failed (e.g. OCR read a thousands comma as
            # a dot: "1.849,599.47" → primary removes commas → "1.849599.47"
            # which has two dots and is invalid). Fall back: treat all dots
            # except the last as thousands separators, then apply the comma rule.
            last_dot = body.rfind(".")
            # Remove all dots that are NOT the last dot (they are thousands seps)
            cleaned = body[:last_dot].replace(".", "") + body[last_dot:]
            # Now cleaned has at most one dot; remove any remaining commas
            alt = cleaned.replace(",", "")
            if re.fullmatch(r"\d+(\.\d+)?", alt):
                body = alt
            else:
                return None
    elif has_comma:
        parts = body.split(",")
        tail = parts[-1]
        # A single trailing group of exactly 2 digits is a decimal, not thousands:
        # "163,278,60" -> 163278.60, but "1,323,279" stays an integer.
        if len(parts) > 1 and len(tail) == 2 and all(len(p) <= 3 for p in parts[1:]):
            body = "".join(parts[:-1]) + "." + tail
        else:
            body = body.replace(",", "")
    elif has_dot:
        parts = body.split(".")
        if len(parts) > 2:
            # Either European thousands (1.234.567) or a US number whose comma
            # OCR read as a dot ("$4,733.11" -> "4.733.11"). Money carries two
            # decimal places, so a final group of exactly 2 digits is the
            # fractional part - joining it would multiply the value by 100.
            if len(parts[-1]) == 2:
                body = "".join(parts[:-1]) + "." + parts[-1]
            else:
                body = "".join(parts)
        elif len(parts) == 2 and len(parts[1]) == 3 and len(parts[0]) <= 3:
            # Ambiguous 1.234 - treat as thousands only when there is no cents-like tail.
            body = "".join(parts)

    if not re.fullmatch(r"\d+(\.\d+)?", body):
        return None
    return body


def parse_amount(text: str, x0: float = 0.0, x1: float = 0.0) -> Optional[Amount]:
    """Parse a single token into an :class:`Amount`, or return None."""
    text = (text or "").strip()
    if not text:
        return None
    if is_dash(text):
        return Amount(raw=text, is_dash=True, x0=x0, x1=x1)

    candidate = text
    if re.search(r"\d", candidate) and re.search(r"[OoIlSsBZDQ|!]", candidate):
        candidate = candidate.translate(OCR_DIGIT_FIXES)

    # OCR frequently reads '$' as '%' inside parenthesised amounts like
    # '(%4.733.11)' -> '($4.733.11)'. Strip the leading '%' when it appears
    # immediately after an opening parenthesis and is followed by a digit.
    candidate = re.sub(r"(?<=\()%(?=\d)", "$", candidate)

    m = NUMBER_RE.fullmatch(candidate.strip())
    if not m:
        return None

    body = _repair_separators(m.group("body"))
    if body is None:
        return None
    try:
        value = Decimal(body)
    except InvalidOperation:
        return None

    negative = (bool(m.group("open") or m.group("close"))
                or m.group("sign") in {"-", "−", "~"})
    if negative:
        value = -value
    return Amount(raw=text, value=value, is_percent=bool(m.group("pct")), x0=x0, x1=x1)


def parse_dates(text: str) -> List[tuple]:
    """Return every (year, month, day) found in *text*, left to right."""
    found = []
    for rx in DATE_RES:
        for m in rx.finditer(text):
            gd = m.groupdict()
            month = MONTHS[gd["mon"].lower()] if gd.get("mon") else int(gd["m"])
            try:
                if gd.get("year"):
                    year = int(gd["year"])
                else:
                    short = int(gd["yy"])
                    year = 2000 + short if short <= 79 else 1900 + short
                found.append((m.start(), year, month, int(gd["day"])))
            except (TypeError, ValueError):
                continue
    found.sort()
    return [(y, mo, d) for _, y, mo, d in found]


def to_yyyymmdd(ymd: tuple) -> int:
    year, month, day = ymd
    return year * 10000 + month * 100 + day
