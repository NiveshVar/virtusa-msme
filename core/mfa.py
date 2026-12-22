"""Two-factor sign-in with time-based one-time passwords (TOTP, RFC 6238) – works with Google Authenticator,
Microsoft Authenticator and similar apps. 6 digits, 30-second steps, ±1 step of clock drift, and a code can be
used only once (the last accepted time step is stored, so a code seen over someone's shoulder cannot be replayed)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from urllib.parse import quote

STEP = 30
DIGITS = 6


def new_secret() -> str:
    return base64.b32encode(os.urandom(20)).decode("ascii").rstrip("=")


def _key(secret: str) -> bytes:
    s = secret.strip().replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def code_at(secret: str, counter: int) -> str:
    digest = hmac.new(_key(secret), counter.to_bytes(8, "big"), hashlib.sha1).digest()
    o = digest[-1] & 0x0F
    value = (int.from_bytes(digest[o:o + 4], "big") & 0x7FFFFFFF) % (10 ** DIGITS)
    return f"{value:0{DIGITS}d}"


def current_counter(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // STEP)


def verify(secret: str, code: str, last_counter: int | None, now: float | None = None, window: int = 1) -> int | None:
    """Return the accepted time step, or None. Steps at or before last_counter are refused (no replay)."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != DIGITS or not secret:
        return None
    t = current_counter(now)
    for c in range(t - window, t + window + 1):
        if last_counter is not None and c <= last_counter:
            continue
        if hmac.compare_digest(code_at(secret, c), code):
            return c
    return None


def provisioning_uri(secret: str, username: str, issuer: str) -> str:
    label = quote(f"{issuer}:{username}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&digits={DIGITS}&period={STEP}&algorithm=SHA1"


def grouped(secret: str) -> str:
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
