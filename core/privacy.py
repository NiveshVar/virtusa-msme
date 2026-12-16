"""Data minimisation before any document text leaves the machine.

Nothing is sent to an external LLM until it has passed through `mask()` and `residual_findings()`:

* Reversible pseudonyms (restored locally after the LLM answers, never seen by the LLM):
    PAN → [PAN_n] · GSTIN → [GSTIN_n] · applicant / business name → [APPLICANT_NAME] / [BUSINESS_NAME]
* Irreversible redaction (the LLM does not need these to read a statement):
    Aadhaar → XXXX XXXX 1234 · bank account / long reference numbers → XXXX1234 · phone → [PHONE]
    e-mail → [EMAIL] · UPI handle → [UPI_ID] · date of birth → [DOB]

Amounts, transaction dates and narration words are kept: without them nothing can be extracted.
The pseudonym map lives only in memory for the duration of one extraction.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from core.validators import AADHAAR_RE, GSTIN_RE, PAN_RE, valid_aadhaar

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\b")
_UPI_RE = re.compile(r"\b[A-Za-z0-9._-]{2,}@[A-Za-z][A-Za-z0-9]+\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)")
_ACCOUNT_RE = re.compile(r"(?<![\d,.])\d{9,18}(?!\d)(?!\.\d)")
_DOB_RE = re.compile(r"((?:dob|date\s+of\s+birth|birth\s+date|year\s+of\s+birth)\s*[:/\-]?\s*)"
                     r"(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{4})", re.I)


class PrivacyError(Exception):
    """Raised when text still contains an identifier after masking; it is then never sent."""


@dataclass
class MaskResult:
    text: str
    vault: dict[str, str] = field(default_factory=dict)       # token -> original (reversible items only)
    counts: dict[str, int] = field(default_factory=dict)      # category -> how many were masked (no values)

    def unmask(self, value):
        """Restore pseudonyms in a string (or recursively in lists / dicts) returned by the LLM."""
        if isinstance(value, str):
            for token, original in self.vault.items():
                value = value.replace(token, original)
            return value
        if isinstance(value, list):
            return [self.unmask(v) for v in value]
        if isinstance(value, dict):
            return {k: self.unmask(v) for k, v in value.items()}
        return value

    def summary(self) -> str:
        return ", ".join(f"{n} {k}" for k, n in sorted(self.counts.items())) or "nothing"


def mask(text: str, names: dict[str, str] | None = None) -> MaskResult:
    """`names` maps a placeholder label (e.g. "APPLICANT_NAME") to the known value from the application form."""
    res = MaskResult(text=text or "")
    t = res.text

    def bump(cat: str, n: int = 1) -> None:
        if n:
            res.counts[cat] = res.counts.get(cat, 0) + n

    # 1. known names (whole phrase, case-insensitive). The longest first so a name inside another stays covered.
    for label, value in sorted((names or {}).items(), key=lambda kv: -len(kv[1] or "")):
        value = (value or "").strip()
        if len(value) < 4:
            continue
        pat = re.compile(r"(?<![A-Za-z0-9])" + r"\s+".join(map(re.escape, value.split())) + r"(?![A-Za-z0-9])", re.I)
        found = pat.search(t)
        if found:
            token = f"[{label}]"
            res.vault[token] = found.group(0)
            t, n = pat.subn(token, t)
            bump("name", n)

    # 2. reversible identifiers – GSTIN before PAN (a GSTIN embeds a PAN)
    for cat, rx in (("GSTIN", GSTIN_RE), ("PAN", PAN_RE)):
        seen: dict[str, str] = {}

        def _swap(m, cat=cat, seen=seen):
            v = m.group(0)
            if v not in seen:
                seen[v] = f"[{cat}_{len(seen) + 1}]"
                res.vault[seen[v]] = v
            bump(cat)
            return seen[v]
        t = rx.sub(_swap, t)

    # 3. irreversible redaction
    def _aadhaar(m):
        bump("Aadhaar / 12-digit number")
        return f"XXXX XXXX {m.group(3)}"
    t = AADHAAR_RE.sub(_aadhaar, t)

    t, n = _DOB_RE.subn(lambda m: m.group(1) + "[DOB]", t); bump("date of birth", n)
    t, n = _EMAIL_RE.subn("[EMAIL]", t); bump("e-mail", n)
    t, n = _UPI_RE.subn("[UPI_ID]", t); bump("UPI handle", n)
    t, n = _PHONE_RE.subn("[PHONE]", t); bump("phone", n)

    def _acct(m):
        bump("account / reference number")
        return "XXXX" + m.group(0)[-4:]
    t = _ACCOUNT_RE.sub(_acct, t)

    res.text = t
    return res


def residual_findings(text: str) -> list[str]:
    """Defence in depth: categories of identifiers still visible in already-masked text."""
    found = []
    if PAN_RE.search(text):
        found.append("PAN")
    if GSTIN_RE.search(text):
        found.append("GSTIN")
    if any(valid_aadhaar("".join(m.groups())) for m in AADHAAR_RE.finditer(text)):
        found.append("Aadhaar")
    if _EMAIL_RE.search(text):
        found.append("e-mail")
    if _ACCOUNT_RE.search(text):
        found.append("account number")
    return found
