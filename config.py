"""Central configuration. Everything can be overridden with environment variables
(see .env.example). Policy numbers are ILLUSTRATIVE demo values, not a real bank policy."""
import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("UW_DATA_DIR", BASE_DIR / "data"))
UPLOAD_DIR = DATA_DIR / "uploads"
REPORT_DIR = DATA_DIR / "reports"
OUTBOX_DIR = DATA_DIR / "outbox"
DB_PATH = DATA_DIR / "underwriting.db"
FONT_DIR = BASE_DIR / "assets" / "fonts"

for _d in (DATA_DIR, UPLOAD_DIR, REPORT_DIR, OUTBOX_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def _secret_key() -> str:
    env = os.getenv("UW_SECRET_KEY")
    if env:
        return env
    f = DATA_DIR / ".secret_key"
    if f.exists():
        return f.read_text().strip()
    key = secrets.token_hex(32)
    f.write_text(key)
    try:
        f.chmod(0o600)
    except OSError:
        pass
    return key


SECRET_KEY = _secret_key()
BASE_URL = os.getenv("UW_BASE_URL", "http://localhost:5000")

# ---- uploads -------------------------------------------------------------
ALLOWED_EXTENSIONS = {
    "pdf", "doc", "docx", "rtf", "odt", "txt", "csv", "xls", "xlsx", "ods",
    "png", "jpg", "jpeg", "tif", "tiff", "bmp", "webp", "gif",
}
MAX_FILE_MB = 20
MAX_FILES_PER_APPLICATION = 25
QUARANTINE_DIR = DATA_DIR / "quarantine"          # infected uploads, kept encrypted for the security team
QUARANTINE_DIR.mkdir(parents=True, exist_ok=True)


def _flag(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


# Structural limits checked before any parser opens a file (see core/extraction.inspect_file)
FILE_LIMITS = {
    "max_pdf_pages": int(os.getenv("UW_MAX_PDF_PAGES", "150")),
    "max_image_pixels": int(os.getenv("UW_MAX_IMAGE_PIXELS", "80000000")),
    "max_image_frames": int(os.getenv("UW_MAX_IMAGE_FRAMES", "30")),
    "max_unzipped_mb": int(os.getenv("UW_MAX_UNZIPPED_MB", "150")),
    "max_zip_entries": int(os.getenv("UW_MAX_ZIP_ENTRIES", "2000")),
    "max_zip_ratio": int(os.getenv("UW_MAX_ZIP_RATIO", "200")),
}

# Every untrusted file is parsed in a separate, locked-down worker process (core/sandbox.py)
SANDBOX = {
    "enabled": _flag("UW_SANDBOX", "1"),                          # 0 only for debugging
    "timeout_s": float(os.getenv("UW_SANDBOX_TIMEOUT_S", "120")),  # per document; slower → stopped, human review
    "mem_mb": int(os.getenv("UW_SANDBOX_MEM_MB", "2048")),         # address-space cap (Linux/macOS)
}

# Antivirus: ClamAV daemon (clamd) or command-line scanner. mode: auto | clamd | clamscan | off
AV = {
    "mode": os.getenv("UW_AV_MODE", "auto").strip().lower(),
    "required": _flag("UW_AV_REQUIRED", "0"),     # 1 = refuse uploads when no scanner is reachable (set in production)
    "clamd_host": os.getenv("UW_CLAMD_HOST", "127.0.0.1"),
    "clamd_port": int(os.getenv("UW_CLAMD_PORT", "3310")),
    "clamd_socket": os.getenv("UW_CLAMD_SOCKET", ""),            # unix socket path, used instead of host/port if set
    "clamscan": os.getenv("UW_CLAMSCAN", ""),                    # path to clamdscan / clamscan executable
    "timeout_s": float(os.getenv("UW_AV_TIMEOUT_S", "120")),
}

# ---- sign-in, sessions, retention -------------------------------------------
SECURITY = {
    "idle_timeout_min": int(os.getenv("UW_IDLE_TIMEOUT_MIN", "30")),     # signed out after this long without activity
    "session_max_hours": int(os.getenv("UW_SESSION_MAX_HOURS", "8")),
    "cookie_secure": _flag("UW_COOKIE_SECURE", "0"),                       # 1 when served over HTTPS (adds HSTS)
    "enforce_mfa": _flag("UW_ENFORCE_MFA", "0"),                           # 1 = every user must set up an authenticator
    "lockout_attempts": int(os.getenv("UW_LOCKOUT_ATTEMPTS", "5")),
    "lockout_minutes": int(os.getenv("UW_LOCKOUT_MINUTES", "10")),
    "mfa_issuer": os.getenv("UW_MFA_ISSUER", "MSME Underwriting Desk"),
}
# Documents, CAMs, e-mails and extracted data of DECIDED applications are erased after this many days
# (python tools/purge_expired.py, run daily). The decision record and the audit log are kept. 0 = never.
RETENTION_DAYS = int(os.getenv("UW_RETENTION_DAYS", "365"))
# page shown after sign-in: "workbench" (full agent view, for demos and auditors) or "desk" (plain view for daily users)
HOME_VIEW = "desk" if os.getenv("UW_HOME", "workbench").strip().lower() == "desk" else "workbench"
# The CAM holds personal data: by default the e-mail carries only a link to the desk (login required).
EMAIL_ATTACH_CAM = _flag("UW_EMAIL_ATTACH_CAM", "0")

# ---- demo pacing (seconds between visible stages; 0 disables) -------------
STEP_DELAY = float(os.getenv("UW_STEP_DELAY", "0.8"))

# ---- ILLUSTRATIVE credit policy -------------------------------------------
# Where each number comes from (a bank replaces these with its Board-approved credit policy):
#   [REG]  regulation / official rule        [PRACTICE] common Indian bank / NBFC practice, value chosen by us
#   [OURS] our own design choice, to be calibrated on the bank's loan history
POLICY = {
    "min_vintage_years": 2,            # [PRACTICE] typical minimum business age in MSME loan schemes
    "min_dscr": 1.25,                  # [PRACTICE] term-loan DSCR floor; bank policies commonly use 1.2–1.5. Not an RBI number
    "max_loan_amount": 5_000_000,      # [OURS] demo ceiling for this desk's delegated authority
    "min_statement_months": 6,         # [PRACTICE] banks usually ask for 6–12 months of statements
    "revenue_variance_flag": 0.20,     # [OURS] declared vs bank-evidenced gap that triggers A2A investigation
    "large_txn_floor": 100_000,        # [OURS] amounts below this are never treated as "unusual large"
    "cash_structuring_band": (40_000, 49_999),   # [REG] Income-tax Rule 114B: PAN is mandatory for cash deposits above ₹50,000
    "indicative_rate": 12.5,           # [OURS] used by Risk agent for the proposed-EMI part of DSCR
    "default_tenure_months": 60,
    "rate_bands": {                    # [OURS] annual % by risk category (min, max). Real pricing: RBI requires floating-rate
                                       # MSME loans to be linked to an external benchmark (EBLR = repo-linked) + a risk spread
        "Low": (10.5, 11.75),
        "Medium": (12.0, 13.5),
        "High": (14.0, 16.0),
    },
    "stress_revenue_drop": 0.20,       # [PRACTICE] sensitivity test; purchases fall with sales, other costs stay fixed
    "risk_amount_cap": {"Low": 1.0, "Medium": 1.0, "High": 0.6},   # [OURS] share of the request a risk grade may support
}

# ---- optional LLM fallback for document extraction -------------------------
# Python parsers always run first. Only when they cannot extract a document is masked text sent to the
# LLM, and its answer is accepted only after Python re-validates every value against the document.
# One API key serves the whole system. LLM_PROVIDER=none (default) keeps the desk fully offline:
# unextractable documents then go straight to human verification.
#   anthropic → Claude (production; ANTHROPIC_API_KEY)   groq → Groq free tier (testing; GROQ_API_KEY)
#   xai → Grok (XAI_API_KEY)
_LLM_PROVIDER = os.getenv("LLM_PROVIDER", "none").strip().lower()
_LLM_DEFAULT_MODEL = {"anthropic": "claude-haiku-5-5", "xai": "grok-4.3", "groq": "openai/gpt-oss-120b"}
LLM = {
    "provider": _LLM_PROVIDER,                                           # none | anthropic | groq | xai
    "model": (os.getenv("LLM_MODEL") or _LLM_DEFAULT_MODEL.get(_LLM_PROVIDER, "")).strip(),
    "effort": os.getenv("LLM_EFFORT", "medium").strip().lower(),        # Claude only: low | medium | high ("" = model default)
    "api_key": os.getenv("ANTHROPIC_API_KEY", "").strip(),               # empty → Anthropic SDK resolves credentials itself
    "xai_api_key": os.getenv("XAI_API_KEY", "").strip(),
    "xai_base_url": os.getenv("XAI_BASE_URL", "https://api.x.ai/v1").rstrip("/"),
    "groq_api_key": os.getenv("GROQ_API_KEY", "").strip(),
    "groq_base_url": os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/"),
    # Groq's free tier caps tokens per minute (8K for gpt-oss) and counts part of the output reservation,
    # so the defaults are sized to fit a ~100-row statement. Raise them on a paid Groq tier.
    "groq_max_output_tokens": int(os.getenv("GROQ_MAX_OUTPUT_TOKENS", "9000")),
    "groq_reasoning_effort": os.getenv("GROQ_REASONING_EFFORT", "low").strip().lower(),   # gpt-oss: low | medium | high
    "timeout": float(os.getenv("LLM_TIMEOUT", "300")),
    "max_output_tokens": int(os.getenv("LLM_MAX_OUTPUT_TOKENS", "64000")),
    "max_input_chars": int(os.getenv("LLM_MAX_INPUT_CHARS", "150000")),  # larger documents are never truncated: they go to a human
    # plain-English case summary: the LLM only rewords the agents' findings, and Python verifies every answer
    "summary": _flag("UW_AI_SUMMARY", "1"),
}

# ---- mail -----------------------------------------------------------------
SMTP = {
    "host": os.getenv("SMTP_HOST", ""),
    "port": int(os.getenv("SMTP_PORT", "587")),
    "user": os.getenv("SMTP_USER", ""),
    "password": os.getenv("SMTP_PASSWORD", ""),
    "from": os.getenv("SMTP_FROM", os.getenv("SMTP_USER", "underwriting-desk@localhost")),
    "security": os.getenv("SMTP_SECURITY", "starttls").lower(),  # starttls | ssl | none
    "timeout": int(os.getenv("SMTP_TIMEOUT", "20")),
}

# ---- seed users (change passwords via env before any real use) -------------
SEED_USERS = [
    {
        "username": "officer",
        "full_name": "Credit Officer",
        "email": os.getenv("OFFICER_EMAIL", "officer@example.com"),
        "role": "officer",
        "branch": os.getenv("UW_OFFICER_BRANCH", "MAIN"),
        "password": os.getenv("UW_OFFICER_PASSWORD", "Officer@123"),
    },
    {
        "username": "analyst",
        "full_name": "Branch Analyst",
        "email": os.getenv("ANALYST_EMAIL", "analyst@example.com"),
        "role": "analyst",
        "branch": os.getenv("UW_ANALYST_BRANCH", "MAIN"),
        "password": os.getenv("UW_ANALYST_PASSWORD", "Analyst@123"),
    },
]
