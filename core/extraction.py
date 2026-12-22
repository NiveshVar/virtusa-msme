"""File-format detection and raw text extraction for uploaded documents.

Kept free of app configuration, the database and any secrets so it can run inside the sandboxed document worker
(core/sandbox_worker.py): every parser that touches untrusted bytes (pdfplumber, Pillow/Tesseract, python-docx,
openpyxl, LibreOffice) lives here and is only ever called in that isolated process by the running application."""
from __future__ import annotations

import csv
import io
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from core.utils import parse_amount, parse_date

IMAGE_FORMATS = {"png", "jpeg", "tiff", "bmp", "webp", "gif"}


# --------------------------------------------------------------------------------------
# Format detection & text extraction
# --------------------------------------------------------------------------------------
def detect_format(path: Path) -> str:
    with open(path, "rb") as f:
        head = f.read(4096)
    ext = path.suffix.lower().lstrip(".")
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"\x89PNG"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head.startswith(b"BM") and ext == "bmp":
        return "bmp"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"GIF8"):
        return "gif"
    if head.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(path) as z:
                names = set(z.namelist())
            if "word/document.xml" in names:
                return "docx"
            if "xl/workbook.xml" in names:
                return "xlsx"
            if "content.xml" in names:
                return "ods" if ext == "ods" else "odt"
        except zipfile.BadZipFile:
            return "unknown"
        return "unknown"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "xls" if ext == "xls" else "doc"
    if head.lstrip().startswith(b"{\\rtf"):
        return "rtf"
    try:
        head.decode("utf-8")
        return "csv" if ext == "csv" else "txt"
    except UnicodeDecodeError:
        try:
            head.decode("latin-1")
            if b"\x00" not in head:
                return "csv" if ext == "csv" else "txt"
        except Exception:
            pass
    return "unknown"


@dataclass
class Extraction:
    pages: list[str] = field(default_factory=list)
    method: str = ""
    ocr_conf: float | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(self.pages)


def _ocr_image(img, warnings: list[str]) -> tuple[str, float | None]:
    import pytesseract
    from PIL import ImageOps

    if not shutil.which(pytesseract.pytesseract.tesseract_cmd):   # Windows installer does not add itself to PATH
        win = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
        if win.exists():
            pytesseract.pytesseract.tesseract_cmd = str(win)

    g = ImageOps.grayscale(img)
    if min(g.size) < 1400:
        scale = 2 if min(g.size) >= 700 else 3
        g = g.resize((g.width * scale, g.height * scale))
    g = ImageOps.autocontrast(g)
    cfg = "--oem 3 --psm 6"
    try:
        data = pytesseract.image_to_data(g, config=cfg, output_type=pytesseract.Output.DICT)
        words = [(w, float(c)) for w, c in zip(data["text"], data["conf"]) if w.strip() and float(c) >= 0]
        conf = sum(c for _, c in words) / len(words) if words else None
        lines: dict[tuple, list[tuple[int, str]]] = {}
        for i, w in enumerate(data["text"]):
            if w.strip():
                key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
                lines.setdefault(key, []).append((data["left"][i], w))
        text = "\n".join(" ".join(w for _, w in sorted(v)) for _, v in sorted(lines.items()))
    except Exception as e:  # tesseract hiccup -> plain string mode
        warnings.append(f"OCR detailed mode failed ({e}); used plain mode")
        text, conf = pytesseract.image_to_string(g, config=cfg), None
    if conf is not None and conf < 60:
        warnings.append(f"Low OCR confidence ({conf:.0f}%) – values need human verification")
    return text, conf


def _extract_pdf(path: Path) -> Extraction:
    import pdfplumber

    ex = Extraction(method="pdf-text")
    ocr_confs: list[float] = []
    with pdfplumber.open(path) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            txt = page.extract_text() or ""
            if len(txt.strip()) < 40:  # scanned page -> OCR
                try:
                    img = page.to_image(resolution=220).original
                    txt, conf = _ocr_image(img, ex.warnings)
                    ex.method = "pdf-ocr" if ex.method in ("pdf-text", "pdf-ocr") and i == 1 else "pdf-mixed"
                    if conf is not None:
                        ocr_confs.append(conf)
                except Exception as e:
                    ex.warnings.append(f"Page {i}: scanned page could not be OCR'd ({e})")
            ex.pages.append(txt)
    if ocr_confs:
        ex.ocr_conf = sum(ocr_confs) / len(ocr_confs)
    return ex


def _extract_image(path: Path) -> Extraction:
    from PIL import Image, ImageSequence

    ex = Extraction(method="image-ocr")
    confs = []
    with Image.open(path) as im:
        for frame in ImageSequence.Iterator(im):
            txt, conf = _ocr_image(frame.convert("RGB"), ex.warnings)
            ex.pages.append(txt)
            if conf is not None:
                confs.append(conf)
    ex.ocr_conf = sum(confs) / len(confs) if confs else None
    return ex


def _convert_with_libreoffice(path: Path, target: str) -> Path:
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    if not exe:
        raise RuntimeError("LibreOffice is required to read legacy .doc/.xls/.rtf/.odt files but is not installed")
    out = Path(tempfile.mkdtemp(prefix="uw_conv_"))
    profile = Path(tempfile.mkdtemp(prefix="uw_lo_"))
    subprocess.run(
        [exe, f"-env:UserInstallation=file://{profile}", "--headless", "--convert-to", target,
         "--outdir", str(out), str(path)],
        check=True, capture_output=True, timeout=120,
    )
    produced = list(out.glob(f"*.{target}"))
    if not produced:
        raise RuntimeError("LibreOffice produced no output")
    return produced[0]


def _docx_text(path: Path) -> list[str]:
    import docx

    d = docx.Document(str(path))
    lines: list[str] = []
    # preserve document order of paragraphs and tables
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    for child in d.element.body.iterchildren():
        if child.tag.endswith("}p"):
            t = Paragraph(child, d).text.strip()
            if t:
                lines.append(t)
        elif child.tag.endswith("}tbl"):
            tbl = Table(child, d)
            rows = [[c.text.strip() for c in r.cells] for r in tbl.rows]
            lines.extend(_rows_to_lines(rows))
    return ["\n".join(lines)]


def _fmt_cell(v) -> str:
    if v is None:
        return ""
    if hasattr(v, "strftime"):
        return v.strftime("%d-%m-%Y")
    if isinstance(v, float):
        return f"{v:.2f}"
    return str(v).strip()


def _rows_to_lines(rows: list[list]) -> list[str]:
    """Turn table rows into text lines. If a bank-statement header (date + balance + debit/credit
    columns) is found, emit explicit CR/DR markers so direction never has to be guessed."""
    rows = [[_fmt_cell(c) for c in r] for r in rows]
    hdr_idx, cols = None, {}
    for i, r in enumerate(rows[:20]):
        low = [c.lower() for c in r]
        if any("date" in c for c in low) and any("balance" in c for c in low):
            def find(*keys):
                for j, c in enumerate(low):
                    if any(k in c for k in keys):
                        return j
                return None
            cols = {
                "date": find("date"), "desc": find("narration", "description", "particular", "remark"),
                "debit": find("debit", "withdraw"), "credit": find("credit", "deposit"),
                "balance": find("balance"),
            }
            if cols["debit"] is not None and cols["credit"] is not None:
                hdr_idx = i
            break
    lines = []
    for i, r in enumerate(rows):
        if hdr_idx is not None and i > hdr_idx:
            def cell(k):
                j = cols.get(k)
                return r[j] if j is not None and j < len(r) else ""
            d, cr, db_, bal = cell("date"), parse_amount(cell("credit")), parse_amount(cell("debit")), parse_amount(cell("balance"))
            if parse_date(d) and bal is not None and (cr or db_):
                amt, mk = (cr, "CR") if cr else (db_, "DR")
                lines.append(f"{d} {cell('desc')} {amt:.2f} {mk} {bal:.2f}")
                continue
        line = "  ".join(c for c in r if c)
        if line:
            lines.append(line)
    return lines


def _extract_xlsx(path: Path) -> Extraction:
    import openpyxl

    ex = Extraction(method="spreadsheet")
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    for ws in wb.worksheets:
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        ex.pages.append("\n".join(_rows_to_lines(rows)))
    return ex


def extract_text(path: Path, fmt: str) -> Extraction:
    if fmt == "pdf":
        return _extract_pdf(path)
    if fmt in IMAGE_FORMATS:
        return _extract_image(path)
    if fmt == "docx":
        return Extraction(pages=_docx_text(path), method="docx")
    if fmt in ("doc", "rtf", "odt"):
        conv = _convert_with_libreoffice(path, "docx")
        ex = Extraction(pages=_docx_text(conv), method=f"{fmt}→docx (LibreOffice)")
        return ex
    if fmt == "xlsx":
        return _extract_xlsx(path)
    if fmt in ("xls", "ods"):
        conv = _convert_with_libreoffice(path, "xlsx")
        ex = _extract_xlsx(conv)
        ex.method = f"{fmt}→xlsx (LibreOffice)"
        return ex
    if fmt == "csv":
        raw = path.read_bytes().decode("utf-8", errors="replace")
        rows = list(csv.reader(io.StringIO(raw)))
        return Extraction(pages=["\n".join(_rows_to_lines(rows))], method="csv")
    if fmt == "txt":
        return Extraction(pages=[path.read_bytes().decode("utf-8", errors="replace")], method="text")
    raise ValueError(f"Unsupported or unreadable file format: {fmt}")


# --------------------------------------------------------------------------------------
# Structural safety checks – run before any parser touches the file (inside the sandbox)
# --------------------------------------------------------------------------------------
DEFAULT_LIMITS = {
    "max_pdf_pages": 150,             # longer documents go to a human
    "max_image_pixels": 80_000_000,   # per frame; a 50 MP phone photo passes, a decompression bomb does not
    "max_image_frames": 30,
    "max_unzipped_mb": 150,           # DOCX / XLSX / ODT / ODS are ZIP archives
    "max_zip_entries": 2000,
    "max_zip_ratio": 200,             # uncompressed ÷ compressed, per member larger than 1 MB
}
_PDF_ACTIVE = (b"/JavaScript", b"/JS", b"/Launch", b"/EmbeddedFile", b"/RichMedia", b"/ImportData", b"/SubmitForm")
_OLE_MACRO_MARKERS = ("_VBA_PROJECT".encode("utf-16-le"), "Macros".encode("utf-16-le"), b"VBA_PROJECT")


def _pdf_name_tokens(raw: bytes) -> bytes:
    """Undo #xx escapes in PDF names (/Java#53cript == /JavaScript) so obfuscated names are still seen."""
    import re
    return re.sub(rb"#([0-9A-Fa-f]{2})", lambda m: bytes([int(m.group(1), 16)]), raw)


def _pdf_has_active(obj, depth: int = 0, seen: set | None = None) -> str | None:
    """Walk the parsed object graph (catches names hidden in compressed object streams)."""
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NameObject
    seen = seen if seen is not None else set()
    if depth > 40:
        return None
    if isinstance(obj, IndirectObject):
        key = (obj.idnum, obj.generation)
        if key in seen:
            return None
        seen.add(key)
        obj = obj.get_object()
    if isinstance(obj, DictionaryObject):
        for k, v in obj.items():
            if k in ("/JavaScript", "/JS", "/Launch", "/EmbeddedFiles", "/EmbeddedFile", "/RichMedia", "/AA"):
                return k
            if k == "/S" and isinstance(v, NameObject) and v in ("/JavaScript", "/Launch", "/ImportData", "/SubmitForm"):
                return str(v)
            if k in ("/Parent", "/P"):          # back-pointers: already visited from the top
                continue
            hit = _pdf_has_active(v, depth + 1, seen)
            if hit:
                return hit
    elif isinstance(obj, ArrayObject):
        for v in obj:
            hit = _pdf_has_active(v, depth + 1, seen)
            if hit:
                return hit
    return None


def inspect_file(path: Path, fmt: str, limits: dict | None = None) -> str | None:
    """Return None when the file is safe to parse, else a plain-English reason to refuse it."""
    lim = {**DEFAULT_LIMITS, **(limits or {})}
    if fmt == "pdf":
        from pypdf import PdfReader
        raw = path.read_bytes()
        try:
            reader = PdfReader(io.BytesIO(raw), strict=False)
            if reader.is_encrypted:
                try:
                    if not reader.decrypt(""):
                        return "the PDF is password-protected – upload an unlocked copy"
                except Exception:
                    return "the PDF is password-protected – upload an unlocked copy"
            n = len(reader.pages)
        except Exception as e:
            return f"the PDF structure could not be read safely ({type(e).__name__})"
        if n > lim["max_pdf_pages"]:
            return f"the PDF has {n} pages (limit {lim['max_pdf_pages']})"
        names = _pdf_name_tokens(raw)
        for tok in _PDF_ACTIVE:
            i = names.find(tok)
            while i != -1:                      # whole-name match only (/JS, not /JSomething)
                nxt = names[i + len(tok):i + len(tok) + 1]
                if not (nxt.isalnum() or nxt == b"_"):
                    return f"the PDF contains active content ({tok.decode()}) – scripts, launch actions and attachments are not accepted"
                i = names.find(tok, i + 1)
        try:
            hit = _pdf_has_active(reader.trailer["/Root"])
        except Exception:
            hit = None
        if hit:
            return f"the PDF contains active content ({hit}) – scripts, launch actions and attachments are not accepted"
        return None
    if fmt in IMAGE_FORMATS:
        from PIL import Image
        try:
            with Image.open(path) as im:          # reads the header only
                w, h = im.size
                frames = getattr(im, "n_frames", 1)
        except Exception as e:
            return f"the image could not be read safely ({type(e).__name__})"
        if w * h > lim["max_image_pixels"]:
            return f"the image is {w}×{h} pixels (limit {lim['max_image_pixels'] // 1_000_000} megapixels)"
        if frames > lim["max_image_frames"]:
            return f"the image has {frames} frames (limit {lim['max_image_frames']})"
        return None
    if fmt in ("docx", "xlsx", "odt", "ods"):
        try:
            with zipfile.ZipFile(path) as z:
                infos = z.infolist()
        except Exception as e:
            return f"the archive structure could not be read safely ({type(e).__name__})"
        if len(infos) > lim["max_zip_entries"]:
            return f"the file contains {len(infos)} parts (limit {lim['max_zip_entries']})"
        total = 0
        for i in infos:
            low = i.filename.lower()
            if i.flag_bits & 0x1:
                return "the file is encrypted – upload an unprotected copy"
            if low.endswith("vbaproject.bin") or "/activex/" in low or low.startswith("basic/"):
                return "the file contains macros or ActiveX controls – save it without macros and upload again"
            total += i.file_size
            if i.file_size > 1_000_000 and i.compress_size and i.file_size / i.compress_size > lim["max_zip_ratio"]:
                return "the file expands to an abnormal size when opened (possible zip bomb)"
        if total > lim["max_unzipped_mb"] * 1024 * 1024:
            return f"the file expands to {total // (1024 * 1024)} MB when opened (limit {lim['max_unzipped_mb']} MB)"
        return None
    if fmt in ("doc", "xls"):
        raw = path.read_bytes()
        if any(m in raw for m in _OLE_MACRO_MARKERS):
            return "the file contains macros – save it without macros (or as PDF) and upload again"
        return None
    if fmt == "rtf":
        raw = path.read_bytes()
        if b"\\objdata" in raw or b"\\objupdate" in raw or b"\\objocx" in raw:
            return "the RTF file contains embedded objects – save it as PDF or DOCX and upload again"
        return None
    if fmt in ("csv", "txt"):
        return None
    return "the file type is not supported"
