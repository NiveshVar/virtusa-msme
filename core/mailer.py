"""Send the CAM report to the officer. Uses SMTP when configured (SMTP_HOST etc.).
When SMTP is NOT configured – or the server rejects the message – the complete .eml is written to
data/outbox/ and the status says exactly that. It never reports 'sent' unless the SMTP server accepted it."""
from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path

import config
from core import crypto


def build_message(to_addr: str, subject: str, text: str, html: str, attachment: Path | None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = config.SMTP["from"]
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    # The CAM carries personal data: attached only when UW_EMAIL_ATTACH_CAM=1, otherwise the mail holds just the link
    if config.EMAIL_ATTACH_CAM and attachment and attachment.exists():
        name = attachment.name[:-4] if attachment.name.endswith(".enc") else attachment.name
        msg.add_attachment(crypto.read_file(attachment), maintype="application", subtype="pdf", filename=name)
    return msg


def _save_outbox(msg: EmailMessage, ref: str) -> Path:
    p = config.OUTBOX_DIR / f"{ref}.eml.enc"            # encrypted at rest; read with tools/decrypt_file.py
    crypto.write_file(p, bytes(msg))
    return p


def send(to_addr: str, subject: str, text: str, html: str, attachment: Path | None, ref: str) -> dict:
    """Returns {"status": "sent"|"queued_outbox"|"failed", "detail": str, "outbox": path|None}."""
    msg = build_message(to_addr, subject, text, html, attachment)
    cfg = config.SMTP
    if not cfg["host"]:
        p = _save_outbox(msg, ref)
        return {"status": "queued_outbox", "outbox": str(p),
                "detail": f"SMTP is not configured, so the email to {to_addr} was saved to {p.name} in the outbox folder. "
                          f"Set SMTP_HOST / SMTP_USER / SMTP_PASSWORD to deliver it."}
    try:
        if cfg["security"] == "ssl":
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=cfg["timeout"], context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=cfg["timeout"])
        with server:
            server.ehlo()
            if cfg["security"] == "starttls":
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
            if cfg["user"]:
                server.login(cfg["user"], cfg["password"])
            refused = server.send_message(msg)
        if refused:
            p = _save_outbox(msg, ref)
            return {"status": "failed", "outbox": str(p), "detail": f"Server refused recipient(s): {refused}"}
        return {"status": "sent", "outbox": None, "detail": f"Delivered to SMTP server {cfg['host']} for {to_addr}"}
    except Exception as e:
        p = _save_outbox(msg, ref)
        return {"status": "failed", "outbox": str(p), "detail": f"SMTP error: {e}. A copy was saved to {p.name}."}
