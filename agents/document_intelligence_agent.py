"""Agent 1 – Document Intelligence Agent.

Model / tooling : Tesseract OCR (pytesseract) + pdfplumber + python-docx + openpyxl + regex entity
                  extraction + Verhoeff / PAN / GSTIN validators.
Accepts         : PDF (text or scanned), DOC/DOCX/RTF/ODT, XLS/XLSX/CSV, TXT and images
                  (PNG/JPG/TIFF/BMP/WEBP/GIF). The format is detected from file *content*, not the extension.
Produces        : classified documents, structured fields, de-duplicated bank transactions,
                  statement-integrity check (running-balance continuity).
"""
from __future__ import annotations

import csv
import io
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from agents import llm_fallback
from agents.base import AgentContext, AgentResult, BaseAgent
from core import llm
from core.utils import month_key, parse_amount, parse_date
from core.validators import AADHAAR_RE, GSTIN_RE, PAN_RE, valid_aadhaar, valid_gstin, valid_pan

DOC_LABELS = {
    "bank_statement": "Bank statement",
    "gst_return": "GST return",
    "itr": "ITR",
    "kyc": "KYC document",
    "unclassified": "Unclassified",
}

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
# Classification
# --------------------------------------------------------------------------------------
_KEYWORDS = {
    "bank_statement": [
        r"statement of account", r"account statement", r"opening balance", r"closing balance",
        r"narration", r"withdrawal", r"deposit", r"ifsc", r"account (?:no|number)", r"\bbalance\b",
        r"txn date|transaction date|value date", r"debit", r"credit",
    ],
    "gst_return": [
        r"\bgstr[- ]?[123][ab]?\b", r"\bgstin\b", r"taxable value", r"outward (?:taxable )?supplies",
        r"return period", r"\bigst\b", r"\bcgst\b", r"\bsgst\b", r"goods and services tax",
    ],
    "itr": [
        r"income tax return", r"\bitr[- ]?[1-7]\b", r"assessment year", r"gross total income",
        r"acknowledg(?:e)?ment", r"total income", r"income tax department", r"verification",
        r"business income|profits and gains", r"computation of income",
    ],
    "kyc": [
        r"aadhaar|aadhar", r"unique identification", r"permanent account number",
        r"date of birth|\bdob\b", r"govt\.? of india|government of india", r"\bkyc\b",
        r"udyam", r"identity proof|address proof", r"father'?s name",
    ],
}


def classify(text: str) -> tuple[str, float, dict]:
    low = text.lower()
    scores = {k: sum(1 for p in pats if re.search(p, low)) for k, pats in _KEYWORDS.items()}
    # structural hints
    if len(re.findall(r"^\s*\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}", text, re.M)) >= 5:
        scores["bank_statement"] += 3
    if GSTIN_RE.search(text.upper()):
        scores["gst_return"] += 1
    best = max(scores, key=scores.get)
    total = sum(scores.values()) or 1
    if scores[best] < 3:
        return "unclassified", round(scores[best] / total, 2), scores
    return best, round(scores[best] / total, 2), scores


# --------------------------------------------------------------------------------------
# Field extraction
# --------------------------------------------------------------------------------------
_AMT = r"(?:₹|Rs\.?|INR)?\s*([\d,]+(?:\.\d{1,2})?)"
_DATE_RE = re.compile(
    r"^[\s|]*(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}[- ][A-Za-z]{3}[- ,]*\d{2,4})\b"
)
_MONEY_RE = re.compile(r"(?<![\w,.])(?:\d{1,3}(?:,\d{2,3})+(?:\.\d{1,2})?|\d+\.\d{1,2})(?![\w,])")
_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _after(text: str, label: str, flags=re.I) -> str | None:
    m = re.search(label + r"\s*[:\-–]?\s*([^\n]+)", text, flags)
    return m.group(1).strip(" |:") if m else None


def _amount_after(text: str, label: str) -> float | None:
    m = re.search(r"(?:" + label + r")[^\n\d₹]{0,45}" + _AMT, text, re.I)
    return parse_amount(m.group(1)) if m else None


def _fix_pan(token: str) -> str | None:
    """Repair common OCR confusions in a 10-char PAN candidate."""
    if len(token) != 10:
        return None
    to_digit = {"O": "0", "I": "1", "L": "1", "S": "5", "B": "8", "Z": "2", "G": "6"}
    to_alpha = {v: k for k, v in to_digit.items() if k in "OISBZ"}
    out = []
    for i, ch in enumerate(token):
        if 5 <= i <= 8:
            out.append(to_digit.get(ch, ch))
        else:
            out.append(to_alpha.get(ch, ch))
    cand = "".join(out)
    return cand if valid_pan(cand) else None


def parse_bank_statement(text: str, source: str) -> dict:
    lines = [ln.rstrip() for ln in text.splitlines()]
    opening = _amount_after(text, r"opening\s+balance|balance\s+(?:b/?f|brought\s+forward)")
    closing = _amount_after(text, r"closing\s+balance")
    holder = _after(text, r"(?:account\s+(?:holder|name)|customer\s+name|name\s+of\s+(?:the\s+)?account\s+holder|a/c\s+name)")
    acct = _after(text, r"account\s+(?:no|number)\.?")
    ifsc = re.search(r"\b[A-Z]{4}0[A-Z0-9]{6}\b", text.upper())
    bank_name = None
    m = re.search(r"([A-Za-z&. ]{2,40}\bbank\b(?: of [A-Za-z]+)?(?: ltd\.?| limited)?)", "\n".join(lines[:15]), re.I)
    if m:
        bank_name = m.group(1).strip().title().replace("Hdfc", "HDFC").replace("Sbi", "SBI").replace("Icici", "ICICI")
    period = re.search(
        r"(?:period|from)\s*[:\-]?\s*(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{1,2}[- ][A-Za-z]{3}[- ]\d{2,4})\s*(?:to|-|–)\s*"
        r"(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{1,2}[- ][A-Za-z]{3}[- ]\d{2,4})", text, re.I)

    txns: list[dict] = []
    skip_cont = re.compile(r"page|statement|balance|total|summary|ifsc|branch|customer|account|generated|opening|closing", re.I)
    for ln in lines:
        m = _DATE_RE.match(ln)
        if not m:
            if txns and ln.strip() and len(ln.strip()) < 60 and not skip_cont.search(ln) \
                    and not _MONEY_RE.search(ln) and not txns[-1].get("_closed"):
                txns[-1]["description"] += " " + ln.strip()
            continue
        d = parse_date(re.sub(r"[ ,]+", " ", m.group(1)).strip()) or parse_date(m.group(1).replace(" ", "-"))
        if not d:
            continue
        rest = ln[m.end():]
        v = _DATE_RE.match(rest)           # optional value-date column
        if v:
            rest = rest[v.end():]
        amts = list(_MONEY_RE.finditer(rest))
        if len(amts) == 1 and re.search(r"b/?f|brought|opening", rest, re.I) and opening is None:
            opening = parse_amount(amts[0].group(0))
            continue
        if len(amts) < 2:
            continue
        bal = parse_amount(amts[-1].group(0))
        amt = parse_amount(amts[-2].group(0))
        desc = rest[: amts[-2].start()].strip(" |-\t")
        # the CR/DR marker must sit between the amount and the balance (or right after the amount),
        # otherwise a narration like "NEFT-CR-ABC" would be mistaken for it
        tail = rest[amts[-2].end():]
        mk = re.search(r"\b(CR|DR)\b", tail, re.I)
        txns.append({"date": d.isoformat(), "description": re.sub(r"\s+", " ", desc), "amount": amt,
                     "balance": bal, "marker": mk.group(1).upper() if mk else None, "source": source})
    return {"opening_balance": opening, "closing_balance": closing,
            "account_holder": re.split(r"\s{3,}|\s{2,}(?=[A-Z][a-z]+\s*:)", holder)[0].strip() if holder else None,
            "account_no": acct, "ifsc": ifsc.group(0) if ifsc else None, "bank_name": bank_name,
            "period_start": parse_date(period.group(1)).isoformat() if period and parse_date(period.group(1)) else None,
            "period_end": parse_date(period.group(2)).isoformat() if period and parse_date(period.group(2)) else None,
            "transactions": txns}


_CR_HINT = re.compile(r"\b(upi[/-]?cr|neft[/-]?cr|imps[/-]?cr|rtgs[/-]?cr|by\s|deposit|dep\b|credit|received|inward|cr\b)", re.I)
_DR_HINT = re.compile(r"\b(upi[/-]?dr|neft[/-]?dr|imps[/-]?dr|rtgs[/-]?dr|to\s|atm|chq|cheque|pos\b|debit|paid|payment|emi|dr\b|withdraw)", re.I)


def resolve_directions(txns: list[dict], opening: float | None) -> dict:
    """Assign credit/debit from running-balance deltas (the only unambiguous signal in a
    plain-text statement) and verify every row's continuity. Rows that break continuity are
    reported – that is the statement-integrity check."""
    prev = opening
    mismatches, checked = [], 0
    for i, t in enumerate(txns):
        direction, ok = None, None
        if prev is not None:
            delta = t["balance"] - prev
            if abs(abs(delta) - t["amount"]) <= 1.01:
                direction, ok = ("credit" if delta > 0 else "debit"), True
            else:
                ok = False
        if direction is None:
            if t.get("marker"):
                direction = "credit" if t["marker"] == "CR" else "debit"
            elif _CR_HINT.search(t["description"]) and not _DR_HINT.search(t["description"]):
                direction = "credit"
            elif _DR_HINT.search(t["description"]):
                direction = "debit"
            else:
                direction = "debit"
        if ok is not None:
            checked += 1
            if not ok:
                mismatches.append({"index": i, "date": t["date"], "description": t["description"],
                                   "amount": t["amount"], "balance": t["balance"],
                                   "expected_balance": round(prev + (t["amount"] if direction == "credit" else -t["amount"]), 2)})
        t["direction"] = direction
        t["balance_ok"] = ok
        prev = t["balance"]
    return {"checked": checked, "mismatches": mismatches, "ok": not mismatches}


def parse_gst(text: str) -> dict:
    up = text.upper()
    gstins = sorted(set(GSTIN_RE.findall(up)))
    legal = _after(text, r"legal\s+name(?:\s+of\s+(?:the\s+)?registered\s+person)?")
    trade = _after(text, r"trade\s+name")
    monthly: dict[str, float] = {}
    for ln in text.splitlines():
        m = re.match(r"^[\s|]*([A-Za-z]{3})[a-z]*[- /,]*(\d{2,4})\b(.*)$", ln)
        mm = re.match(r"^[\s|]*(\d{2})[-/](\d{4})\b(.*)$", ln) if not m else None
        if m and m.group(1).lower() in _MONTHS:
            mon, yr, rest = _MONTHS[m.group(1).lower()], int(m.group(2)), m.group(3)
        elif mm and 1 <= int(mm.group(1)) <= 12:
            mon, yr, rest = int(mm.group(1)), int(mm.group(2)), mm.group(3)
        else:
            continue
        if yr < 100:
            yr += 2000
        amts = [parse_amount(a.group(0)) for a in _MONEY_RE.finditer(rest)]
        if amts:
            monthly[f"{yr:04d}-{mon:02d}"] = amts[0]
    total = _amount_after(text, r"(?:total|aggregate)\s+(?:taxable\s+value|turnover|outward\s+taxable\s+supplies)")
    tax_paid = _amount_after(text, r"total\s+tax\s+(?:paid|payable)")
    period = (f"{min(monthly)} → {max(monthly)}" if monthly else None)
    annual = sum(monthly.values()) if len(monthly) >= 3 else (total or sum(monthly.values()) or None)
    return {
        "gstin": gstins[0] if gstins else None, "all_gstins": gstins,
        "gstin_valid": valid_gstin(gstins[0]) if gstins else False,
        "legal_name": legal, "trade_name": trade, "period": period,
        "monthly_turnover": monthly, "months_covered": len(monthly),
        "annual_turnover": annual, "total_tax_paid": tax_paid,
    }


def parse_itr(text: str) -> dict:
    up = text.upper()
    pans = [p for p in PAN_RE.findall(up) if valid_pan(p)]
    ay = re.search(r"(?:assessment\s*year|\bA\.?Y\.?)\s*[:\-]?\s*(20\d{2})\s*[-–]\s*(\d{2,4})", text, re.I)
    ay_s = None
    if ay:
        ay_s = f"{ay.group(1)}-{ay.group(2)[-2:]}"
    name = _after(text, r"(?:name\s+of\s+(?:the\s+)?assessee|assessee\s+name|name)")
    return {
        "pan": pans[0] if pans else None, "name": name, "assessment_year": ay_s,
        "turnover": _amount_after(text, r"(?:total\s+turnover|gross\s+receipts|gross\s+turnover|turnover(?:\s*/\s*gross\s+receipts)?)"),
        "gross_total_income": _amount_after(text, r"gross\s+total\s+income"),
        "total_income": _amount_after(text, r"(?<!gross )total\s+income"),
        "net_profit": _amount_after(text, r"net\s+profit"),
        "tax_paid": _amount_after(text, r"(?:total\s+)?tax(?:es)?\s+paid"),
        "ack_no": (re.search(r"acknowledg(?:e)?ment\s*(?:no\.?|number)?\s*[:\-]?\s*(\d{10,15})", text, re.I) or [None, None])[1],
    }


def parse_kyc(text: str) -> dict:
    up = text.upper()
    pan = None
    for p in PAN_RE.findall(up):
        if valid_pan(p):
            pan = p
            break
    if not pan:  # OCR repair attempt
        for tok in re.findall(r"\b[A-Z0-9]{10}\b", up):
            fixed = _fix_pan(tok)
            if fixed:
                pan = fixed
                break
    pan_any = pan or (PAN_RE.findall(up) or [None])[0]
    aadhaar_full, aadhaar_ok = None, False
    for m in AADHAAR_RE.finditer(text):
        cand = "".join(m.groups())
        if valid_aadhaar(cand):
            aadhaar_full, aadhaar_ok = cand, True
            break
        aadhaar_full = aadhaar_full or cand
    name = None
    for ln in text.splitlines():
        m = re.match(r"^[\s|]*(?<!father's )(?<!father )name\s*[:\-–]\s*(.+)$", ln, re.I)
        if m and "father" not in ln.lower() and "business" not in ln.lower():
            name = m.group(1).strip(" |"); break
    if not name and "INCOME TAX DEPARTMENT" in up:
        stop = re.compile(r"GOVT|INDIA|PERMANENT|ACCOUNT|NUMBER|CARD|FATHER|DEPARTMENT|SIGNATURE|DATE", re.I)
        seen = False
        for ln in text.splitlines():
            if "INCOME TAX DEPARTMENT" in ln.upper():
                seen = True; continue
            if seen and re.fullmatch(r"[A-Z][A-Z .]{4,}", ln.strip()) and not stop.search(ln):
                name = ln.strip(); break
    dob = re.search(r"(?:dob|date\s+of\s+birth|birth\s+date)\s*[:/\-]?\s*(\d{1,2}[-/.]\d{1,2}[-/.]\d{4})", text, re.I)
    udyam = re.search(r"UDYAM-[A-Z]{2}-\d{2}-\d{7}", up)
    return {
        "name": name, "dob": dob.group(1) if dob else None,
        "pan": pan_any, "pan_valid": bool(pan),
        "aadhaar_masked": f"XXXX XXXX {aadhaar_full[-4:]}" if aadhaar_full else None,
        "aadhaar_valid": aadhaar_ok, "udyam": udyam.group(0) if udyam else None,
    }


# --------------------------------------------------------------------------------------
# The agent
# --------------------------------------------------------------------------------------
def parse_by_type(dtype: str, text: str, source: str) -> dict | None:
    return {"bank_statement": lambda: parse_bank_statement(text, source), "gst_return": lambda: parse_gst(text),
            "itr": lambda: parse_itr(text), "kyc": lambda: parse_kyc(text)}.get(dtype, lambda: None)()


def extraction_gap(dtype: str, parsed: dict | None) -> str | None:
    """Why the Python parsers failed to extract a document, or None when they succeeded.

    A bank statement whose rows were read but whose running balance does NOT reconcile is deliberately
    not a gap: that is a tampering signal for the Compliance / Fraud agents, never something to 're-read'."""
    if dtype == "unclassified" or parsed is None:
        return "the document type could not be recognised"
    if dtype == "bank_statement" and not parsed["transactions"]:
        return "no transaction rows could be read"
    if dtype == "gst_return" and not parsed["monthly_turnover"] and not parsed["annual_turnover"]:
        return "no turnover figures could be read"
    if dtype == "itr" and all(parsed.get(k) is None for k in ("turnover", "total_income", "gross_total_income")):
        return "no income or turnover figures could be read"
    if dtype == "kyc" and not (parsed.get("pan") or parsed.get("aadhaar_masked") or parsed.get("name")):
        return "no identity fields could be read"
    return None


class DocumentIntelligenceAgent(BaseAgent):
    key = "document_intelligence"
    name = "Document Intelligence Agent"
    model = "OCR · Tesseract + pdfplumber + NER rules · validated LLM fallback"
    description = "Reads any uploaded format, classifies each document and extracts structured data."

    def run(self, ctx: AgentContext, **kw) -> AgentResult:
        docs_out = []
        parts: dict[str, list] = {"bank_statement": [], "gst_return": [], "itr": [], "kyc": []}
        warnings_all: list[str] = []
        ai = llm.describe()
        ctx.trace("AI fallback: " + (f"enabled ({ai['model']}) – used only when the rule-based parsers fail" if ai["enabled"]
                                     else "off – documents the parsers cannot read go to human verification"))
        for d in ctx.documents:
            path = Path(d["stored_path"])
            rec = {"id": d["id"], "name": d["original_name"], "size": d["size"], "warnings": [],
                   "extraction": "none", "review": {"required": False, "reasons": []}, "llm": None}

            def needs_review(reason: str, rec=rec) -> None:
                rec["review"]["required"] = True
                rec["review"]["reasons"].append(reason)

            ctx.trace(f"Opening {d['original_name']}")
            try:
                fmt = detect_format(path)
                rec["format"] = fmt
                ex = extract_text(path, fmt)
                rec.update(method=ex.method, pages=len(ex.pages), ocr_confidence=round(ex.ocr_conf, 1) if ex.ocr_conf else None)
                rec["warnings"] += ex.warnings
                text = ex.text
                rec["text_chars"] = len(text.strip())
                if len(text.strip()) < 30:
                    rec.update(type="unclassified", confidence=0.0)
                    rec["warnings"].append("No readable text could be extracted")
                    needs_review("no readable text could be extracted (blank page or unreadable scan)")
                else:
                    dtype, conf, _ = classify(text)
                    rec.update(type=dtype, type_label=DOC_LABELS[dtype], confidence=conf)
                    ctx.trace(f"{d['original_name']}: {fmt.upper()} via {ex.method} → {DOC_LABELS[dtype]} (confidence {conf:.0%})")
                    parsed = parse_by_type(dtype, text, d["original_name"])
                    gap = extraction_gap(dtype, parsed)
                    if gap is None:
                        rec["extraction"] = "parser"
                    elif dtype == "kyc":
                        ctx.trace(f"{d['original_name']}: {gap}; KYC documents are never sent to the AI")
                        needs_review(f"KYC: {gap}; identity documents are never sent to the AI – verify manually")
                        parsed = None
                    else:
                        ctx.trace(f"{d['original_name']}: rule-based parser – {gap}")
                        outcome = llm_fallback.run(text, dtype, gap, parsed, ctx.app, d)
                        rec["llm"] = outcome.as_record()
                        if outcome.attempted:
                            ctx.trace(f"{d['original_name']}: masked ({outcome.meta.get('masked_summary')}) and sent "
                                      f"{outcome.meta.get('input_chars', 0):,} characters to {outcome.meta.get('model')}"
                                      + (" [cached answer]" if outcome.meta.get("cached") else ""))
                        if outcome.accepted:
                            dtype, parsed = outcome.doc_type, outcome.parsed
                            rec.update(type=dtype, type_label=DOC_LABELS[dtype], extraction="ai_assisted")
                            ctx.trace(f"{d['original_name']}: AI answer accepted – every value found in the document and validated")
                        else:
                            parsed = None
                            for r in outcome.reasons:
                                needs_review(r)
                            if rec["type"] != "unclassified":
                                needs_review(f"rule-based parser: {gap}")
                            ctx.trace(f"{d['original_name']}: not extracted → human verification ({outcome.reasons[0] if outcome.reasons else gap})")
                    if parsed is not None:
                        if dtype == "bank_statement":
                            rec["fields"] = {k: v for k, v in parsed.items() if k != "transactions"}
                            rec["fields"]["transaction_rows"] = len(parsed["transactions"])
                        else:
                            rec["fields"] = parsed
                        parts[dtype].append(parsed)
            except Exception as e:
                rec.update(type="unclassified", type_label=DOC_LABELS["unclassified"], confidence=0.0, extraction="none")
                rec["warnings"].append(f"Could not process: {e}")
                needs_review(f"the file could not be processed ({e})")
                ctx.trace(f"{d['original_name']}: FAILED – {e}")
            rec.setdefault("type_label", DOC_LABELS.get(rec.get("type", "unclassified")))
            docs_out.append(rec)
        bank_parts, gst_parts, itr_parts, kyc_parts = (parts[k] for k in ("bank_statement", "gst_return", "itr", "kyc"))

        # duplicates by content hash
        seen: dict[str, str] = {}
        for d, rec in zip(ctx.documents, docs_out):
            h = d.get("sha256")
            if h in seen:
                rec["warnings"].append(f"Duplicate of {seen[h]}")
            elif h:
                seen[h] = d["original_name"]

        consolidated = {
            "bank": self._merge_bank(bank_parts, ctx),
            "gst": self._merge_gst(gst_parts),
            "itr": self._merge_itr(itr_parts),
            "kyc": self._merge_kyc(kyc_parts),
        }
        present = {r.get("type") for r in docs_out if r["extraction"] in ("parser", "ai_assisted")}
        missing = [t for t in ("bank_statement", "gst_return", "itr", "kyc") if t not in present]
        for r in docs_out:
            warnings_all += [f"{r['name']}: {w}" for w in r["warnings"]]
        bank = consolidated["bank"]
        review = [r for r in docs_out if r["review"]["required"]]
        ai_used = [r for r in docs_out if r["extraction"] == "ai_assisted"]
        for r in review:
            warnings_all.append(f"{r['name']}: needs human verification – " + "; ".join(r["review"]["reasons"]))
        summary = (f"{len(docs_out)} document(s) read · "
                   f"{bank.get('transaction_count', 0)} transactions extracted · "
                   f"missing: {', '.join(missing) if missing else 'none'}"
                   + (f" · {len(ai_used)} AI-assisted" if ai_used else "")
                   + (f" · {len(review)} need human verification" if review else ""))
        status = "ok" if not missing and not warnings_all else "degraded"
        ev = []
        for r in docs_out:
            if r["extraction"] in ("parser", "ai_assisted"):
                how = "AI-assisted extraction, validated against the document" if r["extraction"] == "ai_assisted" else r["method"]
                ev.append({"ref": f"DOC-{r['id']}", "doc": r["name"], "note": f"{r['type_label']} ({r['format'].upper()}, {how})"})
        return AgentResult(data={"documents": docs_out, "consolidated": consolidated, "missing_types": missing,
                                 "warnings": warnings_all, "ai_fallback": ai,
                                 "needs_review": [{"id": r["id"], "name": r["name"], "reasons": r["review"]["reasons"]} for r in review]},
                           summary=summary, status=status, evidence=ev)

    # ---- consolidation ---------------------------------------------------------------
    def _merge_bank(self, parts: list[dict], ctx: AgentContext) -> dict:
        if not parts:
            return {"available": False, "transactions": [], "transaction_count": 0}
        txns, seen = [], set()
        integrity_total = {"checked": 0, "mismatches": [], "ok": True}
        for p in parts:
            res = resolve_directions(p["transactions"], p["opening_balance"])
            integrity_total["checked"] += res["checked"]
            integrity_total["mismatches"] += res["mismatches"]
            for t in p["transactions"]:
                key = (t["date"], round(t["amount"], 2), round(t["balance"], 2), t["description"][:20])
                if key in seen:
                    continue
                seen.add(key)
                txns.append(t)
        integrity_total["ok"] = not integrity_total["mismatches"]
        txns.sort(key=lambda t: t["date"])
        for i, t in enumerate(txns, 1):
            t["id"] = f"T{i:03d}"
            t.pop("marker", None)
        main = max(parts, key=lambda p: len(p["transactions"]))
        dates = [t["date"] for t in txns]
        ctx.trace(f"Merged {len(txns)} unique transactions; balance continuity "
                  f"{'verified' if integrity_total['ok'] else 'BROKEN at ' + str(len(integrity_total['mismatches'])) + ' row(s)'}")
        return {
            "available": bool(txns), "account_holder": main["account_holder"], "bank_name": main["bank_name"],
            "account_no_masked": ("XXXX" + re.sub(r"\D", "", main["account_no"] or "")[-4:]) if main["account_no"] else None,
            "ifsc": main["ifsc"], "opening_balance": main["opening_balance"], "closing_balance": main["closing_balance"] or (txns[-1]["balance"] if txns else None),
            "period_start": min([p["period_start"] for p in parts if p["period_start"]] + dates[:1]) if dates else None,
            "period_end": max([p["period_end"] for p in parts if p["period_end"]] + dates[-1:]) if dates else None,
            "months_present": sorted({t["date"][:7] for t in txns}),
            "transaction_count": len(txns), "transactions": txns, "integrity": integrity_total,
        }

    @staticmethod
    def _merge_gst(parts):
        if not parts:
            return {"available": False}
        main = dict(parts[0])
        monthly: dict[str, float] = {}
        for p in parts:
            monthly.update(p["monthly_turnover"])
        main["monthly_turnover"] = dict(sorted(monthly.items()))
        main["months_covered"] = len(monthly)
        if len(monthly) >= 3:
            main["annual_turnover"] = sum(monthly.values())
        main["available"] = True
        return main

    @staticmethod
    def _merge_itr(parts):
        if not parts:
            return {"available": False}
        best = sorted(parts, key=lambda p: p.get("assessment_year") or "", reverse=True)[0]
        return {**best, "available": True}

    @staticmethod
    def _merge_kyc(parts):
        if not parts:
            return {"available": False}
        merged: dict = {"available": True}
        for p in parts:
            for k, v in p.items():
                if v and not merged.get(k):
                    merged[k] = v
        merged["aadhaar_valid"] = any(p.get("aadhaar_valid") for p in parts)
        merged["pan_valid"] = any(p.get("pan_valid") for p in parts)
        return merged
