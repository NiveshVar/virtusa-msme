"""Virus scan of every upload with ClamAV before anything else touches it.

Engines (config.AV["mode"]):
  clamd     – the ClamAV daemon over TCP (UW_CLAMD_HOST/PORT) or a unix socket (UW_CLAMD_SOCKET), INSTREAM command.
              Fast (signatures stay loaded) – the production choice.
  clamscan  – the clamdscan / clamscan command-line tool (UW_CLAMSCAN or found on PATH / default install folder).
  auto      – clamd if reachable, else clamscan if installed, else "unavailable".
  off       – no scan (status "skipped").
Result: {"status": "clean" | "infected" | "unavailable" | "error" | "skipped", "engine": str, "detail": str}.
What happens to a file that is not "clean" is decided by the upload code (infected → quarantine; unavailable/error →
refused when UW_AV_REQUIRED=1, else accepted and marked "not virus-scanned")."""
from __future__ import annotations

import shutil
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path

import config

_CHUNK = 64 * 1024
_WIN_PATHS = (r"C:\Program Files\ClamAV", r"C:\Program Files (x86)\ClamAV")
_daemon_down_until = 0.0         # auto mode: after a refused connection, skip the daemon for a minute


def _result(status: str, engine: str, detail: str) -> dict:
    return {"status": status, "engine": engine, "detail": detail}


def _clamd(data: bytes) -> dict:
    cfg = config.AV
    if cfg["clamd_socket"] and hasattr(socket, "AF_UNIX"):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        target, engine = cfg["clamd_socket"], f"clamd ({cfg['clamd_socket']})"
    else:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        target, engine = (cfg["clamd_host"], cfg["clamd_port"]), f"clamd ({cfg['clamd_host']}:{cfg['clamd_port']})"
    s.settimeout(min(3.0, cfg["timeout_s"]))
    try:
        s.connect(target)
    except OSError as e:
        s.close()
        return _result("unavailable", engine, f"ClamAV daemon not reachable: {e}")
    try:
        s.settimeout(cfg["timeout_s"])
        s.sendall(b"zINSTREAM\0")
        for i in range(0, len(data), _CHUNK):
            chunk = data[i:i + _CHUNK]
            s.sendall(struct.pack("!I", len(chunk)) + chunk)
        s.sendall(struct.pack("!I", 0))
        reply = b""
        while not reply.endswith(b"\0"):
            part = s.recv(4096)
            if not part:
                break
            reply += part
    except OSError as e:
        return _result("error", engine, f"scan failed: {e}")
    finally:
        s.close()
    text = reply.rstrip(b"\0").decode("utf-8", "replace").strip()          # "stream: OK" / "stream: <sig> FOUND"
    if text.endswith("FOUND"):
        return _result("infected", engine, text.split(":", 1)[-1].strip()[:-len("FOUND")].strip())
    if text.endswith("OK"):
        return _result("clean", engine, "no threat found")
    return _result("error", engine, f"unexpected reply: {text[:200]}")


def _scanner_exe() -> str | None:
    if config.AV["clamscan"]:
        return config.AV["clamscan"] if Path(config.AV["clamscan"]).exists() else None
    for name in ("clamdscan", "clamscan"):
        found = shutil.which(name)
        if found:
            return found
    for folder in _WIN_PATHS:
        for name in ("clamdscan.exe", "clamscan.exe"):
            p = Path(folder) / name
            if p.exists():
                return str(p)
    return None


def _clamscan(data: bytes) -> dict:
    exe = _scanner_exe()
    if not exe:
        return _result("unavailable", "clamscan", "ClamAV command-line scanner not installed")
    engine = Path(exe).name
    work = Path(tempfile.mkdtemp(prefix="uw_av_"))
    f = work / "upload.bin"
    try:
        f.write_bytes(data)
        try:
            f.chmod(0o644)       # clamdscan's daemon may run as another user
        except OSError:
            pass
        p = subprocess.run([exe, "--no-summary", str(f)], capture_output=True, timeout=config.AV["timeout_s"])
        out = (p.stdout or b"").decode("utf-8", "replace").strip()
        if p.returncode == 0:
            return _result("clean", engine, "no threat found")
        if p.returncode == 1:
            line = next((ln for ln in out.splitlines() if ln.endswith("FOUND")), "FOUND")
            return _result("infected", engine, line.split(":", 1)[-1].strip()[:-len("FOUND")].strip())
        err = (p.stderr or b"").decode("utf-8", "replace").strip()
        return _result("error", engine, f"scanner error (exit {p.returncode}): {(err or out)[:200]}")
    except subprocess.TimeoutExpired:
        return _result("error", engine, "scan timed out")
    except OSError as e:
        return _result("error", engine, f"scanner could not run: {e}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def scan_bytes(data: bytes) -> dict:
    mode = config.AV["mode"]
    if mode == "off":
        return _result("skipped", "none", "virus scanning is switched off (UW_AV_MODE=off)")
    if mode == "clamd":
        return _clamd(data)
    if mode == "clamscan":
        return _clamscan(data)
    global _daemon_down_until
    if time.time() >= _daemon_down_until:             # auto
        r = _clamd(data)
        if r["status"] != "unavailable":
            return r
        _daemon_down_until = time.time() + 60
    r2 = _clamscan(data)
    if r2["status"] == "unavailable":
        return _result("unavailable", "none", "no ClamAV scanner found (daemon not reachable, command-line tool not installed)")
    return r2


def describe() -> str:
    cfg = config.AV
    if cfg["mode"] == "off":
        return "OFF (UW_AV_MODE=off)"
    daemon = cfg["clamd_socket"] or f"{cfg['clamd_host']}:{cfg['clamd_port']}"
    exe = _scanner_exe()
    return (f"ClamAV ({cfg['mode']}); daemon {daemon}" + (f", scanner {exe}" if exe else ", no command-line scanner")
            + ("; required" if cfg["required"] else "; optional"))
