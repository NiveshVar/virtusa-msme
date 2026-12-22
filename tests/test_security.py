"""Security tests – run with:  python tests/test_security.py

Branch isolation, encryption at rest, virus scanning (against a fake ClamAV daemon), upload safety checks
(zip bomb, macros, PDF scripts, password-protected PDF, decompression bomb, RTF objects), the document sandbox
(no network, hard timeout), two-factor sign-in (RFC 6238 vectors, replay refused), idle timeout, persistent
lockout, tamper-evident audit log, data retention and the link-only CAM e-mail."""
from __future__ import annotations

import io
import os
import re
import socketserver
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from harness import fresh_env, make_app, run_pipeline  # noqa: E402

CLEAN = ROOT / "sample_documents" / "clean"
CLEAN_DOCS = [CLEAN / "bank_statement.pdf", CLEAN / "gst_return.docx", CLEAN / "itr_acknowledgement.pdf", CLEAN / "kyc_pan_aadhaar.png"]
MARKER = b"UW-TEST-MALWARE-MARKER"          # our fake ClamAV flags this (no real virus signature in the repo)


# ---------------------------------------------------------------------------- helpers
def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _client():
    from web.app import create_app
    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


def _login(c, user="officer", pw="Officer@123"):
    t = _csrf(c.get("/login").get_data(as_text=True))
    return c.post("/login", data={"username": user, "password": pw, "csrf_token": t})


def _new_app(c, files):
    t = _csrf(c.get("/applications/new").get_data(as_text=True))
    form = {"csrf_token": t, "applicant_name": "Rajesh Kumar", "business_name": "Sri Lakshmi Textiles", "business_type": "Textile",
            "vintage_years": "6", "loan_amount": "1000000", "tenure_months": "60", "declared_monthly_revenue": "300000",
            "existing_emi": "15000", "purpose": "Working capital", "officer_id": "1", "documents": files}
    return c.post("/applications/new", data=form, content_type="multipart/form-data", follow_redirects=True)


def _add_user(username, role, branch, pw="Branch@Pass123"):
    from werkzeug.security import generate_password_hash
    from core import db
    db.execute("INSERT INTO users(username,full_name,email,role,branch,password_hash,created_at) VALUES(?,?,?,?,?,?,?)",
               (username, username.title(), f"{username}@bank.test", role, branch, generate_password_hash(pw), db.now()))


class _FakeClamd(socketserver.BaseRequestHandler):
    def handle(self):
        buf = b""
        while not buf.endswith(b"\0"):
            buf += self.request.recv(1)
        assert buf == b"zINSTREAM\0"
        data = b""
        while True:
            n = struct.unpack("!I", self.request.recv(4, socket_flags()))[0]
            if n == 0:
                break
            chunk = b""
            while len(chunk) < n:
                chunk += self.request.recv(n - len(chunk))
            data += chunk
        self.request.sendall(b"stream: Test.Malware.Marker FOUND\0" if MARKER in data else b"stream: OK\0")


def socket_flags():
    import socket
    return socket.MSG_WAITALL if hasattr(socket, "MSG_WAITALL") else 0


def _start_clamd() -> int:
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _FakeClamd)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1]


# ---------------------------------------------------------------------------- two-factor
def test_totp_matches_rfc6238_and_refuses_replay():
    fresh_env()
    from core import mfa
    import base64
    secret = base64.b32encode(b"12345678901234567890").decode()            # RFC 6238 SHA-1 test key
    assert mfa.code_at(secret, 59 // 30) == "287082"                         # 94287082 truncated to 6 digits
    assert mfa.code_at(secret, 1111111109 // 30) == "081804"                 # 07081804
    step = mfa.verify(secret, "287082", None, now=59)
    assert step == 1
    assert mfa.verify(secret, "287082", step, now=59) is None                # the same code cannot be used twice
    assert mfa.verify(secret, "000000", None, now=59) is None


def test_two_factor_sign_in_flow():
    fresh_env()
    from core import activity_log, crypto, db, mfa
    c = _client()
    assert _login(c).status_code == 302
    page = c.get("/account/security").get_data(as_text=True)
    assert "Setup key" in page
    secret = crypto.open_text(db.one("SELECT totp_secret FROM users WHERE username='officer'")["totp_secret"])
    assert db.one("SELECT totp_secret FROM users WHERE username='officer'")["totp_secret"].startswith(crypto.TEXT_PREFIX)
    now_step = mfa.current_counter()
    t = _csrf(page)
    c.post("/account/security", data={"csrf_token": t, "action": "enable", "code": mfa.code_at(secret, now_step)})
    assert db.one("SELECT totp_enabled FROM users WHERE username='officer'")["totp_enabled"] == 1
    c.post("/logout", data={"csrf_token": _csrf(c.get("/").get_data(as_text=True))})

    r = _login(c)
    assert r.status_code == 302 and r.headers["Location"].endswith("/login/verify")
    assert c.get("/").status_code == 302                                     # password alone does not sign in
    t = _csrf(c.get("/login/verify").get_data(as_text=True))
    assert c.post("/login/verify", data={"csrf_token": t, "code": "000000"}).status_code == 401
    code = mfa.code_at(secret, now_step + 1)
    r = c.post("/login/verify", data={"csrf_token": t, "code": code})
    assert r.status_code == 302 and c.get("/").status_code == 200
    c.post("/logout", data={"csrf_token": _csrf(c.get("/").get_data(as_text=True))})
    _login(c)
    t = _csrf(c.get("/login/verify").get_data(as_text=True))
    assert c.post("/login/verify", data={"csrf_token": t, "code": code}).status_code == 401   # replay refused
    assert db.one("SELECT 1 FROM activity_log WHERE action='MFA_FAILED'")
    assert activity_log.verify()["ok"]


def test_enforced_mfa_blocks_everything_until_set_up():
    os.environ["UW_ENFORCE_MFA"] = "1"
    try:
        fresh_env()
        c = _client()
        _login(c)
        r = c.get("/")
        assert r.status_code == 302 and r.headers["Location"].endswith("/account/security")
        assert c.get("/api/applications/1/state").status_code == 403
        assert c.get("/account/security").status_code == 200
    finally:
        os.environ.pop("UW_ENFORCE_MFA", None)


# ---------------------------------------------------------------------------- sessions / lockout
def test_idle_session_is_signed_out():
    fresh_env()
    from core import db
    c = _client()
    _login(c)
    assert c.get("/").status_code == 200
    with c.session_transaction() as s:
        s["seen"] = time.time() - 31 * 60
    r = c.get("/")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    assert db.one("SELECT 1 FROM activity_log WHERE action='SESSION_EXPIRED'")


def test_lockout_survives_a_restart():
    fresh_env()
    c = _client()
    for _ in range(5):
        assert _login(c, pw="wrong").status_code == 401
    c2 = _client()                                                           # a new app instance = server restart
    assert _login(c2).status_code == 429


def test_security_headers():
    fresh_env()
    c = _client()
    r = c.get("/login")
    assert r.headers["X-Frame-Options"] == "DENY" and "no-store" in r.headers["Cache-Control"]
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]


# ---------------------------------------------------------------------------- branch isolation
def test_branch_isolation():
    fresh_env()
    from core import db
    c = _client()
    _login(c)
    assert "APP-" in _new_app(c, [(open(CLEAN_DOCS[0], "rb"), CLEAN_DOCS[0].name)]).get_data(as_text=True)
    assert db.one("SELECT branch FROM applications WHERE id=1")["branch"] == "MAIN"
    _add_user("south_officer", "officer", "SOUTH")
    o = _client()
    assert _login(o, "south_officer", "Branch@Pass123").status_code == 302
    assert "APP-" not in o.get("/").get_data(as_text=True)                   # not listed
    assert o.get("/applications/1").status_code == 404                     # not openable
    assert o.get("/api/applications/1/state").status_code == 404
    assert o.get("/applications/1/report.pdf").status_code == 404
    t = _csrf(o.get("/").get_data(as_text=True))
    assert o.post("/applications/1/decision", data={"csrf_token": t, "decision": "reject", "remarks": "not mine"}).status_code == 404
    assert o.post("/applications/1/start", data={"csrf_token": t}).status_code == 404
    act = o.get("/activity").get_data(as_text=True)
    assert "APP-" not in act and "DOCUMENT_UPLOADED" not in act
    assert "Credit Officer" not in o.get("/applications/new").get_data(as_text=True)   # cannot assign another branch's officer
    assert db.one("SELECT 1 FROM activity_log WHERE action='ACCESS_DENIED' AND username='south_officer'")
    assert db.one("SELECT status FROM applications WHERE id=1")["status"] == "DRAFT"


# ---------------------------------------------------------------------------- encryption at rest
def test_everything_holding_applicant_data_is_encrypted_at_rest():
    fresh_env()
    from core import crypto, db
    c = _client()
    _login(c)
    _new_app(c, [(open(p, "rb"), p.name) for p in CLEAN_DOCS])
    for d in db.query("SELECT stored_path FROM documents"):
        raw = Path(d["stored_path"]).read_bytes()
        assert raw.startswith(crypto.FILE_MAGIC) and b"%PDF" not in raw and b"word/document.xml" not in raw
    t = _csrf(c.get("/applications/1").get_data(as_text=True))
    c.post("/applications/1/start", data={"csrf_token": t})
    for _ in range(240):
        if c.get("/api/applications/1/state").get_json()["app"]["status"] == "AWAITING_DECISION":
            break
        time.sleep(0.25)
    state = c.get("/api/applications/1/state").get_json()
    assert state["app"]["status"] == "AWAITING_DECISION"
    assert state["agents"]["compliance"]["output"]["status"] == "COMPLIANT"   # decrypted transparently for the officer
    rp = Path(db.one("SELECT report_path FROM applications WHERE id=1")["report_path"])
    assert crypto.is_encrypted_file(rp) and b"%PDF" not in rp.read_bytes()
    assert c.get("/applications/1/report.pdf").data.startswith(b"%PDF")
    for r in db.query("SELECT output_json FROM agent_runs WHERE output_json IS NOT NULL"):
        assert r["output_json"].startswith(crypto.TEXT_PREFIX)
    assert all(r["message"].startswith(crypto.TEXT_PREFIX) for r in db.query("SELECT message FROM agent_trace"))
    assert all(r["payload_json"].startswith(crypto.TEXT_PREFIX) for r in db.query("SELECT payload_json FROM a2a_messages"))
    dbraw = Path(db.config.DB_PATH).read_bytes()
    assert b"BQRPK4821L" not in dbraw                                         # the applicant's PAN is nowhere in clear text
    outbox = list(db.config.OUTBOX_DIR.glob("*.eml.enc"))
    assert outbox and crypto.is_encrypted_file(outbox[0])
    mail = crypto.read_file(outbox[0]).decode("utf-8", "replace")
    assert "application/pdf" not in mail and "not attached" in mail           # link only, no CAM attachment


def test_wrong_key_never_returns_silently_empty_data():
    fresh_env()
    from core import crypto
    blob = crypto.encrypt_bytes(b"secret")
    from cryptography.fernet import Fernet, MultiFernet
    crypto._fernet = MultiFernet([Fernet(Fernet.generate_key())])
    try:
        crypto.decrypt_bytes(blob)
        raise AssertionError("decryption with the wrong key must fail")
    except crypto.DecryptionError:
        pass


# ---------------------------------------------------------------------------- antivirus
def test_virus_scan_blocks_and_quarantines_infected_upload():
    port = _start_clamd()
    os.environ.update(UW_AV_MODE="clamd", UW_CLAMD_PORT=str(port))
    try:
        fresh_env()
        from core import crypto, db
        import config
        c = _client()
        _login(c)
        bad = io.BytesIO(b"Statement of account\nOpening balance 100\n" + MARKER + b"\n" * 20)
        html = _new_app(c, [(bad, "statement.txt"), (open(CLEAN_DOCS[1], "rb"), CLEAN_DOCS[1].name)]).get_data(as_text=True)
        assert "virus scanner found a threat" in html
        docs = db.query("SELECT original_name, av_status FROM documents")
        assert [d["original_name"] for d in docs] == ["gst_return.docx"] and docs[0]["av_status"] == "clean"
        q = list(config.QUARANTINE_DIR.iterdir())
        assert len(q) == 1 and crypto.is_encrypted_file(q[0]) and MARKER in crypto.read_file(q[0])
        assert db.one("SELECT details FROM activity_log WHERE action='MALWARE_BLOCKED'")["details"].startswith("statement.txt: Test.Malware.Marker")
    finally:
        for k in ("UW_AV_MODE", "UW_CLAMD_PORT"):
            os.environ.pop(k, None)


def test_required_scanner_unavailable_refuses_uploads():
    os.environ.update(UW_AV_MODE="clamd", UW_CLAMD_PORT="1", UW_AV_REQUIRED="1")
    try:
        fresh_env()
        from core import db
        c = _client()
        _login(c)
        html = _new_app(c, [(open(CLEAN_DOCS[1], "rb"), CLEAN_DOCS[1].name)]).get_data(as_text=True)
        assert "virus scanner is unavailable" in html
        assert not db.query("SELECT 1 FROM documents")
    finally:
        for k in ("UW_AV_MODE", "UW_CLAMD_PORT", "UW_AV_REQUIRED"):
            os.environ.pop(k, None)


# ---------------------------------------------------------------------------- upload safety (sandbox inspection)
def _zip(entries: dict[str, bytes]) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in entries.items():
            z.writestr(n, d)
    return b.getvalue()


def test_dangerous_files_are_refused_before_parsing():
    fresh_env()
    from pypdf import PdfWriter
    from PIL import Image
    from core import sandbox

    def pdf(js=False, password=None):
        w = PdfWriter()
        w.add_blank_page(200, 200)
        if js:
            w.add_js("app.alert('x');")
        if password:
            w.encrypt(password)
        b = io.BytesIO(); w.write(b)
        return b.getvalue()

    img = io.BytesIO(); Image.new("1", (10_000, 10_000)).save(img, "PNG")
    docx_xml = b"<w:document xmlns:w='x'/>"
    cases = {
        "zip bomb": (_zip({"word/document.xml": docx_xml, "word/media/big.bin": b"\0" * 20_000_000}), "x.docx", "abnormal size"),
        "macros": (_zip({"word/document.xml": docx_xml, "word/vbaProject.bin": b"macro"}), "x.docx", "macros"),
        "pdf script": (pdf(js=True), "x.pdf", "active content"),
        "pdf password": (pdf(password="s3cret"), "x.pdf", "password-protected"),
        "pixel bomb": (img.getvalue(), "x.png", "megapixels"),
        "rtf object": (b"{\\rtf1 hello {\\object\\objemb{\\objdata 0105}}}", "x.rtf", "embedded objects"),
        "not a document": (b"MZ\x90\x00\x03" + b"\x00" * 200, "x.pdf", "not a readable document"),
    }
    for name, (data, fn, expect) in cases.items():
        r = sandbox.inspect_bytes(data, fn)
        assert not r["ok"] and expect in (r.get("reason") or ""), (name, r)
    ok = sandbox.inspect_bytes(pdf(), "fine.pdf")
    assert ok["ok"] and ok["format"] == "pdf"
    for p in CLEAN_DOCS:                                                     # real sample documents pass
        assert sandbox.inspect_bytes(p.read_bytes(), p.name)["ok"], p.name


def test_dangerous_upload_is_not_stored_and_is_logged():
    fresh_env()
    from core import db
    c = _client()
    _login(c)
    bomb = _zip({"word/document.xml": b"<x/>", "word/media/big.bin": b"\0" * 20_000_000})
    html = _new_app(c, [(io.BytesIO(bomb), "statement.docx")]).get_data(as_text=True)
    assert "not accepted" in html and "zip bomb" in html
    assert not db.query("SELECT 1 FROM documents")
    assert db.one("SELECT 1 FROM activity_log WHERE action='UPLOAD_REJECTED'")


# ---------------------------------------------------------------------------- sandbox
def test_sandbox_worker_has_no_network():
    code = ("import sys; sys.path.insert(0, r'%s'); import sandbox_worker as w; w._harden(0, 0); import socket\n"
            "try:\n    socket.create_connection(('127.0.0.1', 80), timeout=1); print('CONNECTED')\n"
            "except PermissionError as e:\n    print('BLOCKED', e)\n" % (ROOT / "core"))
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60).stdout
    assert out.startswith("BLOCKED"), out


def test_sandbox_gets_no_secrets():
    from core import sandbox
    assert not any(("KEY" in k or "PASSWORD" in k or "SECRET" in k) for k in sandbox._ENV_KEEP)


def test_sandbox_timeout_sends_document_to_human_review():
    os.environ["UW_SANDBOX_TIMEOUT_S"] = "0.05"
    try:
        fresh_env()
        r = run_pipeline(make_app([CLEAN_DOCS[0]], declared_monthly_revenue=300_000))
        doc = r["out"]["document_intelligence"]["documents"][0]
        assert doc["review"]["required"] and any("longer than" in w for w in doc["review"]["reasons"]), doc
    finally:
        os.environ.pop("UW_SANDBOX_TIMEOUT_S", None)


# ---------------------------------------------------------------------------- audit log
def test_audit_log_is_append_only_and_tamper_evident():
    fresh_env()
    from core import activity_log, db
    import config
    for i in range(5):
        activity_log.log("TEST_EVENT", "tester", None, f"event {i}")
    assert activity_log.verify()["ok"]
    for sql in ("UPDATE activity_log SET details='edited' WHERE id=2", "DELETE FROM activity_log WHERE id=2"):
        try:
            db.execute(sql)
            raise AssertionError(f"{sql} must be refused")
        except sqlite3.DatabaseError as e:
            assert "append-only" in str(e)
    # an attacker with raw database access removes the protection and edits an entry: the chain shows it
    con = sqlite3.connect(config.DB_PATH)
    con.execute("DROP TRIGGER activity_log_no_update")
    con.execute("UPDATE activity_log SET details='edited' WHERE id=3")
    con.commit(); con.close()
    v = activity_log.verify()
    assert not v["ok"] and v["broken_at"] == 3, v


# ---------------------------------------------------------------------------- retention
def test_retention_erases_old_decided_cases_only():
    os.environ["UW_RETENTION_DAYS"] = "30"
    try:
        fresh_env()
        from core import activity_log, db, retention
        old = make_app(CLEAN_DOCS, declared_monthly_revenue=300_000)
        run_pipeline(old)
        keep = make_app(CLEAN_DOCS[:1])                                       # still open – never purged
        db.execute("UPDATE applications SET status='APPROVED', decision='Approved', decision_at='2020-01-01T10:00:00+05:30' WHERE id=?", (old,))
        files = [Path(d["stored_path"]) for d in db.query("SELECT stored_path FROM documents WHERE application_id=?", (old,))]
        report = Path(db.one("SELECT report_path FROM applications WHERE id=?", (old,))["report_path"])
        done = retention.purge_expired()
        assert [d["ref"] for d in done] == [db.one("SELECT ref FROM applications WHERE id=?", (old,))["ref"]]
        assert not any(f.exists() for f in files) and not report.exists()
        assert not db.query("SELECT 1 FROM documents WHERE application_id=?", (old,))
        assert not db.query("SELECT 1 FROM agent_runs WHERE application_id=? AND output_json IS NOT NULL", (old,))
        a = db.one("SELECT * FROM applications WHERE id=?", (old,))
        assert a["purged_at"] and a["decision"] == "Approved"                  # the decision record stays
        assert db.query("SELECT 1 FROM documents WHERE application_id=?", (keep,))
        assert db.one("SELECT 1 FROM activity_log WHERE action='RETENTION_PURGE'") and activity_log.verify()["ok"]
        assert retention.purge_expired() == []                                 # idempotent
    finally:
        os.environ.pop("UW_RETENTION_DAYS", None)


if __name__ == "__main__":
    import traceback
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            t0 = time.time()
            try:
                fn(); print(f"PASS  {name}  ({time.time() - t0:.1f}s)")
            except Exception:
                fails += 1; print(f"FAIL  {name}"); traceback.print_exc()
    sys.exit(1 if fails else 0)
