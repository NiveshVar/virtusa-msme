"""Data retention (DPDP Act: keep personal data only as long as the purpose needs it).

For applications DECIDED (approved / rejected) more than config.RETENTION_DAYS ago, erase: the uploaded documents,
the CAM PDFs, outbox e-mails, the agents' extracted data and traces, A2A payloads and AI-extraction records. Kept:
the application row with its decision (who, what, when, why) and the tamper-evident audit log – the bank's record
that a decision was taken and on what basis. Run daily: `python tools/purge_expired.py` (cron / Task Scheduler).
Open cases (draft, processing, awaiting decision, documents requested) are never purged."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import config
from core import activity_log, db


def _unlink(p: Path) -> int:
    try:
        p.unlink()
        return 1
    except FileNotFoundError:
        return 0


def purge_application(app: dict, user: str = "system") -> dict:
    files = 0
    for d in db.query("SELECT stored_path FROM documents WHERE application_id=?", (app["id"],)):
        files += _unlink(Path(d["stored_path"]))
    folder = config.UPLOAD_DIR / str(app["id"])
    if folder.exists():
        for leftover in folder.iterdir():
            files += _unlink(leftover)
        folder.rmdir()
    ref = app["ref"] or ""
    if ref:
        for p in list(config.REPORT_DIR.glob(f"{ref}_run*_CAM.pdf*")) + list(config.OUTBOX_DIR.glob(f"{ref}_*.eml*")):
            files += _unlink(p)
    n_docs = db.one("SELECT COUNT(*) n FROM documents WHERE application_id=?", (app["id"],))["n"]
    with db.conn() as c:
        c.execute("DELETE FROM documents WHERE application_id=?", (app["id"],))
        c.execute("DELETE FROM agent_trace WHERE application_id=?", (app["id"],))
        c.execute("DELETE FROM llm_extractions WHERE application_id=?", (app["id"],))
        c.execute("UPDATE agent_runs SET output_json=NULL, error=NULL WHERE application_id=?", (app["id"],))
        c.execute("UPDATE a2a_messages SET payload_json=NULL WHERE application_id=?", (app["id"],))
        c.execute("UPDATE applications SET report_path=NULL, purged_at=?, updated_at=? WHERE id=?", (db.now(), db.now(), app["id"]))
    activity_log.log("RETENTION_PURGE", user, app["id"],
                     f"{ref}: decided {app['decision_at']} ({app['decision']}); erased {n_docs} document(s), {files} file(s) "
                     f"and all extracted data after {config.RETENTION_DAYS} days. Decision record kept.")
    return {"ref": ref, "documents": n_docs, "files": files}


def purge_expired(days: int | None = None, now: datetime | None = None, user: str = "system") -> list[dict]:
    days = config.RETENTION_DAYS if days is None else days
    if days <= 0:
        return []
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    done = []
    for a in db.query("SELECT * FROM applications WHERE status IN ('APPROVED','REJECTED') AND purged_at IS NULL "
                      "AND decision_at IS NOT NULL ORDER BY id"):
        try:
            decided = datetime.fromisoformat(a["decision_at"])
        except ValueError:
            continue
        if decided.tzinfo is None:
            decided = decided.replace(tzinfo=timezone.utc)
        if decided < cutoff:
            done.append(purge_application(a, user))
    return done
