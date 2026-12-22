"""System tests – run with:  python -m pytest -q tests   (or: python tests/test_system.py)

They exercise the real code paths: every agent on every supported file format, the A2A scenario,
validators, mail (including a live local SMTP server), and the full web flow with login and CSRF."""
from __future__ import annotations

import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ROOT, fresh_env, make_app, run_pipeline  # noqa: E402

SAMPLES = ROOT / "sample_documents"


def _ensure_samples():
    if not (SAMPLES / "mismatch" / "alt_formats" / "bank_statement_legacy.doc").exists():
        subprocess.run([sys.executable, str(ROOT / "tools" / "make_sample_docs.py"), "--alt"], check=True)
    if not (SAMPLES / "clean" / "bank_statement.pdf").exists():
        subprocess.run([sys.executable, str(ROOT / "tools" / "make_sample_docs.py"), "--scenario", "clean"], check=True)


def core_docs(scn):
    d = SAMPLES / scn
    return [d / "bank_statement.pdf", d / "gst_return.docx", d / "itr_acknowledgement.pdf", d / "kyc_pan_aadhaar.png"]


# ---------------------------------------------------------------------------- validators
def test_validators():
    fresh_env()
    from core.validators import (make_aadhaar, make_gstin, valid_aadhaar, valid_gstin, valid_pan, verhoeff_check_digit)
    assert verhoeff_check_digit("236") == 3                       # published Verhoeff test vector
    a = make_aadhaar("23456789012")
    assert valid_aadhaar(a) and not valid_aadhaar(a[:-1] + str((int(a[-1]) + 1) % 10))
    assert valid_pan("BQRPK4821L") and not valid_pan("BQRXK4821L") and not valid_pan("12345ABCDE")
    g = make_gstin("33", "BQRPK4821L")
    assert valid_gstin(g) and not valid_gstin(g[:-1] + ("A" if g[-1] != "A" else "B"))


def test_emi_and_inr():
    fresh_env()
    from core.utils import emi, inr, principal_for_emi
    assert inr(1234567) == "₹12,34,567" and inr(1000000) == "₹10,00,000" and inr(-5000) == "-₹5,000"
    e = emi(1_000_000, 12.5, 60)
    assert abs(e - 22_497.0) < 5
    assert abs(principal_for_emi(e, 12.5, 60) - 1_000_000) < 5


# ---------------------------------------------------------------------------- every format
def test_every_format_yields_same_transactions():
    _ensure_samples()
    fresh_env()
    from agents.document_intelligence_agent import classify, detect_format, extract_text, parse_bank_statement, resolve_directions
    alt = SAMPLES / "mismatch" / "alt_formats"
    files = [SAMPLES / "mismatch" / "bank_statement.pdf"] + sorted(alt.iterdir())
    assert len(files) >= 9
    for f in files:
        ex = extract_text(f, detect_format(f))
        assert classify(ex.text)[0] == "bank_statement", f.name
        b = parse_bank_statement(ex.text, f.name)
        res = resolve_directions(b["transactions"], b["opening_balance"])
        assert len(b["transactions"]) == 86, (f.name, len(b["transactions"]))
        assert res["ok"], (f.name, res["mismatches"][:2])
        assert round(sum(t["amount"] for t in b["transactions"] if t["direction"] == "credit")) == 2_585_600, f.name


def test_extension_is_not_trusted():
    _ensure_samples()
    fresh_env()
    import shutil, tempfile
    from agents.document_intelligence_agent import detect_format
    t = Path(tempfile.mkdtemp()) / "statement.txt"          # a PDF disguised as .txt
    shutil.copy(SAMPLES / "mismatch" / "bank_statement.pdf", t)
    assert detect_format(t) == "pdf"
    junk = t.with_name("junk.pdf"); junk.write_bytes(b"\x00\x01\x02\x03\xff\xfe" * 50)
    assert detect_format(junk) == "unknown"


# ---------------------------------------------------------------------------- scenario
def test_mismatch_scenario_full_a2a_flow():
    _ensure_samples()
    fresh_env()
    r = run_pipeline(make_app(core_docs("mismatch")))
    out, a = r["out"], r["app"]
    assert a["status"] == "AWAITING_DECISION" and a["report_path"] and Path(a["report_path"]).exists()
    fin, fr, rk, comp, loan = (out[k] for k in ("financial_analysis", "fraud_detection", "risk_assessment", "compliance", "loan_structuring"))
    assert fin["mismatch"] and 0.38 < fin["variance"]["declared_vs_bank"] < 0.42           # ₹5L declared vs ~₹3L in bank
    assert fin["bank"]["large_credit_ids"], "₹8L credit must be set aside"
    assert fr["mode"] == "targeted_investigation" and fr["model"]["name"] == "IsolationForest" and fr["model"]["trained"]
    big = [f for f in fr["flagged"] if f["amount"] == 800000 and f["direction"] == "credit"]
    assert big and big[0]["severity"] == "high"
    assert rk["preliminary"]["dscr"] > rk["final"]["dscr"] and rk["final"]["risk_score"] > rk["preliminary"]["risk_score"]
    assert comp["status"] == "COMPLIANT"
    assert loan["recommendation"] == "REFER_TO_OFFICER"                                     # never auto-decides; refers
    seq = [(m["sender"], m["receiver"], m["channel"]) for m in r["a2a"]]
    i1 = seq.index(("financial_analysis", "orchestrator", "task_request"))
    i2 = seq.index(("orchestrator", "fraud_detection", "task_request"))
    i3 = seq.index(("fraud_detection", "orchestrator", "response"))
    i4 = seq.index(("orchestrator", "risk_assessment", "evidence"))
    assert i1 < i2 < i3 < i4 < seq.index(("orchestrator", "officer", "evidence"))
    assert not any({m[0], m[1]} == {"financial_analysis", "fraud_detection"} for m in seq), "agents must not talk directly"
    from core import db
    assert db.one("SELECT 1 FROM activity_log WHERE action='CAM_GENERATED'")
    assert db.one("SELECT 1 FROM activity_log WHERE action IN ('EMAIL_QUEUED_OUTBOX','EMAIL_SENT')")
    from core import crypto
    assert crypto.is_encrypted_file(Path(a["report_path"]))                               # encrypted at rest
    pdf = crypto.read_file(Path(a["report_path"]))
    assert pdf.startswith(b"%PDF") and len(pdf) > 8000


def test_clean_scenario_no_false_alarm():
    _ensure_samples()
    fresh_env()
    r = run_pipeline(make_app(core_docs("clean"), declared_monthly_revenue=300_000))
    out = r["out"]
    assert not out["financial_analysis"]["mismatch"]
    assert out["fraud_detection"]["mode"] == "routine_screening" and out["fraud_detection"]["counts"]["high"] == 0
    assert not any(m["sender"] == "financial_analysis" and m["channel"] == "task_request" for m in r["a2a"])
    assert r["out"]["loan_structuring"]["recommendation"] in ("APPROVE", "CONDITIONAL_APPROVE")


def test_existing_emi_is_cross_checked_against_the_statement():
    """The clean statement repays HDFC ₹15,000 on the 15th of every month."""
    _ensure_samples()
    fresh_env()
    ok = run_pipeline(make_app(core_docs("clean"), declared_monthly_revenue=300_000, existing_emi=15_000))["out"]
    ec = ok["financial_analysis"]["emi_check"]
    assert ec["status"] == "match" and ec["detected_monthly"] == 15_000
    assert ec["obligations"][0]["regular"] and ec["obligations"][0]["months_paid"] == ec["obligations"][0]["months_in_statement"]
    assert not any(w in c for c in ok["loan_structuring"]["conditions"] for w in ("Undeclared", "not fully visible", "irregular"))

    hidden = run_pipeline(make_app(core_docs("clean"), declared_monthly_revenue=300_000, existing_emi=0))["out"]
    assert hidden["financial_analysis"]["emi_check"]["status"] == "undeclared"
    assert hidden["risk_assessment"]["current"]["existing_emi"] == 15_000            # the higher, real figure drives DSCR
    assert hidden["loan_structuring"]["recommendation"] != "APPROVE"
    assert any("Undeclared borrowing" in c for c in hidden["loan_structuring"]["conditions"])

    over = run_pipeline(make_app(core_docs("clean"), declared_monthly_revenue=300_000, existing_emi=30_000))["out"]
    assert over["financial_analysis"]["emi_check"]["status"] == "partial"
    assert over["risk_assessment"]["current"]["existing_emi"] == 30_000
    assert any("not fully visible" in c for c in over["loan_structuring"]["conditions"])


def test_overstated_revenue_always_carries_a_condition():
    _ensure_samples()
    fresh_env()
    loan = run_pipeline(make_app(core_docs("clean"), declared_monthly_revenue=500_000))["out"]["loan_structuring"]
    assert loan["recommendation"] != "APPROVE"
    assert any("above the bank-evidenced" in c for c in loan["conditions"])


def test_missing_documents_and_unreadable_input_degrade_gracefully():
    _ensure_samples()
    fresh_env()
    r = run_pipeline(make_app([SAMPLES / "mismatch" / "gst_return.docx"]))                 # only a GST return
    assert r["app"]["status"] == "AWAITING_DECISION"
    out = r["out"]
    assert out["financial_analysis"]["available"] is False
    assert out["compliance"]["status"] == "NON-COMPLIANT" and "Bank statement" in out["compliance"]["missing"]
    assert out["loan_structuring"]["recommendation"] == "REQUEST_DOCUMENTS"


def test_tampered_statement_is_caught():
    _ensure_samples()
    fresh_env()
    import tempfile
    txt = (SAMPLES / "mismatch" / "alt_formats" / "bank_statement.txt").read_text()
    lines = txt.splitlines()
    for i, l in enumerate(lines):                         # alter one transaction amount but leave the balance
        if "RTGS-CR-PRIME" in l:
            lines[i] = l.replace("800,000.00", "850,000.00")
    p = Path(tempfile.mkdtemp()) / "edited_statement.txt"; p.write_text("\n".join(lines))
    r = run_pipeline(make_app([p, SAMPLES / "mismatch" / "gst_return.docx", SAMPLES / "mismatch" / "itr_acknowledgement.pdf",
                               SAMPLES / "mismatch" / "kyc_pan_aadhaar.png"]))
    bank = r["out"]["document_intelligence"]["consolidated"]["bank"]
    assert not bank["integrity"]["ok"]
    assert any(c["item"] == "Running-balance integrity" and c["status"] == "fail" for c in r["out"]["compliance"]["checklist"])


def test_name_mismatch_and_bad_pan_flagged():
    _ensure_samples()
    fresh_env()
    r = run_pipeline(make_app(core_docs("mismatch"), applicant_name="Suresh Menon", business_name="Blue Ocean Traders"))
    comp = r["out"]["compliance"]
    assert comp["status"] != "COMPLIANT" and comp["inconsistencies"]


# ---------------------------------------------------------------------------- identity / name matching
def test_name_matching_rules():
    from core.utils import name_match
    cases = [  # (application, document, kind, expected)
        ("Rajesh Kumar", "RAJESH KUMAR", "person", "pass"),
        ("Kumar Rajesh", "Rajesh Kumar", "person", "pass"),              # word order
        ("Rajesh Kumaar", "RAJESH KUMAR", "person", "pass"),             # OCR / typing typo
        ("rajesh", "RAJESH KUMAR", "person", "warn"),                    # first name only is not proof
        ("Rajesh Kumar", "R. Kumar", "person", "warn"),
        ("nivesh", "RAJESH KUMAR", "person", "fail"),
        ("Sri Lakshmi Textiles", "SRI LAKSHMI TEXTILES", "business", "pass"),
        ("M/s Annapurna Foods", "Annapurna Foods", "business", "pass"),
        ("Lakshmi Textiles", "Sri Lakshmi Textile Mills", "business", "pass"),
        ("siva textiles", "Sri Lakshmi Textiles", "business", "fail"),   # sharing "Textiles" is not a match
        ("garage", "Sri Lakshmi Textiles", "business", "fail"),
    ]
    for a, b, kind, want in cases:
        assert name_match(a, b, kind)[0] == want, (a, b, kind, name_match(a, b, kind))


def test_documents_of_another_person_are_an_identity_hard_stop():
    _ensure_samples()
    fresh_env()
    r = run_pipeline(make_app(core_docs("clean"), applicant_name="nivesh", business_name="garage", declared_monthly_revenue=250_000))
    comp, loan = r["out"]["compliance"], r["out"]["loan_structuring"]
    assert comp["status"] == "NON-COMPLIANT" and comp["identity"]["mismatch"] and len(comp["identity"]["failures"]) >= 3
    assert loan["recommendation"] == "IDENTITY_MISMATCH" and loan["available"] is False and loan["hard_stop"]
    assert "suggested_amount" not in loan and "rate_min" not in loan                      # no terms on someone else's documents
    assert any("own KYC" in c for c in loan["conditions"])
    assert r["app"]["ai_recommendation"] == "IDENTITY_MISMATCH" and r["app"]["status"] == "AWAITING_DECISION"


def test_wrong_business_name_is_a_hard_stop_and_partial_name_is_conditional():
    _ensure_samples()
    fresh_env()
    # right owner, different business: "Siva Textiles" is not "Sri Lakshmi Textiles"
    r = run_pipeline(make_app(core_docs("clean"), applicant_name="Rajesh Kumar", business_name="Siva Textiles", declared_monthly_revenue=300_000))
    assert r["out"]["compliance"]["identity"]["mismatch"]
    assert r["out"]["loan_structuring"]["recommendation"] == "IDENTITY_MISMATCH"
    # first name only: not a mismatch, but not a clean pass either
    r = run_pipeline(make_app(core_docs("clean"), applicant_name="rajesh", business_name="Sri Lakshmi Textiles", declared_monthly_revenue=300_000))
    comp = r["out"]["compliance"]
    assert not comp["identity"]["mismatch"] and comp["identity"]["partial"] and comp["status"] == "CONDITIONAL"
    assert r["out"]["loan_structuring"]["recommendation"] == "CONDITIONAL_APPROVE"
    assert any("full, exact name" in c for c in r["out"]["loan_structuring"]["conditions"])


def test_officer_cannot_approve_an_identity_mismatch():
    _ensure_samples()
    fresh_env()
    app_id = make_app(core_docs("clean"), applicant_name="nivesh", business_name="garage", declared_monthly_revenue=250_000)
    run_pipeline(app_id)
    from core import db
    from web.app import create_app
    app = create_app(); app.config["TESTING"] = True
    c = app.test_client()
    t = _csrf(c.get("/login").get_data(as_text=True))
    c.post("/login", data={"username": "officer", "password": "Officer@123", "csrf_token": t})
    page = c.get(f"/applications/{app_id}").get_data(as_text=True)
    t = _csrf(page)
    r = c.post(f"/applications/{app_id}/decision", data={"csrf_token": t, "decision": "approve", "remarks": "looks fine"}, follow_redirects=True)
    assert "cannot be approved" in r.get_data(as_text=True)
    row = db.one("SELECT status, decision FROM applications WHERE id=?", (app_id,))
    assert row["status"] == "AWAITING_DECISION" and row["decision"] is None
    assert db.one("SELECT COUNT(*) n FROM activity_log WHERE action='APPROVAL_BLOCKED'")["n"] == 1
    r = c.post(f"/applications/{app_id}/decision", data={"csrf_token": t, "decision": "reject",
                                                       "remarks": "KYC, ITR, GST and bank belong to another person"}, follow_redirects=True)
    assert db.one("SELECT status FROM applications WHERE id=?", (app_id,))["status"] == "REJECTED"
    from core import crypto
    pdf = crypto.read_file(Path(db.one("SELECT report_path FROM applications WHERE id=?", (app_id,))["report_path"]))
    assert pdf.startswith(b"%PDF")


# ---------------------------------------------------------------------------- mail (live local SMTP)
def _fake_smtp(port, box):
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); srv.bind(("127.0.0.1", port)); srv.listen(1)

    def serve():
        c, _ = srv.accept(); f = c.makefile("rwb")
        def w(s): f.write(s.encode() + b"\r\n"); f.flush()
        w("220 test ESMTP"); data = False; buf = []
        while True:
            line = f.readline()
            if not line: break
            cmd = line.decode(errors="replace").rstrip("\r\n")
            if data:
                if cmd == ".": data = False; box.append("\n".join(buf)); w("250 queued")
                else: buf.append(cmd)
                continue
            u = cmd.upper()
            if u.startswith("EHLO") or u.startswith("HELO"): w("250 localhost")
            elif u.startswith("MAIL") or u.startswith("RCPT"): w("250 ok")
            elif u.startswith("DATA"): data = True; w("354 go")
            elif u.startswith("QUIT"): w("221 bye"); break
            else: w("250 ok")
        c.close(); srv.close()
    threading.Thread(target=serve, daemon=True).start()


def test_email_really_sent_via_smtp():
    _ensure_samples()
    import os
    port = 2525 + (int(time.time()) % 300)
    os.environ.update(SMTP_HOST="127.0.0.1", SMTP_PORT=str(port), SMTP_SECURITY="none", SMTP_FROM="desk@bank.test",
                      UW_EMAIL_ATTACH_CAM="1")
    box: list[str] = []
    _fake_smtp(port, box)
    fresh_env()
    r = run_pipeline(make_app(core_docs("mismatch")))
    for k in ("SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY", "SMTP_FROM", "UW_EMAIL_ATTACH_CAM"): os.environ.pop(k, None)
    assert r["app"]["email_status"] == "sent", r["app"]["email_detail"]
    time.sleep(0.3)
    assert box and "officer@example.com" in box[0] and "CAM" in box[0] and "application/pdf" in box[0]


def test_email_failure_is_reported_not_hidden():
    _ensure_samples()
    import os
    os.environ.update(SMTP_HOST="127.0.0.1", SMTP_PORT="1", SMTP_SECURITY="none")
    fresh_env()
    r = run_pipeline(make_app(core_docs("mismatch")))
    for k in ("SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY"): os.environ.pop(k, None)
    assert r["app"]["email_status"] == "failed" and "SMTP error" in r["app"]["email_detail"]
    assert r["app"]["status"] == "AWAITING_DECISION"                                       # pipeline unaffected


# ---------------------------------------------------------------------------- web
def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def test_web_flow_login_upload_run_decide_log():
    _ensure_samples()
    fresh_env()
    from web.app import create_app
    app = create_app(); app.config["TESTING"] = True
    c = app.test_client()
    assert c.get("/").status_code == 302                                                    # login required
    assert c.get("/api/applications/1/state").status_code == 401
    page = c.get("/login").get_data(as_text=True)
    assert "Set The Case" in page and "AI ORCHESTRATOR" not in page
    assert c.post("/login", data={"username": "officer", "password": "x"}).status_code == 400      # CSRF
    t = _csrf(page)
    assert c.post("/login", data={"username": "officer", "password": "wrong", "csrf_token": t}).status_code == 401
    r = c.post("/login", data={"username": "analyst", "password": "Analyst@123", "csrf_token": t})
    assert r.status_code == 302
    t = _csrf(c.get("/applications/new").get_data(as_text=True))
    files = [(open(p, "rb"), p.name) for p in core_docs("mismatch")] + [(open(SAMPLES / "mismatch" / "alt_formats" / "bank_statement.xlsx", "rb"), "stmt.xlsx")]
    bad = (__import__("io").BytesIO(b"MZ\x90\x00 not a document"), "virus.exe")
    form = {"csrf_token": t, "applicant_name": "Rajesh Kumar", "business_name": "Sri Lakshmi Textiles", "business_type": "Textile",
            "vintage_years": "6", "loan_amount": "1000000", "tenure_months": "60", "declared_monthly_revenue": "500000",
            "existing_emi": "15000", "purpose": "Working capital", "officer_id": "1",
            "documents": files + [bad]}
    r = c.post("/applications/new", data=form, content_type="multipart/form-data", follow_redirects=True)
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and "APP-" in html and "virus.exe" in html and "not accepted" in html
    assert "bank_statement.pdf" in html and "gst_return.docx" in html and "kyc_pan_aadhaar.png" in html
    t = _csrf(html)
    # analyst cannot decide
    from core import db, orchestrator
    assert c.post("/applications/1/start", data={"csrf_token": t}).status_code == 302
    for _ in range(120):
        s = c.get("/api/applications/1/state").get_json()
        if s["app"]["status"] == "AWAITING_DECISION": break
        time.sleep(0.25)
    assert s["app"]["status"] == "AWAITING_DECISION", s["app"]["status"]
    assert set(["document_intelligence", "financial_analysis", "fraud_detection", "risk_assessment", "compliance", "loan_structuring"]) <= set(s["agents"])
    assert all(a["status"].startswith("done") for k, a in s["agents"].items() if k != "orchestrator"), {k: a["status"] for k, a in s["agents"].items()}
    assert "transactions" not in s["agents"]["document_intelligence"]["output"]["consolidated"]["bank"]
    assert c.get("/applications/1/report.pdf").data.startswith(b"%PDF")
    assert c.post("/applications/1/decision", data={"csrf_token": t, "decision": "approve"}).status_code == 403
    c.post("/logout", data={"csrf_token": t})
    t = _csrf(c.get("/login").get_data(as_text=True))
    c.post("/login", data={"username": "officer", "password": "Officer@123", "csrf_token": t})
    t = _csrf(c.get("/applications/1").get_data(as_text=True))
    r = c.post("/applications/1/decision", data={"csrf_token": t, "decision": "reject", "remarks": ""}, follow_redirects=True)
    assert "reason" in r.get_data(as_text=True)                                              # remarks required
    r = c.post("/applications/1/decision", data={"csrf_token": t, "decision": "request_documents",
                                                 "remarks": "Need invoices for the 28-Aug RTGS credit"}, follow_redirects=True)
    s = c.get("/api/applications/1/state").get_json()
    assert s["app"]["status"] == "DOCS_REQUESTED" and "invoices" in s["app"]["decision_remarks"]
    log = c.get("/activity").get_data(as_text=True)
    for action in ("LOGIN", "LOGIN_FAILED", "DOCUMENT_UPLOADED", "PIPELINE_STARTED", "AGENT_FINISHED", "A2A_MESSAGE", "CAM_GENERATED", "OFFICER_DECISION"):
        assert action in log, action
    assert c.get("/activity.csv").data.startswith(b"timestamp,user,action")
    assert c.get("/activity?action=OFFICER_DECISION").get_data(as_text=True).count("OFFICER_DECISION") >= 2
    # re-run after documents were requested
    assert c.post("/applications/1/start", data={"csrf_token": t}).status_code == 302
    time.sleep(0.2)
    for _ in range(120):
        if c.get("/api/applications/1/state").get_json()["app"]["status"] == "AWAITING_DECISION": break
        time.sleep(0.25)
    assert db.one("SELECT run_count FROM applications WHERE id=1")["run_count"] == 2


def test_lockout_after_repeated_failures():
    fresh_env()
    from web.app import create_app
    app = create_app(); c = app.test_client()
    t = _csrf(c.get("/login").get_data(as_text=True))
    codes = [c.post("/login", data={"username": "officer", "password": "bad", "csrf_token": t}).status_code for _ in range(7)]
    assert codes[:5] == [401] * 5 and codes[5] == 429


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
