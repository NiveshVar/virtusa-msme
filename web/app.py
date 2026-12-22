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
from agents.document_intelligence_agent import DOC_LABELS
from core import activity_log, antivirus, crypto, db, mfa, orchestrator, sandbox, summary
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
# the desk view's progress bar: plain-English steps, each done when all its agents are done
DESK_STEPS = [("Reading the documents", ["document_intelligence"]),
              ("Checking income and expenses", ["financial_analysis"]),
              ("Checking identity and compliance", ["compliance"]),
              ("Screening for unusual transactions", ["fraud_detection"]),
              ("Working out repayment capacity and loan terms", ["risk_assessment", "loan_structuring"]),
              ("Writing the report", ["cam_report"])]
SEC = config.SECURITY
# pages a signed-in user may open before finishing a mandatory authenticator set-up
MFA_EXEMPT = {"account_security", "logout", "static"}


def create_app() -> Flask:
    db.init_db()
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config.update(SECRET_KEY=config.SECRET_KEY, MAX_CONTENT_LENGTH=200 * 1024 * 1024,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=SEC["cookie_secure"],
                      PERMANENT_SESSION_LIFETIME=SEC["session_max_hours"] * 3600)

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
        return {"user": g.get("user"), "csrf_token": session.get("csrf", ""), "STATUS_LABELS": STATUS_LABELS, "HOME_VIEW": config.HOME_VIEW,
                "AGENT_CARDS": [AGENTS[k].card() for k in AGENT_ORDER]}

    @app.before_request
    def _load_user():
        g.user = None
        uid = session.get("uid")
        if uid:
            now_t = time.time()
            if now_t - float(session.get("seen", 0)) > SEC["idle_timeout_min"] * 60:
                db_user = db.one("SELECT username FROM users WHERE id=?", (uid,))
                session.clear()
                activity_log.log("SESSION_EXPIRED", db_user["username"] if db_user else None, None,
                                 f"Signed out after {SEC['idle_timeout_min']} minutes without activity")
                flash(f"You were signed out after {SEC['idle_timeout_min']} minutes without activity.", "warn")
            else:
                g.user = db.one("SELECT id,username,full_name,email,role,branch,totp_enabled FROM users WHERE id=?", (uid,))
                if not g.user:
                    session.clear()
                elif not request.path.startswith("/api/"):    # background polling does not count as activity
                    session["seen"] = now_t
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
                                                   "script-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if not request.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-store"          # pages hold customer data: never cached by the browser
        if SEC["cookie_secure"]:
            resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return resp

    def login_required(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not g.user:
                if request.path.startswith("/api/"):
                    return jsonify(error="Not signed in"), 401
                return redirect(url_for("login", next=request.path))
            if SEC["enforce_mfa"] and not g.user["totp_enabled"] and request.endpoint not in MFA_EXEMPT:
                if request.path.startswith("/api/"):
                    return jsonify(error="Set up two-factor sign-in first"), 403
                flash("Set up two-factor sign-in before continuing.", "warn")
                return redirect(url_for("account_security"))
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
        """Branch-level access control: a user only ever sees applications of their own branch. Another branch's
        case answers 404 exactly like a case that does not exist, so its existence is not revealed."""
        row = db.one("SELECT a.*, o.full_name AS officer_name, o.email AS officer_email, c.full_name AS created_by_name "
                     "FROM applications a JOIN users o ON o.id=a.officer_id JOIN users c ON c.id=a.created_by "
                     "WHERE a.id=? AND a.branch=?", (app_id, g.user["branch"]))
        if not row:
            other = db.one("SELECT branch FROM applications WHERE id=?", (app_id,))
            if other:
                activity_log.log("ACCESS_DENIED", g.user["username"], None,
                                 f"Tried to open application id {app_id} of branch {other['branch']} from branch {g.user['branch']}")
            abort(404)
        return row

    # ------------------------------------------------------------------ sign-in helpers
    def _fail_key(username: str) -> str:
        return f"{username}|{request.remote_addr}"

    def _locked(key: str) -> bool:
        cutoff = time.time() - SEC["lockout_minutes"] * 60
        db.execute("DELETE FROM login_failures WHERE ts<?", (cutoff,))
        return db.one("SELECT COUNT(*) n FROM login_failures WHERE key=?", (key,))["n"] >= SEC["lockout_attempts"]

    def _record_failure(key: str) -> None:
        db.execute("INSERT INTO login_failures(key,ts) VALUES(?,?)", (key, time.time()))

    def _home() -> str:
        return url_for("desk_home" if config.HOME_VIEW == "desk" else "workspace")

    def _safe_next(nxt: str | None) -> str:
        nxt = nxt or ""
        return nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else _home()

    def _back(app_id: int):
        """Forms carry view=desk when posted from the desk view, so the user stays in the view they work in."""
        return redirect(url_for("desk_case" if request.values.get("view") == "desk" else "view_application", app_id=app_id))

    def _complete_login(u: dict, nxt: str | None, how: str):
        session.clear()
        session["uid"], session["csrf"], session["seen"] = u["id"], secrets.token_hex(16), time.time()
        session.permanent = True
        db.execute("DELETE FROM login_failures WHERE key=?", (_fail_key(u["username"]),))
        activity_log.log("LOGIN", u["username"], None, f"Signed in from {request.remote_addr} ({how})")
        return redirect(_safe_next(nxt))

    # ------------------------------------------------------------------ auth
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for("workspace"))
        if request.method == "POST":
            username = (request.form.get("username") or "").strip().lower()
            key = _fail_key(username)
            if _locked(key):
                activity_log.log("LOGIN_BLOCKED", username, None, f"Too many failed attempts from {request.remote_addr}")
                flash(f"Too many failed attempts. Wait {SEC['lockout_minutes']} minutes and try again.", "error")
                return render_template("login.html"), 429
            u = db.one("SELECT * FROM users WHERE username=?", (username,))
            if u and check_password_hash(u["password_hash"], request.form.get("password") or ""):
                if u["totp_enabled"]:
                    session.clear()             # password accepted; the session is NOT signed in until the code is checked
                    session.update(mfa_uid=u["id"], mfa_at=time.time(), mfa_next=request.args.get("next", ""),
                                   csrf=secrets.token_hex(16))
                    return redirect(url_for("login_mfa"))
                return _complete_login(u, request.args.get("next"), "password")
            _record_failure(key)
            activity_log.log("LOGIN_FAILED", username or "unknown", None, f"Failed sign-in from {request.remote_addr}")
            flash("Incorrect username or password.", "error")
            return render_template("login.html"), 401
        return render_template("login.html")

    @app.route("/login/verify", methods=["GET", "POST"])
    def login_mfa():
        uid = session.get("mfa_uid")
        if not uid or time.time() - float(session.get("mfa_at", 0)) > 300:
            session.clear()
            flash("Sign in again." if uid else "Sign in first.", "warn")
            return redirect(url_for("login"))
        u = db.one("SELECT * FROM users WHERE id=?", (uid,))
        if not u:
            session.clear()
            return redirect(url_for("login"))
        if request.method == "POST":
            key = _fail_key(u["username"])
            if _locked(key):
                activity_log.log("LOGIN_BLOCKED", u["username"], None, f"Too many failed attempts from {request.remote_addr}")
                session.clear()
                flash(f"Too many failed attempts. Wait {SEC['lockout_minutes']} minutes and try again.", "error")
                return redirect(url_for("login"))
            step = mfa.verify(crypto.open_text(u["totp_secret"]), request.form.get("code", ""), u["totp_last"])
            if step is not None:
                db.execute("UPDATE users SET totp_last=? WHERE id=?", (step, u["id"]))
                return _complete_login(u, session.get("mfa_next"), "password + authenticator code")
            _record_failure(key)
            activity_log.log("MFA_FAILED", u["username"], None, f"Wrong or reused authenticator code from {request.remote_addr}")
            flash("That code is not valid. Enter the current 6-digit code from your authenticator app.", "error")
            return render_template("login_mfa.html", who=u["full_name"]), 401
        return render_template("login_mfa.html", who=u["full_name"])

    @app.route("/account/security", methods=["GET", "POST"])
    @login_required
    def account_security():
        u = db.one("SELECT * FROM users WHERE id=?", (g.user["id"],))
        if request.method == "POST":
            action = request.form.get("action")
            secret = crypto.open_text(u["totp_secret"])
            step = mfa.verify(secret, request.form.get("code", ""), u["totp_last"]) if secret else None
            if step is None:
                activity_log.log("MFA_FAILED", u["username"], None, f"Wrong code while changing two-factor settings ({action})")
                flash("That code is not valid. Enter the current 6-digit code from your authenticator app.", "error")
            elif action == "enable" and not u["totp_enabled"]:
                db.execute("UPDATE users SET totp_enabled=1, totp_last=? WHERE id=?", (step, u["id"]))
                activity_log.log("MFA_ENABLED", u["username"], None, "Two-factor sign-in switched on")
                flash("Two-factor sign-in is on. You will be asked for a code every time you sign in.", "ok")
                return redirect(url_for("workspace"))
            elif action == "disable" and u["totp_enabled"]:
                if SEC["enforce_mfa"]:
                    flash("Two-factor sign-in is mandatory in this bank and cannot be switched off.", "error")
                else:
                    db.execute("UPDATE users SET totp_enabled=0, totp_secret=NULL, totp_last=NULL WHERE id=?", (u["id"],))
                    activity_log.log("MFA_DISABLED", u["username"], None, "Two-factor sign-in switched off")
                    flash("Two-factor sign-in is off.", "warn")
            return redirect(url_for("account_security"))
        secret = None
        if not u["totp_enabled"]:
            secret = crypto.open_text(u["totp_secret"])
            if not secret:                       # new set-up key, stored encrypted until it is confirmed with a code
                secret = mfa.new_secret()
                db.execute("UPDATE users SET totp_secret=?, totp_last=NULL WHERE id=?", (crypto.seal_text(secret), u["id"]))
        return render_template("account_security.html", enabled=bool(u["totp_enabled"]), enforce=SEC["enforce_mfa"],
                               secret=mfa.grouped(secret) if secret else None,
                               uri=mfa.provisioning_uri(secret, u["username"], SEC["mfa_issuer"]) if secret else None)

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
        sql = "SELECT a.*, o.full_name AS officer_name FROM applications a JOIN users o ON o.id=a.officer_id WHERE a.branch=?"
        params: list = [g.user["branch"]]
        if q:
            sql += " AND (a.ref LIKE ? OR a.applicant_name LIKE ? OR a.business_name LIKE ?)"
            params += [f"%{q}%"] * 3
        rows = db.query(sql + " ORDER BY a.id DESC", params)
        stats = {"total": len(rows), **{k: sum(r["status"] == s for r in rows) for k, s in
                                        (("awaiting", "AWAITING_DECISION"), ("approved", "APPROVED"), ("rejected", "REJECTED"), ("running", "PROCESSING"))}}
        return render_template("dashboard.html", apps=rows, stats=stats, q=q, agents=[AGENTS[k].card() for k in AGENT_ORDER])

    # ------------------------------------------------------------------ applications
    @app.route("/applications/new", methods=["GET", "POST"])
    @login_required
    def new_application():
        officers = db.query("SELECT id,full_name,email FROM users WHERE role='officer' AND branch=? ORDER BY full_name",
                            (g.user["branch"],))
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
                return render_template("new_application.html", officers=officers, form=f, desk=f.get("view") == "desk"), 400
            errs = []
            if not vals["applicant_name"] or not vals["business_name"]: errs.append("Applicant and business names are required.")
            if not 10_000 <= vals["loan_amount"] <= 500_000_000: errs.append("Loan amount must be between ₹10,000 and ₹50 crore.")
            if not 6 <= vals["tenure_months"] <= 120: errs.append("Tenure must be 6–120 months.")
            if vals["declared_monthly_revenue"] <= 0: errs.append("Declared monthly revenue must be positive.")
            if vals["existing_emi"] < 0 or vals["vintage_years"] < 0: errs.append("Existing EMI and vintage cannot be negative.")
            if not any(o["id"] == vals["officer_id"] for o in officers): errs.append("Choose a valid officer.")
            if errs:
                for e in errs: flash(e, "error")
                return render_template("new_application.html", officers=officers, form=f, desk=f.get("view") == "desk"), 400
            cols = ",".join(vals) + ",ref,created_by,branch,status,created_at,updated_at"
            app_id = db.execute(f"INSERT INTO applications({cols}) VALUES({','.join('?' * (len(vals) + 6))})",
                                (*vals.values(), "TMP", g.user["id"], g.user["branch"], "DRAFT", db.now(), db.now()))
            ref = f"APP-{datetime.now().year}-{app_id:04d}"
            db.execute("UPDATE applications SET ref=? WHERE id=?", (ref, app_id))
            activity_log.log("APPLICATION_CREATED", g.user["username"], app_id,
                             f"{ref}: {vals['business_name']} requests {inr(vals['loan_amount'])}")
            saved, problems, warns = save_uploads(app_id, request.files.getlist("documents"))
            for p in problems: flash(p, "error")
            for w in warns: flash(w, "warn")
            if saved: flash(f"{saved} document(s) uploaded.", "ok")
            if f.get("view") == "desk":
                if saved and not problems:                     # upload and see: the analysis starts straight away
                    orchestrator.start(app_id, g.user["username"])
                elif saved:
                    flash("Some files were not accepted. Check the list, then press Start analysis.", "warn")
            return _back(app_id)
        return render_template("new_application.html", officers=officers, form={}, desk=False)

    def save_uploads(app_id: int, files) -> tuple[int, list[str], list[str]]:
        """Each file: allowed type → size → duplicate → virus scan (ClamAV) → structural inspection in the sandbox
        (real format, page / pixel / zip-bomb limits, macros, PDF scripts) → stored ENCRYPTED. Plain bytes never
        touch the disk, and a file that fails any step is not stored (an infected one goes to quarantine)."""
        folder = config.UPLOAD_DIR / str(app_id)
        folder.mkdir(parents=True, exist_ok=True)
        existing = db.query("SELECT sha256 FROM documents WHERE application_id=?", (app_id,))
        have = {r["sha256"] for r in existing}
        count, problems = len(existing), []
        saved, unscanned = 0, 0
        limit = config.MAX_FILE_MB * 1024 * 1024
        user = g.user["username"]
        for fs in files:
            if not fs or not fs.filename:
                continue
            name = Path(fs.filename).name[:200]
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext not in config.ALLOWED_EXTENSIONS:
                problems.append(f"{name}: '.{ext}' files are not accepted. Allowed: PDF, DOC/DOCX, images, XLS/XLSX/CSV, TXT, RTF, ODT.")
                continue
            if count + saved >= config.MAX_FILES_PER_APPLICATION:
                problems.append(f"{name}: limit of {config.MAX_FILES_PER_APPLICATION} files per application reached.")
                continue
            data = fs.stream.read(limit + 1)
            if not data or len(data) > limit:
                problems.append(f"{name}: empty or larger than {config.MAX_FILE_MB} MB.")
                continue
            sha = hashlib.sha256(data).hexdigest()
            if sha in have:
                problems.append(f"{name}: identical file already uploaded.")
                continue
            av = antivirus.scan_bytes(data)
            if av["status"] == "infected":
                q = config.QUARANTINE_DIR / f"{uuid.uuid4().hex}.bin.enc"
                crypto.write_file(q, data)
                activity_log.log("MALWARE_BLOCKED", user, app_id,
                                 f"{name}: {av['detail']} ({av['engine']}); sha256 {sha}; quarantined as {q.name}")
                problems.append(f"{name}: blocked – the virus scanner found a threat ({av['detail']}). The file was not stored.")
                continue
            if av["status"] in ("unavailable", "error"):
                if config.AV["required"]:
                    activity_log.log("UPLOAD_REJECTED", user, app_id, f"{name}: virus scan unavailable ({av['detail']})")
                    problems.append(f"{name}: not accepted – the virus scanner is unavailable, so the file could not be checked.")
                    continue
                unscanned += 1
            check = sandbox.inspect_bytes(data, name)
            if not check.get("ok"):
                reason = check.get("reason") or "the file could not be checked"
                activity_log.log("UPLOAD_REJECTED", user, app_id, f"{name}: {reason}")
                problems.append(f"{name}: not accepted – {reason}.")
                continue
            fmt = check["format"]
            dest = folder / f"{uuid.uuid4().hex}.enc"
            crypto.write_file(dest, data)
            have.add(sha)
            av_status = {"clean": "clean", "skipped": "not_scanned"}.get(av["status"], "not_scanned")
            db.execute("INSERT INTO documents(application_id,original_name,stored_path,ext,detected_format,size,sha256,uploaded_at,"
                       "av_status,av_detail) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (app_id, name, str(dest), ext, fmt, len(data), sha, db.now(), av_status, f"{av['engine']}: {av['detail']}"))
            activity_log.log("DOCUMENT_UPLOADED", user, app_id,
                             f"{name} ({fmt.upper()}, {len(data):,} bytes; virus scan: {av_status.replace('_', ' ')}; stored encrypted)")
            saved += 1
        warnings = [f"{unscanned} file(s) were accepted WITHOUT a virus scan – no ClamAV scanner is reachable. "
                    f"Install ClamAV and set UW_AV_REQUIRED=1 for production."] if unscanned else []
        return saved, problems, warnings

    @app.get("/applications/<int:app_id>")
    @login_required
    def view_application(app_id):
        a = get_app_or_404(app_id)
        docs = db.query("SELECT * FROM documents WHERE application_id=? ORDER BY id", (app_id,))
        return render_template("application.html", a=a, docs=docs, editable=a["status"] in EDITABLE,
                               agents=[AGENTS[k].card() for k in AGENT_ORDER], can_decide=g.user["role"] == "officer")

    # ------------------------------------------------------------------ desk view (for daily users)
    @app.get("/desk")
    @login_required
    def desk_home():
        rows = db.query("SELECT a.*, o.full_name AS officer_name FROM applications a JOIN users o ON o.id=a.officer_id "
                        "WHERE a.branch=? ORDER BY a.updated_at DESC LIMIT 200", (g.user["branch"],))
        me = g.user
        if me["role"] == "officer":
            mine = [r for r in rows if r["status"] == "AWAITING_DECISION" and r["officer_id"] == me["id"]]
            mine_title = "Waiting for your decision"
        else:
            mine = [r for r in rows if r["created_by"] == me["id"] and r["status"] in ("DRAFT", "DOCS_REQUESTED", "ERROR")]
            mine_title = "Needs your action"
        ids = {r["id"] for r in mine}
        return render_template("desk_home.html", mine=mine, mine_title=mine_title, others=[r for r in rows if r["id"] not in ids])

    @app.get("/desk/new")
    @login_required
    def desk_new():
        officers = db.query("SELECT id,full_name,email FROM users WHERE role='officer' AND branch=? ORDER BY full_name",
                            (g.user["branch"],))
        return render_template("new_application.html", officers=officers, form={}, desk=True)

    @app.get("/desk/<int:app_id>")
    @login_required
    def desk_case(app_id):
        a = get_app_or_404(app_id)
        docs = db.query("SELECT id,original_name,detected_format,size,av_status FROM documents WHERE application_id=? ORDER BY id", (app_id,))
        cam_row = db.one("SELECT output_json FROM agent_runs WHERE application_id=? AND run_no=? AND agent_key='cam_report'",
                         (app_id, a["run_count"])) if a["run_count"] else None
        cam = db.loads(cam_row["output_json"]) if cam_row and cam_row["output_json"] else None
        running = a["status"] == "PROCESSING" or orchestrator.is_running(app_id)
        summ = (cam or {}).get("summary")
        if cam and not summ:              # analysed before summaries existed: rebuild from the saved findings, no AI call
            outs = {r["agent_key"]: db.loads(r["output_json"]) for r in db.query(
                "SELECT agent_key, output_json FROM agent_runs WHERE application_id=? AND run_no=? AND output_json IS NOT NULL",
                (app_id, a["run_count"])) if r["agent_key"] != "cam_report"}
            summ = summary.build(a, outs, use_llm=False)
        return render_template("desk_case.html", a=a, docs=docs, cam=cam, summary=summ, running=running,
                               editable=a["status"] in EDITABLE and not running, can_decide=g.user["role"] == "officer",
                               steps=DESK_STEPS)

    @app.post("/applications/<int:app_id>/documents")
    @login_required
    def add_documents(app_id):
        a = get_app_or_404(app_id)
        if a["status"] not in EDITABLE:
            abort(409, "Documents can only be added before a run or after documents were requested.")
        saved, problems, warns = save_uploads(app_id, request.files.getlist("documents"))
        for p in problems: flash(p, "error")
        for w in warns: flash(w, "warn")
        if saved: flash(f"{saved} document(s) uploaded.", "ok")
        elif not problems: flash("No file selected.", "error")
        return _back(app_id)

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
        return _back(app_id)

    @app.post("/applications/<int:app_id>/start")
    @login_required
    def start_run(app_id):
        a = get_app_or_404(app_id)
        if a["status"] not in EDITABLE:
            flash("This application is already being processed or has been decided.", "error")
            return _back(app_id)
        if not db.query("SELECT 1 FROM documents WHERE application_id=?", (app_id,)):
            flash("Upload at least one document before starting.", "error")
            return _back(app_id)
        if not orchestrator.start(app_id, g.user["username"]):
            flash("A run is already in progress.", "error")
        return _back(app_id)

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
            traces.setdefault(t["agent_key"], []).append({"ts": t["ts"], "message": crypto.open_text(t["message"])})
        msgs = db.query("SELECT seq,ts,sender,receiver,channel,subject FROM a2a_messages WHERE application_id=? AND run_no=? ORDER BY seq", (app_id, run_no))
        docs = db.query("SELECT id,original_name,detected_format,size,doc_type,confidence,av_status FROM documents WHERE application_id=? ORDER BY id", (app_id,))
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
        data = crypto.read_file(Path(p))                 # decrypted in memory only
        activity_log.log("CAM_DOWNLOADED", g.user["username"], app_id, Path(p).name)
        return send_file(io.BytesIO(data), mimetype="application/pdf", download_name=f"{a['ref']}_CAM.pdf",
                         as_attachment=request.args.get("dl") == "1")

    @app.post("/applications/<int:app_id>/resend-email")
    @login_required
    def resend(app_id):
        get_app_or_404(app_id)
        res = orchestrator.resend_email(app_id, g.user["username"])
        flash(res["detail"], "ok" if res["status"] == "sent" else "warn" if res["status"] == "queued_outbox" else "error")
        return _back(app_id)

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
            return _back(app_id)
        if choice in ("reject", "request_documents") and len(remarks) < 5:
            flash("Please record the reason (remarks) for rejecting or requesting documents.", "error")
            return _back(app_id)
        status, label = DECISIONS[choice]
        db.execute("UPDATE applications SET status=?, decision=?, decision_by=?, decision_remarks=?, decision_at=?, updated_at=? WHERE id=?",
                   (status, label, g.user["full_name"], remarks, db.now(), db.now(), app_id))
        activity_log.log("OFFICER_DECISION", g.user["username"], app_id,
                         f"{label}. AI recommendation was {a['ai_recommendation'] or 'n/a'}. Remarks: {remarks or '—'}")
        flash(f"Decision recorded: {label}.", "ok")
        return _back(app_id)

    # ------------------------------------------------------------------ activity log
    @app.get("/activity")
    @login_required
    def activity():
        br = g.user["branch"]
        rows = activity_log.fetch(application_id=request.args.get("app", type=int), username=request.args.get("user") or None,
                                  action=request.args.get("action") or None, q=request.args.get("q") or None, branch=br)
        users = [r["username"] for r in db.query("SELECT username FROM users WHERE branch=? ORDER BY username", (br,))]
        actions = sorted({r["action"] for r in activity_log.fetch(branch=br, limit=100_000)})
        apps = db.query("SELECT id,ref FROM applications WHERE branch=? ORDER BY id DESC", (br,))
        return render_template("activity.html", rows=rows, users=users, actions=actions, apps=apps, f=request.args,
                               chain=activity_log.verify(), branch=br)

    @app.get("/activity.csv")
    @login_required
    def activity_csv():
        rows = activity_log.fetch(application_id=request.args.get("app", type=int), username=request.args.get("user") or None,
                                  action=request.args.get("action") or None, q=request.args.get("q") or None, limit=5000,
                                  branch=g.user["branch"])
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["timestamp", "user", "action", "application", "details"])
        def cell(v):   # a value starting with = + - @ would run as a formula when the CSV is opened in Excel
            v = "" if v is None else str(v)
            return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v
        for r in rows:
            w.writerow([cell(r["ts"]), cell(r["username"]), cell(r["action"]), cell(r["app_ref"]), cell(r["details"])])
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
