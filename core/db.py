"""SQLite persistence. One short-lived connection per call keeps it thread-safe for the
background orchestrator thread and Flask request threads."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from werkzeug.security import generate_password_hash

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  full_name TEXT NOT NULL,
  email TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('officer','analyst')),
  password_hash TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS applications(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ref TEXT UNIQUE,
  created_by INTEGER NOT NULL,
  officer_id INTEGER NOT NULL,
  applicant_name TEXT NOT NULL,
  business_name TEXT NOT NULL,
  business_type TEXT,
  loan_amount REAL NOT NULL,
  tenure_months INTEGER NOT NULL,
  declared_monthly_revenue REAL NOT NULL,
  existing_emi REAL NOT NULL DEFAULT 0,
  vintage_years REAL NOT NULL DEFAULT 0,
  purpose TEXT,
  status TEXT NOT NULL DEFAULT 'DRAFT',
  ai_recommendation TEXT,
  decision TEXT,
  decision_by TEXT,
  decision_remarks TEXT,
  decision_at TEXT,
  report_path TEXT,
  email_status TEXT,
  email_detail TEXT,
  run_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  application_id INTEGER NOT NULL,
  original_name TEXT NOT NULL,
  stored_path TEXT NOT NULL,
  ext TEXT,
  detected_format TEXT,
  size INTEGER,
  sha256 TEXT,
  doc_type TEXT,
  confidence REAL,
  uploaded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  application_id INTEGER NOT NULL,
  run_no INTEGER NOT NULL,
  agent_key TEXT NOT NULL,
  phase TEXT,
  status TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  summary TEXT,
  output_json TEXT,
  error TEXT
);
CREATE INDEX IF NOT EXISTS ix_agent_runs_app ON agent_runs(application_id, run_no);
CREATE TABLE IF NOT EXISTS agent_trace(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  application_id INTEGER NOT NULL,
  run_no INTEGER NOT NULL,
  agent_key TEXT NOT NULL,
  ts TEXT NOT NULL,
  message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_trace_app ON agent_trace(application_id, run_no);
CREATE TABLE IF NOT EXISTS a2a_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  application_id INTEGER NOT NULL,
  run_no INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  ts TEXT NOT NULL,
  sender TEXT NOT NULL,
  receiver TEXT NOT NULL,
  channel TEXT NOT NULL,
  subject TEXT NOT NULL,
  payload_json TEXT
);
CREATE INDEX IF NOT EXISTS ix_a2a_app ON a2a_messages(application_id, run_no);
CREATE TABLE IF NOT EXISTS activity_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  username TEXT,
  action TEXT NOT NULL,
  application_id INTEGER,
  details TEXT
);
CREATE INDEX IF NOT EXISTS ix_activity_ts ON activity_log(ts);
-- Every LLM extraction request (audit) and its validated-or-not answer (cache). Holds only the MASKED
-- answer; the raw document text and the pseudonym map are never stored here.
CREATE TABLE IF NOT EXISTS llm_extractions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cache_key TEXT NOT NULL,
  application_id INTEGER,
  document_id INTEGER,
  provider TEXT NOT NULL,
  model TEXT,
  prompt_version TEXT NOT NULL,
  input_chars INTEGER,
  masked_summary TEXT,
  status TEXT NOT NULL,
  error TEXT,
  response_json TEXT,
  usage_json TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_llm_cache ON llm_extractions(cache_key, status);
"""


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@contextmanager
def conn():
    c = sqlite3.connect(config.DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def query(sql: str, params=()) -> list[dict]:
    with conn() as c:
        return [dict(r) for r in c.execute(sql, params).fetchall()]


def one(sql: str, params=()) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params=()) -> int:
    with conn() as c:
        cur = c.execute(sql, params)
        return cur.lastrowid


def init_db() -> None:
    with conn() as c:
        c.executescript(SCHEMA)
        for u in config.SEED_USERS:
            exists = c.execute("SELECT 1 FROM users WHERE username=?", (u["username"],)).fetchone()
            if not exists:
                c.execute(
                    "INSERT INTO users(username,full_name,email,role,password_hash,created_at) VALUES(?,?,?,?,?,?)",
                    (u["username"], u["full_name"], u["email"], u["role"],
                     generate_password_hash(u["password"]), now()),
                )


def dumps(obj) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False)


def loads(s, default=None):
    if not s:
        return default
    try:
        return json.loads(s)
    except Exception:
        return default
