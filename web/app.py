"""Flask web application: login, workspace, new application + multi-format upload, live underwriting
view, officer decision (human-in-the-loop) and activity log."""
from __future__ import annotations

import csv
import hashlib
import io
import secrets
import time
import uuid
from datetime import datetime
from functools import wraps
from pathlib import Path

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template, request, send_file,
                   session, url_for)
from werkzeug.security import check_password_hash

import config
from agents.document_intelligence_agent import DOC_LABELS, detect_format
from core import activity_log, db, orchestrator
from core.orchestrator import AGENTS, AGENT_ORDER
from core.utils import inr

STATUS_LABELS = {
    "DRAFT": "Draft", "PROCESSING": "AI underwriting running", "AWAITING_DECISION": "Awaiting officer decision",
    "APPROVED": "Approved by officer", "REJECTED": "Rejected by officer", "DOCS_REQUESTED": "Documents requested",
    "ERROR": "Run failed",
}
DECISIONS = {"approve": ("APPROVED", "Approved"), "reject": ("REJECTED", "Rejected"),
             "request_documents": ("DOCS_REQUESTED", "Documents requested")}
EDITABLE = {"DRAFT", "DOCS_REQUESTED", "ERROR"}
_FAILS: dict[str, list[float]] = {}


def create_app() -> Flask:
    db.init_db()
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config.update(SECRET_KEY=config.SECRET_KEY, MAX_CONTENT_LENGTH=200 * 1024 * 1024,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", PERMANENT_SESSION_LIFETIME=8 * 3600)

    # ------------------------------------------------------------------ helpers
    @app.template_filter("inr")
    def _inr(v, d=0):
        return inr(v, d)

    @app.template_filter("dt")
    def _dt(v):
        try:
            return datetime.fromisoformat(v).strftime("%d %b %Y, %H:%M")
        except Exception:
            return v or "—"

    @app.context_processor
    def _ctx():
        return {"user": g.get("user"), "csrf_token": session.get("csrf", ""), "STATUS_LABELS": STATUS_LABELS,
                "AGENT_CARDS": [AGENTS[k].card() for k in AGENT_ORDER]}

    @app.before_request
    def _load_user():
        g.user = None
        uid = session.get("uid")
        if uid:
            g.user = db.one("SELECT id,username,full_name,email,role FROM users WHERE id=?", (uid,))
            if not g.user:
                session.clear()
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        if request.method == "POST":
            token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
            if not token or not secrets.compare_digest(token, session.get("csrf", "")):
                abort(400, "Invalid or missing CSRF token. Reload the page and try again.")

    @app.after_request
    def _headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                                   "script-src 'self'; frame-ancestors 'none'")
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    def login_required(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not g.user:
                if request.path.startswith("/api/"):
                    return jsonify(error="Not signed in"), 401
                return redirect(url_for("login", next=request.path))
            return fn(*a, **kw)
        return wrapper

    def officer_required(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if g.user["role"] != "officer":
                abort(403, "Only a bank officer can record the final decision.")
            return fn(*a, **kw)
        return wrapper

    def get_app_or_404(app_id: int) -> dict:
        row = db.one("SELECT a.*, o.full_name AS officer_name, o.email AS officer_email, c.full_name AS created_by_name "
                     "FROM applications a JOIN users o ON o.id=a.officer_id JOIN users c ON c.id=a.created_by WHERE a.id=?", (app_id,))
        if not row:
            abort(404)
        return row

    # ------------------------------------------------------------------ auth
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for("workspace"))
        if request.method == "POST":
            username = (request.form.get("username") or "").strip().lower()
            key = f"{username}|{request.remote_addr}"
            now_t = time.time()
            recent = [t for t in _FAILS.get(key, []) if now_t - t < 600]
            _FAILS[key] = recent
            if len(recent) >= 5:
                activity_log.log("LOGIN_BLOCKED", username, None, f"Too many failed attempts from {request.remote_addr}")
                flash("Too many failed attempts. Wait ten minutes and try again.", "error")
                return render_template("login.html"), 429
            u = db.one("SELECT * FROM users WHERE username=?", (username,))
            if u and check_password_hash(u["password_hash"], request.form.get("password") or ""):
                session.clear()
                session["uid"], session["csrf"] = u["id"], secrets.token_hex(16)
                session.permanent = True
                _FAILS.pop(key, None)
                activity_log.log("LOGIN", u["username"], None, f"Signed in from {request.remote_addr}")
                nxt = request.args.get("next", "")
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("workspace"))
            _FAILS.setdefault(key, []).append(now_t)
            activity_log.log("LOGIN_FAILED", username or "unknown", None, f"Failed sign-in from {request.remote_addr}")
            flash("Incorrect username or password.", "error")
            return render_template("login.html"), 401
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        if g.user:
            activity_log.log("LOGOUT", g.user["username"], None, "Signed out")
        session.clear()
        return redirect(url_for("login"))

    # ------------------------------------------------------------------ workspace
    @app.route("/")
    @login_required
    def workspace():
        q = (request.args.get("q") or "").strip()
        sql = "SELECT a.*, o.full_name AS officer_name FROM applications a JOIN users o ON o.id=a.officer_id"
        params: list = []
        if q:
            sql += " WHERE a.ref LIKE ? OR a.applicant_name LIKE ? OR a.business_name LIKE ?"
            params = [f"%{q}%"] * 3
        rows = db.query(sql + " ORDER BY a.id DESC", params)
        stats = {"total": len(rows), **{k: sum(r["status"] == s for r in rows) for k, s in
                                        (("awaiting", "AWAITING_DECISION"), ("approved", "APPROVED"), ("rejected", "REJECTED"), ("running", "PROCESSING"))}}
        return render_template("dashboard.html", apps=rows, stats=stats, q=q, agents=[AGENTS[k].card() for k in AGENT_ORDER])

    # ------------------------------------------------------------------ applications
    @app.route("/applications/new", methods=["GET", "POST"])
    @login_required
    def new_application():
        officers = db.query("SELECT id,full_name,email FROM users WHERE role='officer' ORDER BY full_name")
        if request.method == "POST":
            f = request.form
            try:
                vals = dict(
                    applicant_name=f["applicant_name"].strip(), business_name=f["business_name"].strip(),
                    business_type=f.get("business_type", "").strip(), purpose=f.get("purpose", "").strip(),
                    loan_amount=float(f["loan_amount"]), tenure_months=int(f["tenure_months"]),
                    declared_monthly_revenue=float(f["declared_monthly_revenue"]),
                    existing_emi=float(f.get("existing_emi") or 0), vintage_years=float(f.get("vintage_years") or 0),
                    officer_id=int(f["officer_id"]),
                )
            except (KeyError, ValueError):
                flash("Please fill every required field with valid numbers.", "error")
                return render_template("new_application.html", officers=officers, form=f), 400
            errs = []
            if not vals["applicant_name"] or not vals["business_name"]: errs.append("Applicant and business names are required.")
            if not 10_000 <= vals["loan_amount"] <= 500_000_000: errs.append("Loan amount must be between ₹10,000 and ₹50 crore.")
            if not 6 <= vals["tenure_months"] <= 120: errs.append("Tenure must be 6–120 months.")
            if vals["declared_monthly_revenue"] <= 0: errs.append("Declared monthly revenue must be positive.")
            if vals["existing_emi"] < 0 or vals["vintage_years"] < 0: errs.append("Existing EMI and vintage cannot be negative.")
            if not any(o["id"] == vals["officer_id"] for o in officers): errs.append("Choose a valid officer.")
            if errs:
                for e in errs: flash(e, "error")
                return render_template("new_application.html", officers=officers, form=f), 400
            cols = ",".join(vals) + ",ref,created_by,status,created_at,updated_at"
            app_id = db.execute(f"INSERT INTO applications({cols}) VALUES({','.join('?' * (len(vals) + 5))})",
                                (*vals.values(), "TMP", g.user["id"], "DRAFT", db.now(), db.now()))
            ref = f"APP-{datetime.now().year}-{app_id:04d}"
            db.execute("UPDATE applications SET ref=? WHERE id=?", (ref, app_id))
            activity_log.log("APPLICATION_CREATED", g.user["username"], app_id,
                             f"{ref}: {vals['business_name']} requests {inr(vals['loan_amount'])}")
            saved, problems = save_uploads(app_id, request.files.getlist("documents"))
            for p in problems: flash(p, "error")
            if saved: flash(f"{saved} document(s) uploaded.", "ok")
            return redirect(url_for("view_application", app_id=app_id))
        return render_template("new_application.html", officers=officers, form={})

    def save_uploads(app_id: int, files) -> tuple[int, list[str]]:
        folder = config.UPLOAD_DIR / str(app_id)
        folder.mkdir(parents=True, exist_ok=True)
        existing = db.query("SELECT sha256 FROM documents WHERE application_id=?", (app_id,))
        have = {r["sha256"] for r in existing}
        count, problems = len(existing), []
        saved = 0
        for fs in files:
            if not fs or not fs.filename:
                continue
            name = Path(fs.filename).name
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext not in config.ALLOWED_EXTENSIONS:
                problems.append(f"{name}: '.{ext}' files are not accepted. Allowed: PDF, DOC/DOCX, images, XLS/XLSX/CSV, TXT, RTF, ODT.")
                continue
            if count + saved >= config.MAX_FILES_PER_APPLICATION:
                problems.append(f"{name}: limit of {config.MAX_FILES_PER_APPLICATION} files per application reached.")
                continue
            dest = folder / f"{uuid.uuid4().hex}.{ext}"
            fs.save(dest)
            size = dest.stat().st_size
            if size == 0 or size > config.MAX_FILE_MB * 1024 * 1024:
                dest.unlink(missing_ok=True)
                problems.append(f"{name}: empty or larger than {config.MAX_FILE_MB} MB.")
                continue
            fmt = detect_format(dest)
            if fmt == "unknown":
                dest.unlink(missing_ok=True)
                problems.append(f"{name}: the file content is not a readable document (extension says .{ext}).")
                continue
            sha = hashlib.sha256(dest.read_bytes()).hexdigest()
            if sha in have:
                dest.unlink(missing_ok=True)
                problems.append(f"{name}: identical file already uploaded.")
                continue
            have.add(sha)
            db.execute("INSERT INTO documents(application_id,original_name,stored_path,ext,detected_format,size,sha256,uploaded_at) VALUES(?,?,?,?,?,?,?,?)",
                       (app_id, name, str(dest), ext, fmt, size, sha, db.now()))
            activity_log.log("DOCUMENT_UPLOADED", g.user["username"], app_id, f"{name} ({fmt.upper()}, {size:,} bytes)")
            saved += 1
        return saved, problems

    @app.get("/applications/<int:app_id>")
    @login_required
    def view_application(app_id):
        a = get_app_or_404(app_id)
        docs = db.query("SELECT * FROM documents WHERE application_id=? ORDER BY id", (app_id,))
        return render_template("application.html", a=a, docs=docs, editable=a["status"] in EDITABLE,
                               agents=[AGENTS[k].card() for k in AGENT_ORDER], can_decide=g.user["role"] == "officer")

    @app.post("/applications/<int:app_id>/documents")
    @login_required
    def add_documents(app_id):
        a = get_app_or_404(app_id)
        if a["status"] not in EDITABLE:
            abort(409, "Documents can only be added before a run or after documents were requested.")
        saved, problems = save_uploads(app_id, request.files.getlist("documents"))
        for p in problems: flash(p, "error")
        if saved: flash(f"{saved} document(s) uploaded.", "ok")
        elif not problems: flash("No file selected.", "error")
        return redirect(url_for("view_application", app_id=app_id))

    @app.post("/applications/<int:app_id>/documents/<int:doc_id>/delete")
    @login_required
    def delete_document(app_id, doc_id):
        a = get_app_or_404(app_id)
        if a["status"] not in EDITABLE:
            abort(409)
        d = db.one("SELECT * FROM documents WHERE id=? AND application_id=?", (doc_id, app_id))
        if d:
            Path(d["stored_path"]).unlink(missing_ok=True)
            db.execute("DELETE FROM documents WHERE id=?", (doc_id,))
            activity_log.log("DOCUMENT_REMOVED", g.user["username"], app_id, d["original_name"])
        return redirect(url_for("view_application", app_id=app_id))

    @app.post("/applications/<int:app_id>/start")
    @login_required
    def start_run(app_id):
        a = get_app_or_404(app_id)
        if a["status"] not in EDITABLE:
            flash("This application is already being processed or has been decided.", "error")
            return redirect(url_for("view_application", app_id=app_id))
        if not db.query("SELECT 1 FROM documents WHERE application_id=?", (app_id,)):
            flash("Upload at least one document before starting.", "error")
            return redirect(url_for("view_application", app_id=app_id))
        if not orchestrator.start(app_id, g.user["username"]):
            flash("A run is already in progress.", "error")
        return redirect(url_for("view_application", app_id=app_id))

    @app.get("/api/applications/<int:app_id>/state")
    @login_required
    def state(app_id):
        a = get_app_or_404(app_id)
        run_no = a["run_count"]
        runs = db.query("SELECT * FROM agent_runs WHERE application_id=? AND run_no=? ORDER BY id", (app_id, run_no))
        agents, cam = {}, None
        for r in runs:
            if r["agent_key"] == "cam_report":
                cam = db.loads(r["output_json"])
                continue
            out = db.loads(r["output_json"]) if r["output_json"] else None
            if r["agent_key"] == "document_intelligence" and out:
                bank = out.get("consolidated", {}).get("bank", {})
                if "transactions" in bank:
                    bank["sample_transactions"] = bank.pop("transactions")[:12]
            agents[r["agent_key"]] = {"status": r["status"], "phase": r["phase"], "summary": r["summary"], "started_at": r["started_at"],
                                      "finished_at": r["finished_at"], "output": out, "error": bool(r["error"])}
        traces = {}
        for t in db.query("SELECT agent_key,ts,message FROM agent_trace WHERE application_id=? AND run_no=? ORDER BY id", (app_id, run_no)):
            traces.setdefault(t["agent_key"], []).append({"ts": t["ts"], "message": t["message"]})
        msgs = db.query("SELECT seq,ts,sender,receiver,channel,subject FROM a2a_messages WHERE application_id=? AND run_no=? ORDER BY seq", (app_id, run_no))
        docs = db.query("SELECT id,original_name,detected_format,size,doc_type,confidence FROM documents WHERE application_id=? ORDER BY id", (app_id,))
        return jsonify(
            app={k: a[k] for k in ("id", "ref", "status", "ai_recommendation", "decision", "decision_by", "decision_remarks", "decision_at",
                                   "email_status", "email_detail", "run_count", "applicant_name", "business_name", "loan_amount",
                                   "declared_monthly_revenue", "tenure_months", "officer_name", "officer_email")},
            status_label=STATUS_LABELS.get(a["status"], a["status"]), running=orchestrator.is_running(app_id),
            has_report=bool(a["report_path"]), agents=agents, traces=traces, messages=msgs, documents=docs, cam=cam,
            doc_labels=DOC_LABELS)

    @app.get("/applications/<int:app_id>/report.pdf")
    @login_required
    def report(app_id):
        a = get_app_or_404(app_id)
        p = a.get("report_path")
        if not p or not Path(p).exists():
            abort(404, "No CAM report has been generated yet.")
        activity_log.log("CAM_DOWNLOADED", g.user["username"], app_id, Path(p).name)
        return send_file(p, mimetype="application/pdf", download_name=f"{a['ref']}_CAM.pdf", as_attachment=request.args.get("dl") == "1")

    @app.post("/applications/<int:app_id>/resend-email")
    @login_required
    def resend(app_id):
        get_app_or_404(app_id)
        res = orchestrator.resend_email(app_id, g.user["username"])
        flash(res["detail"], "ok" if res["status"] == "sent" else "warn" if res["status"] == "queued_outbox" else "error")
        return redirect(url_for("view_application", app_id=app_id))

    @app.post("/applications/<int:app_id>/decision")
    @login_required
    @officer_required
    def decide(app_id):
        a = get_app_or_404(app_id)
        if a["status"] != "AWAITING_DECISION":
            abort(409, "This application is not awaiting a decision.")
        choice = request.form.get("decision", "")
        remarks = (request.form.get("remarks") or "").strip()
        if choice not in DECISIONS:
            abort(400, "Unknown decision.")
        if choice == "approve" and a["ai_recommendation"] == "IDENTITY_MISMATCH":
            activity_log.log("APPROVAL_BLOCKED", g.user["username"], app_id,
                             "Approve refused: documents do not match the applicant (identity mismatch)")
            flash("This case cannot be approved: the documents do not match the applicant. "
                  "Reject it, or request the applicant's own documents and re-run.", "error")
            return redirect(url_for("view_application", app_id=app_id))
        if choice in ("reject", "request_documents") and len(remarks) < 5:
            flash("Please record the reason (remarks) for rejecting or requesting documents.", "error")
            return redirect(url_for("view_application", app_id=app_id))
        status, label = DECISIONS[choice]
        db.execute("UPDATE applications SET status=?, decision=?, decision_by=?, decision_remarks=?, decision_at=?, updated_at=? WHERE id=?",
                   (status, label, g.user["full_name"], remarks, db.now(), db.now(), app_id))
        activity_log.log("OFFICER_DECISION", g.user["username"], app_id,
                         f"{label}. AI recommendation was {a['ai_recommendation'] or 'n/a'}. Remarks: {remarks or '—'}")
        flash(f"Decision recorded: {label}.", "ok")
        return redirect(url_for("view_application", app_id=app_id))

    # ------------------------------------------------------------------ activity log
    @app.get("/activity")
    @login_required
    def activity():
        rows = activity_log.fetch(application_id=request.args.get("app", type=int), username=request.args.get("user") or None,
                                  action=request.args.get("action") or None, q=request.args.get("q") or None)
        users = [r["username"] for r in db.query("SELECT DISTINCT username FROM activity_log ORDER BY username")]
        actions = [r["action"] for r in db.query("SELECT DISTINCT action FROM activity_log ORDER BY action")]
        apps = db.query("SELECT id,ref FROM applications ORDER BY id DESC")
        return render_template("activity.html", rows=rows, users=users, actions=actions, apps=apps, f=request.args)

    @app.get("/activity.csv")
    @login_required
    def activity_csv():
        rows = activity_log.fetch(application_id=request.args.get("app", type=int), username=request.args.get("user") or None,
                                  action=request.args.get("action") or None, q=request.args.get("q") or None, limit=5000)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["timestamp", "user", "action", "application", "details"])
        for r in rows:
            w.writerow([r["ts"], r["username"], r["action"], r["app_ref"] or "", r["details"] or ""])
        return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=activity_log.csv"})

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(409)
    @app.errorhandler(413)
    def _err(e):
        code = getattr(e, "code", 500)
        msg = getattr(e, "description", str(e))
        if code == 413:
            msg = "The upload is too large."
        if request.path.startswith("/api/"):
            return jsonify(error=msg), code
        return render_template("error.html", code=code, message=msg), code

    return app
