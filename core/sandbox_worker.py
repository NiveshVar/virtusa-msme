"""Sandboxed document worker – started ONLY by core/sandbox.py, one process per document.

The parent passes the file's bytes on stdin and a JSON job on argv; the worker answers with one JSON object on
stdout. Inside this process:
  * no secrets: the parent starts it with an empty environment (no API keys, no SMTP password, no data key) and the
    worker never imports the application config, the database or the crypto module;
  * no network: every socket connect / DNS lookup raises PermissionError;
  * resource caps (Linux/macOS): address space, CPU seconds, file size, no core dumps – and the parent kills the
    whole process tree when the wall-clock timeout expires (all platforms);
  * its own throw-away temp folder, deleted by the parent afterwards.
A malicious file that exploits a parser is therefore confined to a process that holds nothing worth stealing and
cannot reach the database, other customers' files or the internet. In production also run the desk as an
unprivileged user inside a container started with --network none for the worker (see README)."""
import json
import sys


def _harden(mem_mb: int, cpu_s: int) -> None:
    import socket

    def _no_network(*_a, **_k):
        raise PermissionError("network access is disabled in the document sandbox")

    socket.socket.connect = _no_network
    socket.socket.connect_ex = _no_network
    socket.socket.sendto = _no_network
    socket.create_connection = _no_network
    socket.getaddrinfo = _no_network
    try:
        import resource
    except ImportError:          # Windows: the parent's wall-clock timeout and process-tree kill still apply
        return
    for lim, val in ((resource.RLIMIT_AS, mem_mb * 1024 * 1024 if mem_mb else None),
                     (resource.RLIMIT_CPU, cpu_s or None),
                     (resource.RLIMIT_FSIZE, 512 * 1024 * 1024),
                     (resource.RLIMIT_CORE, 0)):
        if val is None:
            continue
        try:
            _soft, hard = resource.getrlimit(lim)
            soft = val if hard == resource.RLIM_INFINITY else min(val, hard)
            # CPU: soft limit sends SIGXCPU, a few seconds later the hard limit kills
            new_hard = soft + 5 if (lim == resource.RLIMIT_CPU and hard == resource.RLIM_INFINITY) else (soft if hard == resource.RLIM_INFINITY else hard)
            resource.setrlimit(lim, (soft, new_hard))
        except (ValueError, OSError):
            pass


def main() -> int:
    result_channel = sys.stdout.buffer
    sys.stdout = sys.stderr                   # stray prints from libraries must not corrupt the result
    job = json.loads(sys.argv[1])
    _harden(int(job.get("mem_mb") or 0), int(job.get("cpu_s") or 0))

    import os
    import tempfile
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    sys.path[0] = str(root)                  # replace the script folder (core/) with the project root
    from core.extraction import detect_format, extract_text, inspect_file

    limits = job.get("limits") or {}
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = int(limits.get("max_image_pixels") or 80_000_000)

    ext = "".join(c for c in str(job.get("ext", "")).lower() if c.isalnum())[:5] or "bin"
    data = sys.stdin.buffer.read()
    work = Path(tempfile.mkdtemp(prefix="doc_"))
    f = work / f"document.{ext}"
    f.write_bytes(data)
    fmt = "unknown"
    try:
        fmt = detect_format(f)
        if fmt == "unknown":
            result = {"ok": False, "rejected": True, "format": fmt, "reason": "the file content is not a readable document"}
        else:
            reason = inspect_file(f, fmt, limits)
            if reason:
                result = {"ok": False, "rejected": True, "format": fmt, "reason": reason}
            elif job.get("mode") == "inspect":
                result = {"ok": True, "format": fmt}
            else:
                ex = extract_text(f, fmt)
                result = {"ok": True, "format": fmt, "pages": ex.pages, "method": ex.method,
                          "ocr_conf": ex.ocr_conf, "warnings": ex.warnings}
    except MemoryError:
        result = {"ok": False, "format": fmt, "reason": "the document needed more memory than the sandbox allows"}
    except Exception as e:  # noqa: BLE001 – every failure is reported to the parent, never raised
        result = {"ok": False, "format": fmt, "reason": f"{type(e).__name__}: {e}"[:500]}
    finally:
        try:
            f.unlink()
            os.rmdir(work)
        except OSError:
            pass
    result_channel.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    result_channel.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
