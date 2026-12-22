"""AI Orchestrator – the central coordinator.

* builds the task plan and assigns work to the six specialist agents
* is the ONLY router for Agent-to-Agent (A2A) traffic: agents never talk to each other directly;
  they return `requests`, the Orchestrator forwards them and carries the answers / evidence on
* runs independent agents in parallel (Financial ‖ Compliance), dependent ones in order
* consolidates all findings into the CAM, e-mails it to the officer and hands the case to a human

A2A channels (shown in the UI with different line styles):
    task_request – "please do this"            response – "here is the result"
    evidence     – shared findings / updated data
"""
from __future__ import annotations

import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

import config
from agents.base import AgentContext, AgentResult
from agents.compliance_agent import ComplianceAgent
from agents.document_intelligence_agent import DocumentIntelligenceAgent
from agents.financial_analysis_agent import FinancialAnalysisAgent
from agents.fraud_detection_agent import FraudDetectionAgent
from agents.loan_structuring_agent import LABELS, LoanStructuringAgent
from agents.risk_assessment_agent import RiskAssessmentAgent
from core import activity_log, cam_report, crypto, db, mailer, summary
from core.utils import inr

AGENTS = {a.key: a() for a in (DocumentIntelligenceAgent, FinancialAnalysisAgent, FraudDetectionAgent,
                               RiskAssessmentAgent, ComplianceAgent, LoanStructuringAgent)}
AGENT_ORDER = list(AGENTS)
_LOCKS: dict[int, threading.Lock] = {}
_RUNNING: set[int] = set()
_GUARD = threading.Lock()


def is_running(app_id: int) -> bool:
    return app_id in _RUNNING


class Run:
    """State for one underwriting run of one application."""

    def __init__(self, app_id: int, run_no: int, user: str, delay: float):
        self.app_id, self.run_no, self.user, self.delay = app_id, run_no, user, delay
        self.results: dict[str, dict] = {}
        self.evidence: list[dict] = []
        self.seq = 0
        self.lock = threading.Lock()
        self.run_ids: dict[str, int] = {}

    # ---- persistence helpers ----
    def trace(self, agent_key: str, message: str) -> None:
        db.execute("INSERT INTO agent_trace(application_id,run_no,agent_key,ts,message) VALUES(?,?,?,?,?)",
                   (self.app_id, self.run_no, agent_key, db.now(), crypto.seal_text(message[:600])))

    def a2a(self, sender: str, receiver: str, channel: str, subject: str, payload: dict | None = None) -> None:
        with self.lock:
            self.seq += 1
            seq = self.seq
        db.execute("INSERT INTO a2a_messages(application_id,run_no,seq,ts,sender,receiver,channel,subject,payload_json) VALUES(?,?,?,?,?,?,?,?,?)",
                   (self.app_id, self.run_no, seq, db.now(), sender, receiver, channel, subject, db.seal(payload or {})))
        activity_log.log("A2A_MESSAGE", self.user, self.app_id, f"{sender} → {receiver} [{channel}] {subject}")

    def set_status(self, key: str, status: str, phase: str | None = None, summary: str | None = None,
                   output: dict | None = None, error: str | None = None, started: bool = False, finished: bool = False) -> None:
        rid = self.run_ids.get(key)
        if rid is None:
            rid = db.execute("INSERT INTO agent_runs(application_id,run_no,agent_key,status) VALUES(?,?,?,?)",
                             (self.app_id, self.run_no, key, status))
            self.run_ids[key] = rid
        sets, params = ["status=?"], [status]
        if phase is not None: sets.append("phase=?"); params.append(phase)
        if summary is not None: sets.append("summary=?"); params.append(summary)
        if output is not None: sets.append("output_json=?"); params.append(db.seal(output))
        if error is not None: sets.append("error=?"); params.append(error)
        if started: sets.append("started_at=?"); params.append(db.now())
        if finished: sets.append("finished_at=?"); params.append(db.now())
        db.execute(f"UPDATE agent_runs SET {', '.join(sets)} WHERE id=?", (*params, rid))

    def pause(self):
        if self.delay:
            time.sleep(self.delay)


def _load_app(app_id: int) -> dict:
    return db.one("SELECT * FROM applications WHERE id=?", (app_id,))


def _ctx(run: Run, key: str) -> AgentContext:
    app = _load_app(run.app_id)
    docs = db.query("SELECT * FROM documents WHERE application_id=? ORDER BY id", (run.app_id,))
    return AgentContext(app, docs, dict(run.results), config.POLICY, lambda m, k=key: run.trace(k, m))


def _execute(run: Run, key: str, phase: str, **kwargs) -> AgentResult:
    """Run one agent with status tracking and failure isolation: a crashing agent degrades the case,
    it does not kill the pipeline."""
    agent = AGENTS[key]
    run.set_status(key, "running", phase=phase, started=True)
    run.trace(key, f"Started – {phase}")
    activity_log.log("AGENT_STARTED", run.user, run.app_id, f"{agent.name}: {phase}")
    run.pause()
    try:
        res = agent.run(_ctx(run, key), **kwargs)
        out = res.data
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc(limit=4)
        run.trace(key, f"ERROR: {e}")
        run.set_status(key, "error", summary=f"Failed: {e}", output={"available": False, "error": str(e)}, error=tb, finished=True)
        activity_log.log("AGENT_ERROR", run.user, run.app_id, f"{agent.name}: {e}")
        return AgentResult(data={"available": False, "error": str(e)}, summary=f"Failed: {e}", status="error")
    run.results[key] = out
    run.evidence += res.evidence
    state = {"ok": "done", "degraded": "done_with_warnings", "insufficient_data": "insufficient_data"}.get(res.status, "done")
    run.set_status(key, state, phase=phase, summary=res.summary, output=out, finished=True)
    run.trace(key, f"Finished – {res.summary}")
    activity_log.log("AGENT_FINISHED", run.user, run.app_id, f"{agent.name}: {res.summary}")
    run.pause()
    return res


def _log_extraction_audit(run: Run, doc_out: dict) -> None:
    """Audit trail for the hybrid extraction: every AI call and every document left for a human.
    Only metadata is logged (model, sizes, masking counts, reasons) – never document content."""
    for d in doc_out.get("documents", []):
        info = d.get("llm") or {}
        if info.get("attempted"):
            action = "LLM_EXTRACTION_ACCEPTED" if info.get("accepted") else "LLM_EXTRACTION_REJECTED"
            detail = (f"{d['name']}: {info.get('model')} · {info.get('input_chars', 0):,} masked chars · masked {info.get('masked_summary')}"
                      + (" · cached answer" if info.get("cached") else ""))
            if not info.get("accepted") and info.get("reasons"):
                detail += " · " + info["reasons"][0]
            activity_log.log(action, run.user, run.app_id, detail)
        if (d.get("review") or {}).get("required"):
            activity_log.log("DOCUMENT_NEEDS_REVIEW", run.user, run.app_id, f"{d['name']}: " + "; ".join(d["review"]["reasons"]))


def start(app_id: int, user: str, delay: float | None = None, wait: bool = False) -> bool:
    """Kick off underwriting in a background thread. Returns False if already running."""
    with _GUARD:
        if app_id in _RUNNING:
            return False
        _RUNNING.add(app_id)
    app = _load_app(app_id)
    run_no = app["run_count"] + 1
    db.execute("UPDATE applications SET run_count=?, status='PROCESSING', updated_at=?, report_path=NULL, email_status=NULL, "
               "email_detail=NULL, ai_recommendation=NULL WHERE id=?", (run_no, db.now(), app_id))
    run = Run(app_id, run_no, user, config.STEP_DELAY if delay is None else delay)
    t = threading.Thread(target=_pipeline, args=(run,), daemon=True, name=f"uw-{app['ref']}")
    t.start()
    if wait:
        t.join()
    return True


def _pipeline(run: Run) -> None:
    app_id = run.app_id
    try:
        app = _load_app(app_id)
        activity_log.log("PIPELINE_STARTED", run.user, app_id, f"Underwriting run #{run.run_no} for {app['ref']}")
        for k in AGENT_ORDER:
            run.set_status(k, "queued")
        run.set_status("orchestrator", "running", phase="Planning and assigning tasks", started=True)
        run.trace("orchestrator", "Plan: Document Intelligence → (Financial ‖ Compliance) → Fraud on request → Risk recalculation → Loan Structuring → CAM")
        run.pause()

        # 1 ─ documents
        run.a2a("orchestrator", "document_intelligence", "task_request", "Read, classify and extract all submitted documents")
        res = _execute(run, "document_intelligence", "Reading documents")
        run.a2a("document_intelligence", "orchestrator", "response", res.summary)
        _log_extraction_audit(run, res.data or {})

        # 2 ─ financial ‖ compliance (independent)
        run.a2a("orchestrator", "financial_analysis", "task_request", "Analyse revenue, expenses and consistency", {"inputs": "bank, GST, ITR, application"})
        run.a2a("orchestrator", "compliance", "task_request", "Verify KYC, GST, ITR and policy", {"inputs": "all documents"})
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_fin = pool.submit(_execute, run, "financial_analysis", "Analysing financials")
            f_comp = pool.submit(_execute, run, "compliance", "Verifying documents and policy")
            fin_res, comp_res = f_fin.result(), f_comp.result()
        run.a2a("financial_analysis", "orchestrator", "response", fin_res.summary)
        run.a2a("compliance", "orchestrator", "response", comp_res.summary)

        # 3 ─ preliminary risk (bank figures as presented)
        run.a2a("orchestrator", "risk_assessment", "task_request", "Preliminary repayment-capacity assessment", {"basis": "financial summary"})
        risk_pre = _execute(run, "risk_assessment", "Preliminary assessment")
        run.a2a("risk_assessment", "orchestrator", "response", risk_pre.summary)
        previous = (risk_pre.data or {}).get("current")

        # 4 ─ A2A: forward the Financial agent's requests, collect answers
        fraud_data = None
        for req in fin_res.requests:
            run.a2a("financial_analysis", "orchestrator", "task_request", f"Request to {req['to']}: {req['subject']}", req["payload"])
            run.a2a("orchestrator", req["to"], "task_request", req["subject"], req["payload"])
            fr = _execute(run, req["to"], "Targeted investigation", request=req)
            fraud_data = fr.data
            run.a2a(req["to"], "orchestrator", "response", fr.summary)
            run.a2a("orchestrator", "financial_analysis", "response", "Investigation findings returned: " + fr.summary)
        if fraud_data is None:  # no request raised → routine screening still happens
            run.a2a("orchestrator", "fraud_detection", "task_request", "Routine transaction screening")
            fr = _execute(run, "fraud_detection", "Routine screening")
            fraud_data = fr.data
            run.a2a("fraud_detection", "orchestrator", "response", fr.summary)

        # 5 ─ A2A: evidence → Risk agent → recalculation
        if fraud_data and fraud_data.get("available"):
            run.a2a("orchestrator", "risk_assessment", "evidence", "Updated evidence from fraud screening – recalculate repayment risk",
                    {"flagged": fraud_data["counts"], "amount_under_review": fraud_data["amount_under_review"]})
            risk_fin = _execute(run, "risk_assessment", "Recalculating with evidence", fraud=fraud_data, previous=previous)
        else:
            risk_fin = risk_pre
        run.a2a("risk_assessment", "orchestrator", "response", risk_fin.summary)

        # 6 ─ loan structuring
        run.a2a("orchestrator", "loan_structuring", "task_request", "Structure the loan from risk, fraud and compliance findings")
        loan_res = _execute(run, "loan_structuring", "Structuring the loan")
        run.a2a("loan_structuring", "orchestrator", "response", loan_res.summary)

        # 7 ─ consolidate → CAM → officer
        run.set_status("orchestrator", "running", phase="Consolidating findings into the CAM report")
        run.trace("orchestrator", "All agent findings received – consolidating")
        run.pause()
        app = _load_app(app_id)
        officer = db.one("SELECT * FROM users WHERE id=?", (app["officer_id"],))
        docs = db.query("SELECT * FROM documents WHERE application_id=?", (app_id,))
        cam = cam_report.build_cam(app, run.results, officer, docs, run.evidence)
        run.set_status("orchestrator", "running", phase="Writing the plain-English summary")
        cam["summary"] = summary.build(app, run.results)
        s = cam["summary"]
        run.trace("orchestrator", "Plain-English summary: " + (f"worded by AI ({s['model']}), every number and finding verified"
                                                             if s["source"] == "ai" else (s.get("note") or "generated from the agents' findings")))
        activity_log.log("SUMMARY_GENERATED", run.user, app_id,
                         f"{'AI-worded, verified' if s['source'] == 'ai' else 'template'}; {len(s['points'])} point(s)"
                         + (f"; {s['note']}" if s.get("note") and s["source"] != "ai" and "off" not in s["note"] else ""))
        pdf_path = config.REPORT_DIR / f"{app['ref']}_run{run.run_no}_CAM.pdf.enc"     # encrypted at rest
        cam_report.render_pdf(cam, pdf_path)
        rec = (run.results.get("loan_structuring") or {}).get("recommendation")
        db.execute("UPDATE applications SET report_path=?, ai_recommendation=?, status='AWAITING_DECISION', updated_at=? WHERE id=?",
                   (str(pdf_path), rec, db.now(), app_id))
        db.execute("INSERT INTO agent_runs(application_id,run_no,agent_key,phase,status,finished_at,summary,output_json) VALUES(?,?,?,?,?,?,?,?)",
                   (app_id, run.run_no, "cam_report", "CAM", "done", db.now(), f"CAM generated: {pdf_path.name}", db.seal(cam)))
        activity_log.log("CAM_GENERATED", run.user, app_id, f"{pdf_path.name}; AI recommendation: {LABELS.get(rec, rec)}")
        run.a2a("orchestrator", "officer", "evidence", "CAM report and supporting evidence delivered for human decision", {"report": pdf_path.name})

        # 8 ─ e-mail the officer
        text, html = cam_report.email_bodies(app, cam, f"{config.BASE_URL}/applications/{app_id}")
        subject = f"[CAM] {app['ref']} · {app['business_name']} · {LABELS.get(rec, 'review required')}"
        mail = mailer.send(officer["email"], subject, text, html, pdf_path, f"{app['ref']}_run{run.run_no}")
        db.execute("UPDATE applications SET email_status=?, email_detail=? WHERE id=?", (mail["status"], mail["detail"], app_id))
        activity_log.log({"sent": "EMAIL_SENT", "queued_outbox": "EMAIL_QUEUED_OUTBOX", "failed": "EMAIL_FAILED"}[mail["status"]],
                         run.user, app_id, f"To {officer['email']}: {mail['detail']}")
        run.trace("orchestrator", f"Report e-mail: {mail['status']}")
        run.set_status("orchestrator", "done", phase="Awaiting human decision",
                       summary=f"Case consolidated · {LABELS.get(rec, rec)} · awaiting human officer", finished=True)
        activity_log.log("PIPELINE_FINISHED", run.user, app_id, f"Run #{run.run_no} complete; awaiting officer decision")
    except Exception as e:  # noqa: BLE001
        activity_log.log("PIPELINE_ERROR", run.user, app_id, f"{e}\n{traceback.format_exc(limit=5)}")
        db.execute("UPDATE applications SET status='ERROR', updated_at=? WHERE id=?", (db.now(), app_id))
        try:
            run.set_status("orchestrator", "error", summary=f"Pipeline failed: {e}", error=traceback.format_exc(), finished=True)
        except Exception:
            pass
    finally:
        with _GUARD:
            _RUNNING.discard(app_id)


def resend_email(app_id: int, user: str) -> dict:
    app = _load_app(app_id)
    if not app or not app.get("report_path"):
        return {"status": "failed", "detail": "No CAM report has been generated yet."}
    officer = db.one("SELECT * FROM users WHERE id=?", (app["officer_id"],))
    cam_row = db.one("SELECT output_json FROM agent_runs WHERE application_id=? AND agent_key='cam_report' ORDER BY id DESC LIMIT 1", (app_id,))
    cam = db.loads(cam_row["output_json"], {}) if cam_row else {}
    from pathlib import Path
    text, html = cam_report.email_bodies(app, cam, f"{config.BASE_URL}/applications/{app_id}")
    subject = f"[CAM] {app['ref']} · {app['business_name']} · {LABELS.get(app['ai_recommendation'], 'review required')}"
    mail = mailer.send(officer["email"], subject, text, html, Path(app["report_path"]), f"{app['ref']}_resend")
    db.execute("UPDATE applications SET email_status=?, email_detail=? WHERE id=?", (mail["status"], mail["detail"], app_id))
    activity_log.log({"sent": "EMAIL_SENT", "queued_outbox": "EMAIL_QUEUED_OUTBOX", "failed": "EMAIL_FAILED"}[mail["status"]],
                     user, app_id, f"(resend) To {officer['email']}: {mail['detail']}")
    return mail
