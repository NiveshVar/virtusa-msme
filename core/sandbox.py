"""Parent side of the document sandbox: every uploaded file is inspected and parsed in a separate worker process
(core/sandbox_worker.py) that has no secrets, no network, capped resources and a hard time limit.

  inspect_bytes(data, ext)   – at upload: real format + structural safety checks (page / pixel / zip-bomb limits,
                               macros, scripts in PDFs, password protection). Nothing is stored if this fails.
  extract_document(doc_row)  – during underwriting: decrypt the stored file in memory, hand the bytes to a worker,
                               get back plain text. A crash, a timeout or a refusal raises SandboxError, and the
                               Document Intelligence agent sends that document to human review."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import config
from core import crypto
from core.extraction import Extraction, detect_format, extract_text, inspect_file

WORKER = Path(__file__).with_name("sandbox_worker.py")
# Only what the OS, Tesseract and LibreOffice need to start. API keys, SMTP and data keys are never passed.
_ENV_KEEP = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE", "PROGRAMFILES", "PROGRAMFILES(X86)",
             "PROGRAMDATA", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "LANG", "LC_ALL", "TESSDATA_PREFIX",
             "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
MAX_RESULT_BYTES = 64 * 1024 * 1024


class SandboxError(Exception):
    def __init__(self, reason: str, fmt: str | None = None, rejected: bool = False):
        super().__init__(reason)
        self.reason, self.fmt, self.rejected = reason, fmt, rejected


def _kill_tree(p: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, timeout=15)
        else:
            os.killpg(p.pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        p.kill()
    except Exception:
        pass


def _ext_of(name: str | None) -> str:
    return Path(name or "").suffix.lstrip(".").lower()


def _in_process(mode: str, data: bytes, ext: str) -> dict:
    """UW_SANDBOX=0 (debugging only): same checks, same answer, but in this process."""
    work = Path(tempfile.mkdtemp(prefix="uw_nosbx_"))
    try:
        f = work / f"document.{ext or 'bin'}"
        f.write_bytes(data)
        fmt = detect_format(f)
        if fmt == "unknown":
            return {"ok": False, "rejected": True, "format": fmt, "reason": "the file content is not a readable document"}
        reason = inspect_file(f, fmt, config.FILE_LIMITS)
        if reason:
            return {"ok": False, "rejected": True, "format": fmt, "reason": reason}
        if mode == "inspect":
            return {"ok": True, "format": fmt}
        ex = extract_text(f, fmt)
        return {"ok": True, "format": fmt, "pages": ex.pages, "method": ex.method, "ocr_conf": ex.ocr_conf, "warnings": ex.warnings}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "format": None, "reason": f"{type(e).__name__}: {e}"}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run(mode: str, data: bytes, ext: str) -> dict:
    if not config.SANDBOX["enabled"]:
        return _in_process(mode, data, ext)
    timeout = config.SANDBOX["timeout_s"]
    tmp = tempfile.mkdtemp(prefix="uw_sbx_")
    env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    env.update(TMP=tmp, TEMP=tmp, TMPDIR=tmp, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    job = json.dumps({"mode": mode, "ext": ext, "limits": config.FILE_LIMITS,
                      "mem_mb": config.SANDBOX["mem_mb"], "cpu_s": int(timeout) + 5})
    kw = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "cwd": tmp, "env": env}
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kw["start_new_session"] = True          # own process group, so the whole tree can be killed
    try:
        p = subprocess.Popen([sys.executable, "-I", "-B", str(WORKER), job], **kw)
        try:
            out, err = p.communicate(data, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(p)
            try:
                p.communicate(timeout=10)
            except Exception:
                pass
            raise SandboxError(f"processing took longer than {timeout:g} s and was stopped")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if p.returncode != 0 or not out:
        tail = (err or b"").decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        raise SandboxError(f"the document worker stopped unexpectedly (exit code {p.returncode}) {tail[0][:200]}".strip())
    if len(out) > MAX_RESULT_BYTES:
        raise SandboxError("the document produced an abnormally large amount of text")
    try:
        return json.loads(out.decode("utf-8"))
    except ValueError as e:
        raise SandboxError("the document worker returned an unreadable answer") from e


def inspect_bytes(data: bytes, filename: str) -> dict:
    """{"ok": bool, "format": str, "reason": str|None} – never raises for a bad file."""
    try:
        return run("inspect", data, _ext_of(filename))
    except SandboxError as e:
        return {"ok": False, "format": None, "reason": e.reason}


def extract_document(doc: dict) -> tuple[str, Extraction]:
    data = crypto.read_file(Path(doc["stored_path"]))
    res = run("extract", data, _ext_of(doc.get("original_name")) or (doc.get("ext") or ""))
    if not res.get("ok"):
        raise SandboxError(res.get("reason") or "the file could not be read", res.get("format"), bool(res.get("rejected")))
    return res["format"], Extraction(pages=list(res.get("pages") or []), method=res.get("method") or "",
                                     ocr_conf=res.get("ocr_conf"), warnings=list(res.get("warnings") or []))
