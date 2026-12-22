"""Erase documents and extracted data of applications decided more than UW_RETENTION_DAYS ago.
Schedule it daily (cron / Windows Task Scheduler):   python tools/purge_expired.py   [--days N] [--dry-run]"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from core.envfile import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
import config  # noqa: E402
from core import db, retention  # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=config.RETENTION_DAYS)
    ap.add_argument("--dry-run", action="store_true", help="only list what would be erased")
    a = ap.parse_args()
    db.init_db()
    if a.dry_run:
        from datetime import datetime, timedelta, timezone
        cutoff = datetime.now(timezone.utc) - timedelta(days=a.days)
        rows = [r for r in db.query("SELECT ref, decision, decision_at FROM applications WHERE status IN ('APPROVED','REJECTED') "
                                    "AND purged_at IS NULL AND decision_at IS NOT NULL")
                if a.days > 0 and datetime.fromisoformat(r["decision_at"]) < cutoff]
        for r in rows:
            print(f"would erase {r['ref']} ({r['decision']} {r['decision_at']})")
        print(f"{len(rows)} application(s) older than {a.days} days")
    else:
        done = retention.purge_expired(days=a.days, user="retention-job")
        for d in done:
            print(f"erased {d['ref']}: {d['documents']} document(s), {d['files']} file(s)")
        print(f"{len(done)} application(s) purged (retention {a.days} days)")
