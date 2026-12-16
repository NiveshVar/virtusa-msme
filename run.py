"""Start the Agentic AI MSME Loan Underwriting Desk.

    python run.py                 # http://127.0.0.1:5000
    UW_HOST=0.0.0.0 UW_PORT=8000 python run.py
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def load_dotenv(path: Path) -> None:
    """Minimal .env reader (KEY=VALUE, '#' comments). Real environment variables always win.
    Only run.py loads it, so the test-suite never picks up a developer's API key by accident."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.split(" #", 1)[0].split("	#", 1)[0].strip().strip('"').strip("'")
        if value:                        # an empty KEY= line must not shadow other credential sources
            os.environ.setdefault(key.strip(), value)


load_dotenv(ROOT / ".env")

from web.app import create_app  # noqa: E402

app = create_app()

if __name__ == "__main__":
    host, port = os.getenv("UW_HOST", "127.0.0.1"), int(os.getenv("UW_PORT", "5000"))
    print(f"\n  Underwriting Desk running on http://{host}:{port}")
    from core import llm  # noqa: E402
    ai = llm.describe()
    print("  AI document fallback: " + (f"ON ({ai['model']}) – masked text only, every value re-validated" if ai["enabled"] else "OFF (LLM_PROVIDER=none) – fully offline"))
    print("  Demo logins:  officer / Officer@123   ·   analyst / Analyst@123   (override with UW_OFFICER_PASSWORD / UW_ANALYST_PASSWORD)\n")
    try:
        from waitress import serve
        serve(app, host=host, port=port, threads=8)
    except ImportError:
        app.run(host=host, port=port, threaded=True, debug=False)
