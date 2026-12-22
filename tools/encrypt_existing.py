"""One-time upgrade: encrypt files stored before encryption at rest was switched on (uploads, CAM PDFs, outbox
e-mails) in place, and seal old plaintext agent outputs / traces / A2A payloads in the database. Paths stay the
same (the app recognises encrypted files by their header), so nothing else changes. Safe to run more than once.

    python tools/encrypt_existing.py"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from core.envfile import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
import config  # noqa: E402
from core import activity_log, crypto, db  # noqa: E402

if __name__ == "__main__":
    db.init_db()
    files = 0
    for folder in (config.UPLOAD_DIR, config.REPORT_DIR, config.OUTBOX_DIR):
        for p in folder.rglob("*"):
            if p.is_file() and not crypto.is_encrypted_file(p):
                crypto.write_file(p, p.read_bytes())
                files += 1
    rows = 0
    for table, col in (("agent_runs", "output_json"), ("agent_trace", "message"), ("a2a_messages", "payload_json"),
                       ("llm_extractions", "response_json")):
        cols = {r["name"] for r in db.query(f"PRAGMA table_info({table})")}
        if col not in cols:
            continue
        for r in db.query(f"SELECT id, {col} AS v FROM {table} WHERE {col} IS NOT NULL AND {col} NOT LIKE ?",
                          (crypto.TEXT_PREFIX + "%",)):
            db.execute(f"UPDATE {table} SET {col}=? WHERE id=?", (crypto.seal_text(r["v"]), r["id"]))
            rows += 1
    activity_log.log("DATA_ENCRYPTED", "admin-cli", None, f"Encrypted {files} existing file(s) and {rows} database value(s) at rest")
    print(f"encrypted {files} file(s) and {rows} database value(s)")
