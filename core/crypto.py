"""Encryption at rest for everything that holds applicant data: uploaded documents, CAM PDFs, outbox e-mails, the
agents' extracted output (JSON) and trace lines in the database, and each user's MFA secret.

Algorithm: Fernet (AES-128-CBC + HMAC-SHA256, random IV, authenticated – a modified file fails to decrypt).
Keys      : UW_DATA_KEY = one or more Fernet keys, comma-separated. The FIRST encrypts; all of them decrypt, so a key
            can be rotated by putting the new key first and keeping the old one until data is re-encrypted.
            Without UW_DATA_KEY a key is generated once into DATA_DIR/.data_key (fine for a laptop demo). In
            production put the key in a secrets vault / environment, never on the same disk as the data.
            Losing the key means losing the data.
Audit key : UW_AUDIT_KEY (or DATA_DIR/.audit_key) – a separate HMAC key for the tamper-evident activity log."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

import config

FILE_MAGIC = b"UWENC1:"          # prefix of every encrypted file
TEXT_PREFIX = "enc:v1:"          # prefix of every encrypted database value
_fernet: MultiFernet | None = None
_audit_key: bytes | None = None
_LOCK = threading.Lock()


def _key_file(name: str, make) -> str:
    """Read a key file, creating it (owner-only permissions) on first use. Called under _LOCK."""
    f = config.DATA_DIR / name
    if f.exists():
        value = f.read_text().strip()
        if not value:
            raise RuntimeError(f"{f} is empty – restore the key from backup; without it the data cannot be read")
        return value
    value = make()
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as h:
        h.write(value)
    return value


def _keys() -> list[bytes]:
    env = os.getenv("UW_DATA_KEY", "").strip()
    raw = [k.strip() for k in env.split(",") if k.strip()] if env else [_key_file(".data_key", lambda: Fernet.generate_key().decode())]
    return [k.encode() for k in raw]


def fernet() -> MultiFernet:
    global _fernet
    if _fernet is None:
        with _LOCK:
            if _fernet is None:
                _fernet = MultiFernet([Fernet(k) for k in _keys()])
    return _fernet


class DecryptionError(Exception):
    pass


# ---------------------------------------------------------------- bytes / files
def encrypt_bytes(data: bytes) -> bytes:
    return FILE_MAGIC + fernet().encrypt(data)


def decrypt_bytes(blob: bytes) -> bytes:
    """Encrypted blobs are decrypted; data written before encryption was switched on is returned as is."""
    if not blob.startswith(FILE_MAGIC):
        return blob
    try:
        return fernet().decrypt(blob[len(FILE_MAGIC):])
    except InvalidToken as e:
        raise DecryptionError("file cannot be decrypted – wrong data key, or the file was modified") from e


def write_file(path: Path, data: bytes) -> Path:
    """Encrypt and write atomically (a crash never leaves a half-written file)."""
    path = Path(path)
    tmp = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
    tmp.write_bytes(encrypt_bytes(data))
    os.replace(tmp, path)
    return path


def read_file(path: Path) -> bytes:
    return decrypt_bytes(Path(path).read_bytes())


def is_encrypted_file(path: Path) -> bool:
    with open(path, "rb") as f:
        return f.read(len(FILE_MAGIC)) == FILE_MAGIC


# ---------------------------------------------------------------- text (database values)
def seal_text(text: str | None) -> str | None:
    if text is None:
        return None
    return TEXT_PREFIX + fernet().encrypt(text.encode("utf-8")).decode("ascii")


def open_text(value: str | None) -> str | None:
    if not value or not value.startswith(TEXT_PREFIX):
        return value
    try:
        return fernet().decrypt(value[len(TEXT_PREFIX):].encode("ascii")).decode("utf-8")
    except InvalidToken as e:
        raise DecryptionError("database value cannot be decrypted – wrong data key, or the value was modified") from e


# ---------------------------------------------------------------- audit-log HMAC
def audit_key() -> bytes:
    global _audit_key
    if _audit_key is None:
        with _LOCK:
            if _audit_key is None:
                env = os.getenv("UW_AUDIT_KEY", "").strip()
                _audit_key = (env or _key_file(".audit_key", lambda: secrets.token_hex(32))).encode()
    return _audit_key


def audit_mac(prev: str, fields: list) -> str:
    msg = "\x1f".join([prev or ""] + ["" if v is None else str(v) for v in fields]).encode("utf-8")
    return hmac.new(audit_key(), msg, hashlib.sha256).hexdigest()
