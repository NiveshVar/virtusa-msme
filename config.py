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

# ---- demo pacing (seconds between visible stages; 0 disables) -------------
STEP_DELAY = float(os.getenv("UW_STEP_DELAY", "0.8"))

# ---- ILLUSTRATIVE credit policy -------------------------------------------
POLICY = {
    "min_vintage_years": 2,
    "min_dscr": 1.25,
    "max_loan_amount": 5_000_000,
    "min_statement_months": 6,
    "revenue_variance_flag": 0.20,     # declared vs bank-evidenced gap that triggers A2A investigation
    "large_txn_floor": 100_000,        # amounts below this are never treated as "unusual large"
    "cash_structuring_band": (40_000, 49_999),
    "indicative_rate": 12.5,           # used by Risk agent for the proposed-EMI part of DSCR
    "default_tenure_months": 60,
    "rate_bands": {                    # annual % by risk category (min, max)
        "Low": (10.5, 11.75),
        "Medium": (12.0, 13.5),
        "High": (14.0, 16.0),
    },
    "stress_revenue_drop": 0.20,
    "risk_amount_cap": {"Low": 1.0, "Medium": 1.0, "High": 0.6},   # share of the request a risk grade may support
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
        "password": os.getenv("UW_OFFICER_PASSWORD", "Officer@123"),
    },
    {
        "username": "analyst",
        "full_name": "Branch Analyst",
        "email": os.getenv("ANALYST_EMAIL", "analyst@example.com"),
        "role": "analyst",
        "password": os.getenv("UW_ANALYST_PASSWORD", "Analyst@123"),
    },
]
