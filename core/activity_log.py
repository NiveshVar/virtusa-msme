"""Append-only, tamper-evident audit trail shown on the Activity Log page.

Every entry stores prev_hash and hash = HMAC-SHA256(audit key, prev_hash ‖ id ‖ ts ‖ user ‖ action ‖ application ‖
details). Database triggers refuse UPDATE and DELETE, and verify() recomputes the chain: an edited, deleted,
re-ordered or forged entry breaks it from that point on. The HMAC key (UW_AUDIT_KEY) is not stored in the
database, so someone with only database access cannot re-seal a modified log."""
from __future__ import annotations

from core import crypto, db


def log(action: str, username: str | None = None, application_id: int | None = None, details: str = "") -> None:
    ts, user, det = db.now(), username or "system", (details or "")[:2000]
    with db.conn() as c:
        c.execute("BEGIN IMMEDIATE")                   # one writer at a time, so two threads cannot fork the chain
        last = c.execute("SELECT id, hash FROM activity_log ORDER BY id DESC LIMIT 1").fetchone()
        new_id = (last["id"] + 1) if last else 1
        prev = (last["hash"] or "") if last else ""
        h = crypto.audit_mac(prev, [new_id, ts, user, action, application_id, det])
        c.execute("INSERT INTO activity_log(id,ts,username,action,application_id,details,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?)",
                  (new_id, ts, user, action, application_id, det, prev, h))


def verify() -> dict:
    """Recompute the whole chain. {"ok": bool, "entries": n, "broken_at": id | None, "reason": str}."""
    prev, n = "", 0
    with db.conn() as c:
        for r in c.execute(f"SELECT {','.join(db.AUDIT_FIELDS)}, prev_hash, hash FROM activity_log ORDER BY id"):
            n += 1
            if r["prev_hash"] != prev:
                return {"ok": False, "entries": n, "broken_at": r["id"],
                        "reason": f"entry {r['id']} does not follow the entry before it (an entry was removed or inserted)"}
            if r["hash"] != crypto.audit_mac(prev, [r[f] for f in db.AUDIT_FIELDS]):
                return {"ok": False, "entries": n, "broken_at": r["id"], "reason": f"entry {r['id']} was modified after it was written"}
            prev = r["hash"]
    return {"ok": True, "entries": n, "broken_at": None, "reason": f"all {n} entries verified"}


def fetch(application_id: int | None = None, username: str | None = None,
          action: str | None = None, q: str | None = None, limit: int = 500, branch: str | None = None) -> list[dict]:
    sql = ("SELECT a.id, a.ts, a.username, a.action, a.application_id, a.details, p.ref AS app_ref FROM activity_log a "
           "LEFT JOIN applications p ON p.id=a.application_id WHERE 1=1")
    params: list = []
    if branch is not None:
        # a branch sees its own applications' events and its own staff's sign-ins, never another branch's
        sql += (" AND (p.branch=? OR (a.application_id IS NULL AND a.username IN "
                "(SELECT username FROM users WHERE branch=?)))")
        params += [branch, branch]
    if application_id:
        sql += " AND a.application_id=?"
        params.append(application_id)
    if username:
        sql += " AND a.username=?"
        params.append(username)
    if action:
        sql += " AND a.action=?"
        params.append(action)
    if q:
        sql += " AND (a.details LIKE ? OR a.action LIKE ? OR a.username LIKE ?)"
        params += [f"%{q}%"] * 3
    sql += " ORDER BY a.id DESC LIMIT ?"
    params.append(limit)
    return db.query(sql, params)
