"""User administration for the desk (run on the server by an administrator).

    python tools/manage_users.py list
    python tools/manage_users.py add <username> --name "Full Name" --email a@bank.in --role officer|analyst --branch CHN01
    python tools/manage_users.py password <username>          # prompts for the new password
    python tools/manage_users.py branch <username> <BRANCH>
    python tools/manage_users.py reset-mfa <username>         # lost phone: the user sets up the authenticator again
    python tools/manage_users.py verify-audit                 # recompute the tamper-evident activity-log chain"""
import argparse
import getpass
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from core.envfile import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
from werkzeug.security import generate_password_hash  # noqa: E402

from core import activity_log, db  # noqa: E402


def strong(pw: str) -> str | None:
    if len(pw) < 12:
        return "at least 12 characters"
    if not (re.search(r"[a-z]", pw) and re.search(r"[A-Z]", pw) and re.search(r"\d", pw) and re.search(r"[^A-Za-z0-9]", pw)):
        return "upper- and lower-case letters, a digit and a symbol"
    return None


def ask_password() -> str:
    pw = getpass.getpass("New password: ")
    problem = strong(pw)
    if problem:
        sys.exit(f"Password too weak: use {problem}.")
    if getpass.getpass("Repeat: ") != pw:
        sys.exit("Passwords do not match.")
    return pw


def user_or_exit(name: str) -> dict:
    u = db.one("SELECT * FROM users WHERE username=?", (name.lower(),))
    if not u:
        sys.exit(f"No user '{name}'.")
    return u


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    a = sub.add_parser("add"); a.add_argument("username"); a.add_argument("--name", required=True)
    a.add_argument("--email", required=True); a.add_argument("--role", choices=["officer", "analyst"], required=True)
    a.add_argument("--branch", required=True)
    p = sub.add_parser("password"); p.add_argument("username")
    b = sub.add_parser("branch"); b.add_argument("username"); b.add_argument("branch")
    m = sub.add_parser("reset-mfa"); m.add_argument("username")
    sub.add_parser("verify-audit")
    args = ap.parse_args()
    db.init_db()
    if args.cmd == "list":
        for u in db.query("SELECT username, full_name, role, branch, totp_enabled FROM users ORDER BY branch, username"):
            print(f"{u['username']:<16} {u['role']:<8} {u['branch']:<10} 2FA {'on ' if u['totp_enabled'] else 'off'}  {u['full_name']}")
    elif args.cmd == "add":
        name = args.username.lower()
        if not re.fullmatch(r"[a-z0-9._-]{3,32}", name):
            sys.exit("Username: 3-32 characters, letters, digits, . _ -")
        if db.one("SELECT 1 FROM users WHERE username=?", (name,)):
            sys.exit(f"User '{name}' already exists.")
        pw = ask_password()
        db.execute("INSERT INTO users(username,full_name,email,role,branch,password_hash,created_at) VALUES(?,?,?,?,?,?,?)",
                   (name, args.name, args.email, args.role, args.branch.upper(), generate_password_hash(pw), db.now()))
        activity_log.log("USER_CREATED", "admin-cli", None, f"{name} ({args.role}, branch {args.branch.upper()})")
        print(f"Created {name}.")
    elif args.cmd == "password":
        u = user_or_exit(args.username)
        db.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(ask_password()), u["id"]))
        activity_log.log("PASSWORD_CHANGED", "admin-cli", None, f"Password reset for {u['username']}")
        print("Password changed.")
    elif args.cmd == "branch":
        u = user_or_exit(args.username)
        db.execute("UPDATE users SET branch=? WHERE id=?", (args.branch.upper(), u["id"]))
        activity_log.log("USER_BRANCH_CHANGED", "admin-cli", None, f"{u['username']}: {u['branch']} -> {args.branch.upper()}")
        print(f"{u['username']} moved to branch {args.branch.upper()}.")
    elif args.cmd == "reset-mfa":
        u = user_or_exit(args.username)
        db.execute("UPDATE users SET totp_enabled=0, totp_secret=NULL, totp_last=NULL WHERE id=?", (u["id"],))
        activity_log.log("MFA_RESET", "admin-cli", None, f"Two-factor sign-in reset for {u['username']}")
        print(f"Two-factor sign-in reset for {u['username']}; they will set it up again at next sign-in.")
    elif args.cmd == "verify-audit":
        r = activity_log.verify()
        print(("OK: " if r["ok"] else "TAMPERING DETECTED: ") + r["reason"])
        sys.exit(0 if r["ok"] else 2)
