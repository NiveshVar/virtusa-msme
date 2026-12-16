"""Tests for the hybrid extraction: parsers first → masked LLM fallback → Python validation → human review.

Run with:  python tests/test_ai_fallback.py      (or: python -m pytest -q tests)
No test talks to a real LLM: they use a fake gateway, or the real Anthropic SDK pointed at a local mock server."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ROOT, fresh_env, make_app, run_pipeline  # noqa: E402

SAMPLES = ROOT / "sample_documents"
STATEMENT_TXT = SAMPLES / "mismatch" / "alt_formats" / "bank_statement.txt"
SECRETS = {"pan": "BQRPK4821L", "phone": "9876543210", "email": "rajesh.kumar@example.com", "account": "50100123456789"}
TXN_LINE = re.compile(r"^Entry: (\d{2}-\d{2}-\d{4})  (.*?)  ([\d,]+\.\d{2})  ([\d,]+\.\d{2})\s*$")


def unknown_layout_statement() -> Path:
    """The sample statement re-laid-out so the rule-based parser reads 0 rows, plus extra identifiers."""
    out = []
    for line in STATEMENT_TXT.read_text().splitlines():
        if re.match(r"^\d{2}-\d{2}-\d{4}  ", line):
            line = "Entry: " + line
        out.append(line)
        if line.startswith("Account Number"):
            out += [f"Customer PAN: {SECRETS['pan']}", f"Registered mobile: {SECRETS['phone']}", f"Email: {SECRETS['email']}"]
    p = Path(tempfile.mkdtemp()) / "statement_new_layout.txt"
    p.write_text("\n".join(out))
    return p


class FakeLLM:
    """Stands in for core.llm.extract_json: copies values from the (masked) text it receives, like a good LLM."""

    def __init__(self, tamper=None):
        self.calls: list[str] = []
        self.tamper = tamper

    def __call__(self, system, user, schema):
        self.calls.append(user)
        doc = user.split("<document>", 1)[1].split("</document>", 1)[0]
        rows = [{"date": m.group(1), "description": m.group(2), "amount": m.group(3), "balance": m.group(4), "direction": "unknown"}
                for m in (TXN_LINE.match(l) for l in doc.splitlines()) if m]
        opening = re.search(r"Opening Balance: ([\d,]+\.\d{2})", doc)
        holder = re.search(r"Account Name: (.*)", doc)
        data = {"doc_type": "bank_statement",
                "bank_statement": {"account_holder": holder.group(1).strip() if holder else "", "bank_name": "HDFC BANK LTD",
                                   "opening_balance": opening.group(1) if opening else "", "closing_balance": "",
                                   "period_from": "", "period_to": "", "transactions": rows},
                "gst_return": {"gstin": "", "legal_name": "", "trade_name": "", "total_taxable_value": "", "total_tax_paid": "", "monthly": []},
                "itr": {k: "" for k in ("pan", "name", "assessment_year", "turnover", "gross_total_income", "total_income",
                                        "net_profit", "tax_paid", "acknowledgement_no")}}
        if self.tamper:
            self.tamper(data)
        return {"data": data, "model": "fake-model", "usage": {"input_tokens": 1, "output_tokens": 1}, "request_id": None}


def _install(fake):
    from core import llm
    llm.extract_json = fake


def _doc(out, name):
    return next(d for d in out["document_intelligence"]["documents"] if d["name"] == name)


# ---------------------------------------------------------------------------- privacy
def test_privacy_masking_hides_identifiers_and_restores_pseudonyms():
    fresh_env()
    from core import privacy
    from core.validators import make_aadhaar, make_gstin
    aadhaar, gstin = make_aadhaar("23456789012"), make_gstin("33", SECRETS["pan"])
    text = (f"Account Name: SRI LAKSHMI TEXTILES\nProprietor: Rajesh  Kumar\nPAN {SECRETS['pan']} GSTIN {gstin}\n"
            f"Aadhaar {aadhaar[:4]} {aadhaar[4:8]} {aadhaar[8:]}\nDOB: 12-03-1980\nMobile +91 {SECRETS['phone']}\n"
            f"Mail {SECRETS['email']} UPI rajesh@okhdfc\nA/c {SECRETS['account']}\n01-04-2026 NEFT-CR 1,23,456.00 8,00,000.00")
    m = privacy.mask(text, {"APPLICANT_NAME": "Rajesh Kumar", "BUSINESS_NAME": "Sri Lakshmi Textiles"})
    for secret in (SECRETS["pan"], gstin, aadhaar, "12-03-1980", SECRETS["phone"], SECRETS["email"], "rajesh@okhdfc",
                   SECRETS["account"], "LAKSHMI", "Rajesh"):
        assert secret not in m.text, secret
    assert "1,23,456.00" in m.text and "8,00,000.00" in m.text and "01-04-2026" in m.text    # values needed for extraction stay
    assert "XXXX XXXX " + aadhaar[-4:] in m.text and "XXXX6789" in m.text
    assert privacy.residual_findings(m.text) == []
    restored = m.unmask({"holder": "[BUSINESS_NAME]", "ids": ["[PAN_1]", "[GSTIN_1]"]})
    assert restored == {"holder": "SRI LAKSHMI TEXTILES", "ids": [SECRETS["pan"], gstin]}
    assert m.counts["PAN"] == 1 and m.counts["GSTIN"] == 1 and m.counts["name"] == 2


# ---------------------------------------------------------------------------- hybrid flow
def test_without_llm_unreadable_document_goes_to_human_review():
    fresh_env("none")
    stmt = unknown_layout_statement()
    r = run_pipeline(make_app([stmt, SAMPLES / "mismatch" / "gst_return.docx"]))
    out = r["out"]
    d = _doc(out, stmt.name)
    assert d["type"] == "bank_statement" and d["extraction"] == "none" and d["review"]["required"]
    assert any("switched off" in x for x in d["review"]["reasons"])
    assert out["document_intelligence"]["consolidated"]["bank"]["available"] is False     # unverified data is not used
    assert out["financial_analysis"]["available"] is False
    assert any(c["item"].startswith("Needs human verification") for c in out["compliance"]["checklist"])
    assert out["loan_structuring"]["recommendation"] == "REQUEST_DOCUMENTS"
    assert r["app"]["status"] == "AWAITING_DECISION"
    from core import db
    assert db.one("SELECT 1 FROM activity_log WHERE action='DOCUMENT_NEEDS_REVIEW'")
    assert not db.query("SELECT 1 FROM llm_extractions")


def test_llm_answer_accepted_only_after_validation_and_never_sees_identifiers():
    fresh_env("anthropic")
    fake = FakeLLM()
    _install(fake)
    stmt = unknown_layout_statement()
    app_id = make_app([stmt, SAMPLES / "mismatch" / "gst_return.docx"])
    r = run_pipeline(app_id)
    out = r["out"]
    assert len(fake.calls) == 1
    sent = fake.calls[0]
    for secret in SECRETS.values():
        assert secret not in sent, f"{secret} leaked to the LLM"
    assert "sri lakshmi textiles" not in sent.lower() and "[BUSINESS_NAME]" in sent and "[PAN_1]" in sent
    d = _doc(out, stmt.name)
    assert d["extraction"] == "ai_assisted" and not d["review"]["required"] and d["llm"]["accepted"]
    bank = out["document_intelligence"]["consolidated"]["bank"]
    assert bank["transaction_count"] == 86 and bank["integrity"]["ok"]
    assert bank["account_holder"] == "Sri Lakshmi Textiles"                                  # pseudonym restored locally
    assert round(sum(t["amount"] for t in bank["transactions"] if t["direction"] == "credit")) == 2_585_600
    assert out["financial_analysis"]["available"] and out["financial_analysis"]["mismatch"]  # agents work on it as usual
    assert any(c["item"].startswith("AI-assisted extraction") for c in out["compliance"]["checklist"])
    from core import db
    assert db.one("SELECT 1 FROM activity_log WHERE action='LLM_EXTRACTION_ACCEPTED'")
    rows = db.query("SELECT * FROM llm_extractions")
    assert len(rows) == 1 and rows[0]["status"] == "ok" and SECRETS["pan"] not in rows[0]["response_json"]
    # a re-run reuses the stored answer instead of paying for a second call
    run_pipeline(app_id)
    assert len(fake.calls) == 1
    last = db.loads(db.one("SELECT output_json FROM agent_runs WHERE agent_key='document_intelligence' ORDER BY id DESC LIMIT 1")["output_json"])
    assert _doc({"document_intelligence": last},
                stmt.name)["llm"]["cached"]


def _expect_rejected(tamper, phrase):
    fresh_env("anthropic")
    _install(FakeLLM(tamper=tamper))
    stmt = unknown_layout_statement()
    out = run_pipeline(make_app([stmt]))["out"]
    d = _doc(out, stmt.name)
    assert d["extraction"] == "none" and d["review"]["required"], d
    assert any(phrase in x for x in d["review"]["reasons"]), d["review"]["reasons"]
    assert out["document_intelligence"]["consolidated"]["bank"]["available"] is False
    from core import db
    assert db.one("SELECT 1 FROM activity_log WHERE action='LLM_EXTRACTION_REJECTED'")


def test_llm_hallucinated_amount_is_rejected():
    def tamper(data):
        data["bank_statement"]["transactions"][1]["amount"] = "46,990.00"                 # not in the document
    _expect_rejected(tamper, "does not appear in the document")


def test_llm_dropped_row_fails_running_balance_check():
    def tamper(data):
        del data["bank_statement"]["transactions"][5]                                      # values real, arithmetic broken
    _expect_rejected(tamper, "do not reconcile with the running balance")


def test_llm_identity_claim_is_never_accepted():
    def tamper(data):
        data["doc_type"] = "kyc"
    _expect_rejected(tamper, "conflicting views")


def test_tampered_statement_and_kyc_are_never_sent_to_llm():
    fresh_env("anthropic")
    fake = FakeLLM()
    _install(fake)
    lines = STATEMENT_TXT.read_text().splitlines()
    lines = [l.replace("800,000.00", "850,000.00") if "RTGS-CR-PRIME" in l else l for l in lines]
    tmp = Path(tempfile.mkdtemp())
    edited = tmp / "edited_statement.txt"; edited.write_text("\n".join(lines))
    kyc = tmp / "kyc_scan_note.txt"
    kyc.write_text("GOVERNMENT OF INDIA\nAadhaar enrolment - KYC identity proof\nDate of birth: (illegible)\nPhotograph attached\n")
    out = run_pipeline(make_app([edited, kyc]))["out"]
    assert fake.calls == []
    assert not out["document_intelligence"]["consolidated"]["bank"]["integrity"]["ok"]         # tamper signal preserved
    k = _doc(out, kyc.name)
    assert k["type"] == "kyc" and k["review"]["required"] and any("never sent to the AI" in x for x in k["review"]["reasons"])


# ---------------------------------------------------------------------------- real SDK, local mock server
class _Mock(BaseHTTPRequestHandler):
    requests: list = []
    mode = "ok"

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        _Mock.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
        if _Mock.mode == "auth":
            payload = json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}).encode()
            self.send_response(401); self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        stop = "refusal" if _Mock.mode == "refusal" else "end_turn"
        answer = json.dumps({"doc_type": "other"})
        events = [
            ("message_start", {"type": "message_start", "message": {"id": "msg_test", "type": "message", "role": "assistant",
                                                                    "model": body["model"], "content": [], "stop_reason": None,
                                                                    "stop_sequence": None, "usage": {"input_tokens": 12, "output_tokens": 1}}}),
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": answer}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 9}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        raw = "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in events).encode()
        self.send_response(200); self.send_header("content-type", "text/event-stream"); self.send_header("content-length", str(len(raw)))
        self.end_headers(); self.wfile.write(raw)


def test_gateway_request_shape_with_real_sdk():
    try:
        import anthropic  # noqa: F401
    except ImportError:
        print("  (skipped: anthropic not installed)"); return
    srv = HTTPServer(("127.0.0.1", 0), _Mock)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ.update(ANTHROPIC_BASE_URL=f"http://127.0.0.1:{srv.server_port}", ANTHROPIC_API_KEY="test-key")
    try:
        fresh_env("anthropic")
        from agents.llm_fallback import SCHEMA, SYSTEM_PROMPT
        from core import llm
        _Mock.requests.clear(); _Mock.mode = "ok"
        res = llm.extract_json(SYSTEM_PROMPT, "<document>masked text</document>", SCHEMA)
        assert res["data"] == {"doc_type": "other"} and res["model"] == "claude-haiku-5-5" and res["usage"]["output_tokens"] == 9
        req = _Mock.requests[0]
        b, h = req["body"], {k.lower(): v for k, v in req["headers"].items()}
        assert req["path"].startswith("/v1/messages")
        assert b["model"] == "claude-haiku-5-5" and b["stream"] is True and b["fallbacks"] == "default"
        assert b["output_config"]["format"]["type"] == "json_schema" and b["output_config"]["effort"] == "medium"
        assert b["output_config"]["format"]["schema"]["additionalProperties"] is False
        assert "server-side-fallback-2026-07-01" in h["anthropic-beta"]
        assert h.get("x-api-key") == "test-key" or h.get("authorization") == "Bearer test-key"     # the one configured key is used
        assert "temperature" not in b and "thinking" not in b
        _Mock.mode = "refusal"
        try:
            llm.extract_json(SYSTEM_PROMPT, "x", SCHEMA); raise AssertionError("refusal must raise")
        except llm.LLMError as e:
            assert "declined" in str(e) and not isinstance(e, llm.LLMUnavailable)
        _Mock.mode = "auth"
        try:
            llm.extract_json(SYSTEM_PROMPT, "x", SCHEMA); raise AssertionError("401 must raise")
        except llm.LLMUnavailable as e:
            assert "API key" in str(e)
    finally:
        for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY"):
            os.environ.pop(k, None)
        srv.shutdown()


class _XaiMock(BaseHTTPRequestHandler):
    requests: list = []
    mode = "ok"

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        _XaiMock.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
        if _XaiMock.mode == "auth":
            code, payload = 401, {"error": "Incorrect API key provided"}
        else:
            status = "incomplete" if _XaiMock.mode == "incomplete" else "completed"
            code, payload = 200, {"id": "resp_test", "object": "response", "model": body["model"], "status": status,
                                  "output": [{"type": "reasoning", "summary": []},
                                             {"type": "message", "role": "assistant", "status": "completed",
                                              "content": [{"type": "output_text", "text": json.dumps({"doc_type": "other"}), "annotations": []}]}],
                                  "usage": {"input_tokens": 20, "output_tokens": 7, "total_tokens": 27}}
        raw = json.dumps(payload).encode()
        self.send_response(code); self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(raw)))
        self.end_headers(); self.wfile.write(raw)


def test_grok_gateway_request_shape():
    srv = HTTPServer(("127.0.0.1", 0), _XaiMock)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ.update(XAI_BASE_URL=f"http://127.0.0.1:{srv.server_port}/v1", XAI_API_KEY="xai-test-key")
    try:
        fresh_env("xai")
        from agents.llm_fallback import SCHEMA, SYSTEM_PROMPT
        from core import llm
        _XaiMock.requests.clear(); _XaiMock.mode = "ok"
        res = llm.extract_json(SYSTEM_PROMPT, "<document>masked text</document>", SCHEMA)
        assert res["data"] == {"doc_type": "other"} and res["model"] == "grok-4.3" and res["usage"]["output_tokens"] == 7
        req = _XaiMock.requests[0]
        b = req["body"]
        assert req["path"] == "/v1/responses" and req["headers"]["authorization"] == "Bearer xai-test-key"
        assert b["model"] == "grok-4.3" and b["store"] is False
        assert [m["role"] for m in b["input"]] == ["system", "user"]
        fmt = b["text"]["format"]
        assert fmt["type"] == "json_schema" and fmt["strict"] is True and fmt["schema"] == SCHEMA
        _XaiMock.mode = "incomplete"
        try:
            llm.extract_json(SYSTEM_PROMPT, "x", SCHEMA); raise AssertionError("incomplete must raise")
        except llm.LLMError as e:
            assert "not completed" in str(e)
        _XaiMock.mode = "auth"
        try:
            llm.extract_json(SYSTEM_PROMPT, "x", SCHEMA); raise AssertionError("401 must raise")
        except llm.LLMUnavailable as e:
            assert "API key" in str(e)
        os.environ.pop("XAI_API_KEY")
        fresh_env("xai")
        from core import llm as llm2
        try:
            llm2.extract_json(SYSTEM_PROMPT, "x", SCHEMA); raise AssertionError("missing key must raise")
        except llm2.LLMUnavailable as e:
            assert "XAI_API_KEY" in str(e)
    finally:
        for k in ("XAI_BASE_URL", "XAI_API_KEY"):
            os.environ.pop(k, None)
        srv.shutdown()


class _GroqMock(BaseHTTPRequestHandler):
    requests: list = []
    mode = "ok"

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        _GroqMock.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
        if _GroqMock.mode == "auth":
            code, payload = 401, {"error": {"message": "Invalid API Key", "type": "invalid_request_error"}}
        else:
            finish = "length" if _GroqMock.mode == "length" else "stop"
            code, payload = 200, {"id": "chatcmpl-test", "object": "chat.completion", "model": body["model"],
                                  "choices": [{"index": 0, "finish_reason": finish,
                                               "message": {"role": "assistant", "content": json.dumps({"doc_type": "other"})}}],
                                  "usage": {"prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35}}
        raw = json.dumps(payload).encode()
        self.send_response(code); self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(raw)))
        self.end_headers(); self.wfile.write(raw)


def test_groq_gateway_request_shape():
    srv = HTTPServer(("127.0.0.1", 0), _GroqMock)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    saved = os.environ.get("GROQ_API_KEY")
    os.environ.update(GROQ_BASE_URL=f"http://127.0.0.1:{srv.server_port}/openai/v1", GROQ_API_KEY="gsk-test-key")
    try:
        fresh_env("groq")
        from agents.llm_fallback import SCHEMA, SYSTEM_PROMPT
        from core import llm
        _GroqMock.requests.clear(); _GroqMock.mode = "ok"
        res = llm.extract_json(SYSTEM_PROMPT, "<document>masked text</document>", SCHEMA)
        assert res["data"] == {"doc_type": "other"} and res["model"] == "openai/gpt-oss-120b"
        assert res["usage"] == {"input_tokens": 30, "output_tokens": 5}
        req = _GroqMock.requests[0]
        b, h = req["body"], req["headers"]
        assert req["path"] == "/openai/v1/chat/completions" and h["authorization"] == "Bearer gsk-test-key"
        assert not h["user-agent"].startswith("Python-urllib")                  # Cloudflare blocks the default UA
        assert [m["role"] for m in b["messages"]] == ["system", "user"] and b["max_completion_tokens"] == 9000 and b["reasoning_effort"] == "low"
        rf = b["response_format"]
        assert rf["type"] == "json_schema" and rf["json_schema"]["strict"] is True and rf["json_schema"]["schema"] == SCHEMA
        _GroqMock.mode = "length"
        try:
            llm.extract_json(SYSTEM_PROMPT, "x", SCHEMA); raise AssertionError("truncated answer must raise")
        except llm.LLMError as e:
            assert "not truncated" in str(e)
        _GroqMock.mode = "auth"
        try:
            llm.extract_json(SYSTEM_PROMPT, "x", SCHEMA); raise AssertionError("401 must raise")
        except llm.LLMUnavailable as e:
            assert "API key" in str(e)
    finally:
        os.environ.pop("GROQ_BASE_URL", None)
        if saved is None:
            os.environ.pop("GROQ_API_KEY", None)
        else:
            os.environ["GROQ_API_KEY"] = saved
        srv.shutdown()


def test_grok_end_to_end_through_pipeline():
    """Same hybrid flow with the Grok provider: masked text in, validated values out."""
    fresh_env("xai")
    fake = FakeLLM()
    _install(fake)
    stmt = unknown_layout_statement()
    out = run_pipeline(make_app([stmt]))["out"]
    d = _doc(out, stmt.name)
    assert d["extraction"] == "ai_assisted" and d["llm"]["provider"] == "xai" and d["llm"]["model"] == "fake-model"
    assert SECRETS["pan"] not in fake.calls[0]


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
