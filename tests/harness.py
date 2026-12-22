"""Test helpers: isolated data dir, create an application from files, run the pipeline synchronously."""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def fresh_env(llm_provider: str = "none"):
    d = tempfile.mkdtemp(prefix="uw_test_")
    os.environ["UW_DATA_DIR"] = d
    os.environ["UW_STEP_DELAY"] = "0"
    os.environ["LLM_PROVIDER"] = llm_provider      # tests never reach a real LLM unless they say so
    os.environ.setdefault("UW_AI_SUMMARY", "0")     # the summary tests switch the AI rewording on themselves
    os.environ.setdefault("UW_AV_MODE", "off")       # the security tests switch ClamAV on against a fake daemon
    for m in [m for m in sys.modules if m == "config" or m.startswith(("core", "agents", "web"))]:
        del sys.modules[m]
    import config  # noqa
    from core import db
    db.init_db()
    return d


def make_app(files: list[Path], **over) -> int:
    from core import db
    import config
    officer = db.one("SELECT * FROM users WHERE role='officer'")
    vals = dict(applicant_name="Rajesh Kumar", business_name="Sri Lakshmi Textiles", business_type="Textile manufacturing",
                loan_amount=1_000_000, tenure_months=60, declared_monthly_revenue=500_000, existing_emi=15_000,
                vintage_years=6, purpose="Working capital and machinery")
    vals.update(over)
    app_id = db.execute(
        "INSERT INTO applications(ref,created_by,officer_id,applicant_name,business_name,business_type,loan_amount,tenure_months,"
        "declared_monthly_revenue,existing_emi,vintage_years,purpose,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("TMP", officer["id"], officer["id"], vals["applicant_name"], vals["business_name"], vals["business_type"], vals["loan_amount"],
         vals["tenure_months"], vals["declared_monthly_revenue"], vals["existing_emi"], vals["vintage_years"], vals["purpose"],
         "DRAFT", db.now(), db.now()))
    db.execute("UPDATE applications SET ref=? WHERE id=?", (f"APP-2026-{app_id:04d}", app_id))
    folder = config.UPLOAD_DIR / str(app_id)
    folder.mkdir(parents=True, exist_ok=True)
    for f in files:
        dest = folder / f"{uuid.uuid4().hex}{f.suffix.lower()}"
        shutil.copy(f, dest)
        db.execute("INSERT INTO documents(application_id,original_name,stored_path,ext,size,sha256,uploaded_at) VALUES(?,?,?,?,?,?,?)",
                   (app_id, f.name, str(dest), f.suffix.lower().lstrip("."), dest.stat().st_size, hashlib.sha256(dest.read_bytes()).hexdigest(), db.now()))
    return app_id


def run_pipeline(app_id: int) -> dict:
    from core import db, orchestrator
    assert orchestrator.start(app_id, "tester", delay=0, wait=True)
    app = db.one("SELECT * FROM applications WHERE id=?", (app_id,))
    runs = {r["agent_key"]: r for r in db.query("SELECT * FROM agent_runs WHERE application_id=?", (app_id,))}
    out = {k: (db.loads(r["output_json"], {}) if r["output_json"] else {}) for k, r in runs.items()}
    return {"app": app, "runs": runs, "out": out,
            "a2a": db.query("SELECT * FROM a2a_messages WHERE application_id=? ORDER BY seq", (app_id,))}
