"""Minimal .env reader shared by run.py and the admin tools (KEY=VALUE, '#' comments). Real environment variables
always win. Must be called BEFORE `import config`. Imports nothing from the application."""
from __future__ import annotations

import os
from pathlib import Path


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.split(" #", 1)[0].split("\t#", 1)[0].strip().strip('"').strip("'")
        if value:                        # an empty KEY= line must not shadow other credential sources
            os.environ.setdefault(key.strip(), value)
