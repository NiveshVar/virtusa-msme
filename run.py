"""Start the Agentic AI MSME Loan Underwriting Desk.

    python run.py                 # http://127.0.0.1:5000
    UW_HOST=0.0.0.0 UW_PORT=8000 python run.py
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from core.envfile import load_dotenv  # noqa: E402  (must run before config is imported)

load_dotenv(ROOT / ".env")

from web.app import create_app  # noqa: E402

app = create_app()

if __name__ == "__main__":
    host, port = os.getenv("UW_HOST", "127.0.0.1"), int(os.getenv("UW_PORT", "5000"))
    print(f"\n  Underwriting Desk running on http://{host}:{port}")
    from core import llm  # noqa: E402
    ai = llm.describe()
    print("  AI document fallback: " + (f"ON ({ai['model']}) – masked text only, every value re-validated" if ai["enabled"] else "OFF (LLM_PROVIDER=none) – fully offline"))
    import config  # noqa: E402
    from core import antivirus  # noqa: E402
    print(f"  Virus scan: {antivirus.describe()}")
    print(f"  Document sandbox: {'ON' if config.SANDBOX['enabled'] else 'OFF (UW_SANDBOX=0)'} · data at rest: encrypted · "
          f"retention {config.RETENTION_DAYS or 'off'} day(s) · two-factor sign-in {'mandatory' if config.SECURITY['enforce_mfa'] else 'optional'}")
    print("  Demo logins:  officer / Officer@123   ·   analyst / Analyst@123   (override with UW_OFFICER_PASSWORD / UW_ANALYST_PASSWORD)\n")
    try:
        from waitress import serve
        serve(app, host=host, port=port, threads=8)
    except ImportError:
        app.run(host=host, port=port, threaded=True, debug=False)
