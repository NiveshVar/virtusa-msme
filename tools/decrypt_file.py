"""Decrypt a file written by the desk (data/uploads/*.enc, data/reports/*.pdf.enc, data/outbox/*.eml.enc,
data/quarantine/*.enc) for an authorised administrator. Needs the same UW_DATA_KEY / data/.data_key as the app.

    python tools/decrypt_file.py data/reports/APP-2026-0001_run1_CAM.pdf.enc  CAM.pdf
Never open a file from data/quarantine on a workstation – it was blocked as malware."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from core.envfile import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
from core import crypto  # noqa: E402

if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    if dst.exists():
        sys.exit(f"{dst} already exists – choose another output name")
    dst.write_bytes(crypto.read_file(src))
    print(f"decrypted {src} -> {dst}")
