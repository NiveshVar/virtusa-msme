"""Desk view + plain-English summary tests – run with:  python tests/test_desk.py

The summary is hybrid: facts come from the agents, the LLM only rewords them, and Python refuses any answer that
invents a number, uses a decision word, drops a finding, cites an unknown fact or breaks the next steps."""
from __future__ import annotations

import io
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from harness import fresh_env, make_app, run_pipeline  # noqa: E402

SAMPLES = ROOT / "sample_documents"


def _docs(case):
    return [p for p in sorted((SAMPLES / case).iterdir()) if p.is_file()]


def _results(app_id):
    from core import db
    a = db.one("SELECT * FROM applications WHERE id=?", (app_id,))
    outs = {r["agent_key"]: db.loads(r["output_json"]) for r in db.query(
        "SELECT agent_key, output_json FROM agent_runs WHERE application_id=? AND run_no=? AND output_json IS NOT NULL",
        (app_id, a["run_count"])) if r["agent_key"] != "cam_report"}
    return a, outs


def _cam(app_id):
    from core import db
    return db.loads(db.one("SELECT output_json FROM agent_runs WHERE application_id=? AND agent_key='cam_report' "
                           "ORDER BY id DESC LIMIT 1", (app_id,))["output_json"])


class FakeWriter:
    """Stands in for core.llm.extract_json: rewords each fact by copying it (an honest LLM), optionally tampered."""

    def __init__(self, tamper=None, fail=False):
        self.calls, self.tamper, self.fail = [], tamper, fail

    def __call__(self, system, user, schema):
        self.calls.append(user)
        if self.fail:
            from core import llm
            raise llm.LLMError("simulated outage")
        payload = json.loads(user)
        data = {"overview": "Here is what the checks found, in plain words.",
                "points": [{"fact_id": f["id"], "text": f["text"]} for f in payload["facts"]],
                "next_steps": list(payload["next_steps"])}
        if self.tamper:
            self.tamper(data)
        return {"data": data, "model": "fake-writer", "usage": {"input_tokens": 1, "output_tokens": 1}, "request_id": None}


def _with_ai(fake):
    os.environ["UW_AI_SUMMARY"] = "1"
    fresh_env("groq")
    from core import llm
    llm.extract_json = fake


# ---------------------------------------------------------------------------- facts + template
def test_facts_are_attributed_and_ordered_by_severity():
    fresh_env()
    from core import summary
    app_id = make_app(_docs("clean"), declared_monthly_revenue=500_000)
    run_pipeline(app_id)
    a, outs = _results(app_id)
    f = summary.build_facts(a, outs)
    assert f["verdict"]["code"] == "CONDITIONAL_APPROVE" and f["verdict"]["tone"] == "warn"
    sev = [x["severity"] for x in f["facts"]]
    assert sev == sorted(sev, key=summary._RANK.get)                          # serious → concern → good
    top = f["facts"][0]
    assert top["agent"] == "financial_analysis" and "40%" in top["text"]       # the revenue gap leads
    assert any(x["agent"] == "compliance" and x["severity"] == "good" for x in f["facts"])
    assert dict(f["numbers"])["Declared income"] == "₹5,00,000/month"
    s = _cam(app_id)["summary"]
    assert s["source"] == "template" and s["points"][0]["agent_name"] == "Financial analysis"


def test_identity_mismatch_summary_names_no_one():
    fresh_env()
    from core import summary
    app_id = make_app(_docs("g3_nivesh_mismatch"))
    run_pipeline(app_id)
    a, outs = _results(app_id)
    f = summary.build_facts(a, outs)
    assert f["verdict"]["code"] == "IDENTITY_MISMATCH" and f["verdict"]["tone"] == "bad"
    ident = [x for x in f["facts"] if x["agent"] == "compliance" and x["severity"] == "serious"]
    assert len(ident) >= 4
    text = json.dumps(f, ensure_ascii=False)
    for name in ("Nivesh", "NIVESH", "G3", "Rajesh", "Lakshmi"):
        assert name not in text, name                                         # names never enter the summary
    assert [k for k, _ in f["numbers"]] == ["Requested"]                      # no DSCR / loan terms for someone else's papers
    assert not any(x["agent"] == "risk_assessment" for x in f["facts"])


# ---------------------------------------------------------------------------- AI rewording + verification
def _ai_case(tamper=None, fail=False, case="mismatch"):
    fake = FakeWriter(tamper, fail)
    _with_ai(fake)
    try:
        app_id = make_app(_docs(case))
        run_pipeline(app_id)
        return fake, _cam(app_id)["summary"]
    finally:
        os.environ["UW_AI_SUMMARY"] = "0"


def test_honest_ai_wording_is_accepted_and_sees_no_identifiers():
    fake, s = _ai_case()
    assert s["source"] == "ai" and s["model"] == "fake-writer" and s["overview"].startswith("Here is")
    assert len(fake.calls) == 1
    sent = fake.calls[0]
    for secret in ("Rajesh Kumar", "Sri Lakshmi Textiles", "BQRPK4821L", "33BQRPK4821L1ZH", "50100123456789"):
        assert secret not in sent, secret
    assert "Refer to officer" in sent                                        # the label is context only…
    assert {p["agent"] for p in s["points"]} >= {"financial_analysis", "fraud_detection"}


def test_invented_number_is_refused():
    def t(d): d["points"][0]["text"] = "A credit of ₹12,50,000 was moved out of the account."
    _, s = _ai_case(t)
    assert s["source"] == "template" and "not in the findings" in s["note"] and "1250000" in s["note"]


def test_decision_words_are_refused_even_though_the_label_contains_them():
    def t(d): d["overview"] = "Overall the loan can be approved."
    _, s = _ai_case(t, case="clean")                                          # label: "Recommend approval"
    assert s["source"] == "template" and "decision words" in s["note"]


def test_dropped_finding_is_refused():
    def t(d): d["points"] = [p for p in d["points"] if p["fact_id"] != "F1"]
    _, s = _ai_case(t)
    assert s["source"] == "template" and "left out" in s["note"]


def test_unknown_fact_and_changed_steps_are_refused():
    def t1(d): d["points"].append({"fact_id": "F99", "text": "Extra."})
    _, s = _ai_case(t1)
    assert s["source"] == "template" and "does not exist" in s["note"]

    def t2(d): d["next_steps"].append("Also check the owner's house.")
    _, s = _ai_case(t2)
    assert s["source"] == "template" and "one-for-one" in s["note"]


def test_ai_outage_falls_back_to_template():
    _, s = _ai_case(fail=True)
    assert s["source"] == "template" and "unavailable" in s["note"] and s["points"]


def test_summary_is_in_the_cam_pdf_and_email():
    fresh_env()
    from pypdf import PdfReader
    from core import crypto, db
    import config
    app_id = make_app(_docs("clean"), declared_monthly_revenue=500_000)
    run_pipeline(app_id)
    pdf = crypto.read_file(Path(db.one("SELECT report_path FROM applications WHERE id=?", (app_id,))["report_path"]))
    text = " ".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages[:2])
    assert "Summary in plain English" in text and "Financial analysis" in text
    mail = crypto.read_file(next(config.OUTBOX_DIR.glob("*.eml.enc"))).decode("utf-8", "replace")
    assert "In plain English" in mail


# ---------------------------------------------------------------------------- desk view
def _csrf(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _client(user="officer", pw=None):
    from web.app import create_app
    app = create_app(); app.config["TESTING"] = True
    c = app.test_client()
    t = _csrf(c.get("/login").get_data(as_text=True))
    c.post("/login", data={"username": user, "password": pw or ("Officer@123" if user == "officer" else "Analyst@123"), "csrf_token": t})
    return c


def _wait(c, app_id, timeout=240):
    for _ in range(int(timeout / 0.25)):
        st = c.get(f"/api/applications/{app_id}/state").get_json()
        if not st["running"] and st["app"]["status"] != "PROCESSING":
            return st
        time.sleep(0.25)
    raise AssertionError("pipeline did not finish")


def test_desk_upload_and_see_then_officer_decides_in_the_desk():
    fresh_env()
    from core import db
    an = _client("analyst")
    page = an.get("/desk/new").get_data(as_text=True)
    assert "Upload &amp; analyse" in page and 'name="view" value="desk"' in page
    files = [(open(p, "rb"), p.name) for p in _docs("clean")]
    form = {"csrf_token": _csrf(page), "view": "desk", "applicant_name": "Rajesh Kumar", "business_name": "Sri Lakshmi Textiles",
            "business_type": "Textile", "vintage_years": "6", "loan_amount": "1000000", "tenure_months": "60",
            "declared_monthly_revenue": "500000", "existing_emi": "15000", "purpose": "Working capital", "officer_id": "1",
            "documents": files}
    r = an.post("/applications/new", data=form, content_type="multipart/form-data")
    assert r.status_code == 302 and r.headers["Location"].endswith("/desk/1")      # straight to the desk case…
    assert db.one("SELECT run_count FROM applications WHERE id=1")["run_count"] == 1  # …and the analysis already started
    _wait(an, 1)
    html = an.get("/desk/1").get_data(as_text=True)
    assert "Recommend conditional approval" in html and "What the checks found" in html and "Financial analysis" in html
    assert "Your decision" not in html and "will make the decision" in html           # analysts never get decision buttons
    assert "AI Orchestrator" not in html and "A2A" not in html                        # no technical detail in the desk view

    of = _client("officer")
    home = of.get("/desk").get_data(as_text=True)
    assert "Waiting for your decision" in home and "/desk/1" in home
    html = of.get("/desk/1").get_data(as_text=True)
    assert "Your decision" in html and "Before you decide" in html
    r = of.post("/applications/1/decision", data={"csrf_token": _csrf(html), "view": "desk", "decision": "approve", "remarks": ""})
    assert r.headers["Location"].endswith("/desk/1")
    assert "Approved by Credit Officer" in of.get("/desk/1").get_data(as_text=True)
    assert of.get("/applications/1").status_code == 200                              # the workbench is unchanged


def test_desk_blocks_approval_on_identity_mismatch_and_respects_branches():
    fresh_env()
    from werkzeug.security import generate_password_hash
    from core import db
    app_id = make_app(_docs("g3_nivesh_mismatch"))
    run_pipeline(app_id)
    of = _client("officer")
    html = of.get(f"/desk/{app_id}").get_data(as_text=True)
    assert "Identity mismatch" in html and "Approval is blocked" in html
    assert 'name="decision" value="approve"' not in html
    db.execute("INSERT INTO users(username,full_name,email,role,branch,password_hash,created_at) VALUES(?,?,?,?,?,?,?)",
               ("far", "Far Officer", "far@bank.test", "officer", "NORTH", generate_password_hash("Far@Pass12345"), db.now()))
    other = _client("far", "Far@Pass12345")
    assert other.get(f"/desk/{app_id}").status_code == 404
    assert "/desk/" + str(app_id) not in other.get("/desk").get_data(as_text=True)


def test_case_analysed_before_summaries_still_gets_one():
    fresh_env()
    from core import db
    app_id = make_app(_docs("clean"))
    run_pipeline(app_id)
    row = db.one("SELECT id, output_json FROM agent_runs WHERE application_id=? AND agent_key='cam_report'", (app_id,))
    cam = db.loads(row["output_json"]); cam.pop("summary")
    db.execute("UPDATE agent_runs SET output_json=? WHERE id=?", (db.seal(cam), row["id"]))
    html = _client("officer").get(f"/desk/{app_id}").get_data(as_text=True)
    assert "What the checks found" in html and cam["recommendation"]["label"] in html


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
