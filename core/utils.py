"""Small shared helpers: Indian-rupee formatting, EMI maths, tolerant date/amount parsing."""
from __future__ import annotations

import re
from datetime import date, datetime
from difflib import SequenceMatcher


def inr(x, decimals: int = 0, symbol: str = "₹") -> str:
    """Format with Indian digit grouping: 1234567 -> ₹12,34,567."""
    if x is None:
        return "—"
    neg = x < 0
    x = abs(float(x))
    s = f"{x:.{decimals}f}"
    whole, _, frac = s.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    out = f"{symbol}{whole}" + (f".{frac}" if decimals else "")
    return f"-{out}" if neg else out


def emi(principal: float, annual_rate_pct: float, months: int) -> float:
    """Standard reducing-balance EMI."""
    if months <= 0 or principal <= 0:
        return 0.0
    r = annual_rate_pct / 1200.0
    if r == 0:
        return principal / months
    f = (1 + r) ** months
    return principal * r * f / (f - 1)


def principal_for_emi(emi_amount: float, annual_rate_pct: float, months: int) -> float:
    """Largest principal whose EMI does not exceed emi_amount."""
    if emi_amount <= 0 or months <= 0:
        return 0.0
    r = annual_rate_pct / 1200.0
    if r == 0:
        return emi_amount * months
    return emi_amount * (1 - (1 + r) ** -months) / r


_DATE_FORMATS = [
    "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%m-%y", "%d/%m/%y", "%d.%m.%y",
    "%Y-%m-%d", "%d-%b-%Y", "%d %b %Y", "%d-%b-%y", "%d %b %y", "%d %B %Y",
    "%d-%B-%Y", "%d/%b/%Y", "%d %b, %Y",
]


def parse_date(s) -> date | None:
    if s is None:
        return None
    if isinstance(s, datetime):
        return s.date()
    if isinstance(s, date):
        return s
    s = str(s).strip().replace("Sept", "Sep")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_amount(s) -> float | None:
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    t = re.sub(r"(?i)(rs\.?|inr|₹|cr|dr)", "", str(s))
    t = t.replace(",", "").replace(" ", "").strip()
    try:
        return float(t)
    except ValueError:
        return None


def month_key(d: date) -> str:
    return d.strftime("%Y-%m")


_NAME_NOISE = {
    "M/S", "MS", "MR", "MRS", "MISS", "SHRI", "SMT", "SRI", "DR", "PVT", "PRIVATE", "LTD",
    "LIMITED", "LLP", "AND", "THE", "&", "PROP", "PROPRIETOR",
}


def _name_tokens(s: str) -> list[str]:
    s = re.sub(r"\bM\s*[/.]\s*S\b\.?", " ", (s or "").upper())          # "M/s", "M.S." (messrs) before splitting
    s = re.sub(r"[^A-Za-z0-9& ]+", " ", s)
    return [t for t in s.split() if t and t not in _NAME_NOISE]


# Words that describe a line of business rather than identify one. Two firms that share only these
# ("Siva Textiles" vs "Sri Lakshmi Textiles") are different businesses, so they are ignored when matching.
_BUSINESS_GENERIC = {
    "TEXTILES", "TEXTILE", "TEX", "FABRICS", "GARMENTS", "APPARELS", "MILLS", "TRADERS", "TRADING", "TRADE",
    "ENTERPRISES", "ENTERPRISE", "INDUSTRIES", "INDUSTRY", "EXPORTS", "IMPORTS", "EXPORT", "IMPORT", "FOODS", "FOOD",
    "MOTORS", "AUTOMOBILES", "AUTOMOBILE", "AUTO", "GARAGE", "WORKS", "WORKSHOP", "STORE", "STORES", "SHOP", "MART",
    "AGENCIES", "AGENCY", "COMPANY", "CO", "CORPORATION", "CORP", "SERVICES", "SERVICE", "SOLUTIONS", "GROUP",
    "INTERNATIONAL", "INDIA", "CENTRE", "CENTER", "HARDWARE", "ELECTRICALS", "ELECTRONICS", "ASSOCIATES", "SONS",
    "BROTHERS", "BROS", "CONSTRUCTIONS", "CONSTRUCTION", "ENGINEERING", "PRODUCTS", "DISTRIBUTORS", "SUPPLIERS",
    "MANUFACTURING", "MANUFACTURERS", "OPC", "FIRM", "CONCERN",
}
_MATCH_RANK = {"fail": 0, "warn": 1, "pass": 2}


def name_match(declared: str, document: str, kind: str = "person") -> tuple[str, float, str]:
    """Compare a name typed on the application with the name printed on a document.

    Returns (status, score, note) with status pass | warn | fail:
      pass – every word matches both ways (word order, titles, M/S and small OCR typos tolerated)
      warn – only part of the name matches (e.g. a first name alone) or the spelling is loosely similar
      fail – the names identify different people or businesses
    kind="business" ignores generic trade words such as Textiles or Traders, so only the distinctive
    part of a firm's name decides the match."""
    ta, tb = _name_tokens(declared), _name_tokens(document)
    if not ta or not tb:
        return "warn", 0.0, "name could not be compared"
    if kind == "business":
        da = [t for t in ta if t not in _BUSINESS_GENERIC]
        dbt = [t for t in tb if t not in _BUSINESS_GENERIC]
        if da and dbt:
            ta, tb = da, dbt
    score = SequenceMatcher(None, " ".join(sorted(ta)), " ".join(sorted(tb))).ratio()

    def covered(words, others):
        return all(any(SequenceMatcher(None, w, o).ratio() >= 0.85 for o in others) for w in words)

    a_in_b, b_in_a = covered(ta, tb), covered(tb, ta)
    if (a_in_b and b_in_a) or score >= 0.85:
        return "pass", round(max(score, 0.9), 3), "match"
    if a_in_b or b_in_a:
        return "warn", round(max(score, 0.7), 3), "partial match – only part of the name matches"
    if score >= 0.6:
        return "warn", round(score, 3), "names are only loosely similar"
    return "fail", round(score, 3), "different name"


def best_match(*results: tuple[str, float, str]) -> tuple[str, float, str]:
    """The strongest of several name_match results (pass beats warn beats fail, then by score)."""
    return max(results, key=lambda r: (_MATCH_RANK[r[0]], r[1]))


def name_similarity(a: str, b: str) -> float:
    """0..1 similarity tolerant to word order, titles, M/S, Pvt Ltd and OCR typos."""
    ta, tb = _name_tokens(a), _name_tokens(b)
    if not ta or not tb:
        return 0.0
    sa, sb = " ".join(sorted(ta)), " ".join(sorted(tb))
    ratio = SequenceMatcher(None, sa, sb).ratio()
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if all(any(SequenceMatcher(None, t, u).ratio() >= 0.85 for u in long_) for t in short):
        ratio = max(ratio, 0.9)
    return round(ratio, 3)


def safe_div(a, b, default=0.0):
    try:
        return a / b if b else default
    except Exception:
        return default
