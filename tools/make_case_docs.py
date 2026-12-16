"""Generate a consistent, fictitious document set for ANY application you create in the UI.

    python tools/make_case_docs.py --applicant "Nivesh" --business "G3" --declared 600000 --emi 49988

Writes to sample_documents/<business>_<applicant>/:
    bank_statement.pdf          6-month statement whose credits match the declared revenue (rule-based parser reads it)
    gst_return.docx             GSTR-3B summary for the same months
    itr_acknowledgement.pdf     ITR-4 acknowledgement for the last financial year
    kyc_pan_aadhaar.pdf         PAN + Aadhaar details as a text PDF (readable without Tesseract)
    ai_fallback_demo/bank_statement_register.txt
                                the SAME statement in a layout the rule-based parser cannot read – upload it INSTEAD
                                of bank_statement.pdf to watch the LLM fallback (masking → AI → validation)

Use --scenario mismatch to add a large round-trip credit and declare more than the bank shows.
All people, numbers and identifiers are fictitious; identifiers carry valid checksums so the validators run.
"""
from __future__ import annotations

import argparse
import random
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.validators import make_aadhaar, make_gstin, valid_pan  # noqa: E402

MONTHS = [(2026, m) for m in range(6, 12)]                     # Jun–Nov 2026
START, END = date(2026, 6, 1), date(2026, 11, 30)
RECEIPT_DAYS = (6, 7, 14, 16, 17, 18, 24, 25)
BUYERS = ["SHREE GARMENTS", "VEGA APPARELS", "COTTON COUNTY RETAIL", "PRIME FABRICS", "ANAND EXPORTS", "NOVA FASHION HOUSE"]


def f2(x: float) -> str:
    return f"{x:,.2f}"


def make_pan(name: str, seed: int) -> str:
    rnd = random.Random(seed)
    first = re.sub(r"[^A-Z]", "", name.upper()) or "X"
    pan = "".join(rnd.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(3)) + "P" + first[0] + f"{rnd.randint(1000, 9999)}" + rnd.choice("ABCDEFGHJKLMNPQRSTUVWXYZ")
    assert valid_pan(pan)
    return pan


def build_rows(declared: float, emi_amt: float, scenario: str, seed: int):
    rnd = random.Random(seed)
    credit_level = declared if scenario == "clean" else declared * 0.6       # mismatch: bank shows ~60 % of the claim
    opening = round(credit_level * 0.45, -3)
    ev = []
    for i, (y, mo) in enumerate(MONTHS):
        target = credit_level * rnd.uniform(0.97, 1.03)
        cuts = sorted(rnd.uniform(0.08, 0.92) for _ in range(5))
        for k, share in enumerate([b - a for a, b in zip([0] + cuts, cuts + [1])]):
            # receipts land on days followed only by small payments, so a clean case raises no pass-through alarm
            ev.append((date(y, mo, rnd.choice(RECEIPT_DAYS)), f"NEFT-CR-{BUYERS[(k + i) % 6]}-REF{y}{mo:02d}{rnd.randint(1000, 9999)}",
                       float(round(target * share / 100) * 100), "CR"))
        # operating outflows – each payment kept below ₹1,00,000 so none looks "unusually large"
        raw = credit_level * rnd.uniform(0.43, 0.47)
        for j, day in enumerate((3, 13, 23)):
            ev.append((date(y, mo, day), f"NEFT-DR-SUBHAM YARN MILLS-REF{y}{mo:02d}{rnd.randint(1000, 9999)}", round(raw / 3, -2), "DR"))
        ev.append((date(y, mo, 28), f"SALARY PAYROLL STAFF-REF{y}{mo:02d}{rnd.randint(1000, 9999)}", round(credit_level * rnd.uniform(0.12, 0.14), -2), "DR"))
        ev.append((date(y, mo, 5), "FACTORY RENT TRANSFER", round(credit_level * 0.06, -2), "DR"))
        ev.append((date(y, mo, 8), "ELECTRICITY BESCOM BILL PAYMENT", round(credit_level * rnd.uniform(0.035, 0.045), -2), "DR"))
        ev.append((date(y, mo, 20), "GST PAYMENT CHALLAN", round(credit_level * rnd.uniform(0.02, 0.03), -2), "DR"))
        ev.append((date(y, mo, 10), "TRANSPORT FREIGHT CHARGES", round(credit_level * rnd.uniform(0.015, 0.025), -2), "DR"))
        if emi_amt > 0:
            ev.append((date(y, mo, 15), "EMI CANARA BANK TERM LOAN 004521", float(emi_amt), "DR"))
        ev.append((date(y, mo, 9), "ATM CASH WDL", 10000.0, "DR"))
    if scenario == "mismatch":
        ev.append((date(2026, 9, 25), "RTGS-CR-ZENITH TRADING CO-REF20260925", round(declared * 1.5, -4), "CR"))
        ev.append((date(2026, 9, 26), "RTGS-DR-OMKAR ENTERPRISES-REF20260926", round(declared * 1.48, -4), "DR"))
    ev.sort(key=lambda e: (e[0], e[3] == "DR"))
    bal, rows = opening, []
    for d, desc, amt, kind in ev:
        bal += amt if kind == "CR" else -amt
        rows.append({"date": d, "desc": desc, "debit": amt if kind == "DR" else None, "credit": amt if kind == "CR" else None,
                     "balance": round(bal, 2)})
    return rows, opening


def write_statement_pdf(path, rows, opening, business, acct, ifsc):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    ss = getSampleStyleSheet()
    S = [Paragraph("CANARA BANK", ss["Title"]), Paragraph("STATEMENT OF ACCOUNT", ss["Heading2"]),
         Paragraph(f"Account Name: {business}<br/>Account Number: {acct}<br/>IFSC: {ifsc}<br/>"
                   f"Period: {START:%d-%m-%Y} to {END:%d-%m-%Y}<br/>Opening Balance: {f2(opening)}", ss["BodyText"]), Spacer(1, 8)]
    data = [["Date", "Narration", "Withdrawal", "Deposit", "Balance"]]
    for r in rows:
        data.append([f"{r['date']:%d-%m-%Y}", r["desc"], f2(r["debit"]) if r["debit"] else "", f2(r["credit"]) if r["credit"] else "", f2(r["balance"])])
    t = Table(data, colWidths=[60, 230, 62, 62, 66], repeatRows=1)
    t.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 6.5), ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                           ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey)]))
    S += [t, Spacer(1, 6), Paragraph(f"Closing Balance: {f2(rows[-1]['balance'])}", ss["BodyText"])]
    SimpleDocTemplate(str(path), pagesize=A4, leftMargin=24, rightMargin=24, topMargin=30, bottomMargin=30).build(S)


def write_register_txt(path, rows, opening, business, acct, ifsc):
    """A transaction-register export: no line starts with a date, so the rule-based parser reads 0 rows."""
    lines = ["CANARA BANK - ACCOUNT TRANSACTION REGISTER (STATEMENT OF ACCOUNT)", f"Account Name: {business}",
             f"Account Number: {acct}", f"IFSC: {ifsc}", f"Period: {START:%d-%m-%Y} to {END:%d-%m-%Y}",
             f"Opening Balance: {f2(opening)}", "", "Txn No | Date | Narration | Debit/Credit | Balance"]
    for i, r in enumerate(rows, 1):
        amt = f"Dr {f2(r['debit'])}" if r["debit"] else f"Cr {f2(r['credit'])}"
        lines.append(f"Txn#{i:03d} | {r['date']:%d-%m-%Y} | {r['desc']} | {amt} | Bal {f2(r['balance'])}")
    lines += ["", f"Closing Balance: {f2(rows[-1]['balance'])}"]
    path.write_text("\n".join(lines), encoding="utf-8")


def write_gst_docx(path, applicant, business, gstin, rows, scenario, seed):
    import docx
    rnd = random.Random(seed)
    d = docx.Document()
    d.add_heading("GSTR-3B – Monthly Return Summary", 1)
    d.add_paragraph(f"GSTIN: {gstin}")
    d.add_paragraph(f"Legal Name: {applicant}")
    d.add_paragraph(f"Trade Name: {business}")
    d.add_paragraph("Table 3.1 – Details of outward supplies and inward supplies liable to reverse charge")
    t = d.add_table(rows=1, cols=5)
    for i, h in enumerate(["Return Period", "Taxable Value", "IGST", "CGST", "SGST"]):
        t.rows[0].cells[i].text = h
    total = 0.0
    for y, mo in MONTHS:
        credits = sum(r["credit"] or 0 for r in rows if (r["date"].year, r["date"].month) == (y, mo) and "RTGS" not in r["desc"])
        tv = round(credits * rnd.uniform(0.96, 1.0), -2)
        total += tv
        c = t.add_row().cells
        c[0].text = f"{date(y, mo, 1):%b}-{y}"; c[1].text = f2(tv); c[2].text = "0.00"; c[3].text = f2(tv * 0.025); c[4].text = f2(tv * 0.025)
    d.add_paragraph(f"Total Taxable Value: {f2(total)}")
    d.save(path)


def write_itr_pdf(path, applicant, pan, declared):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate
    ss = getSampleStyleSheet()
    turnover = round(declared * 12 * 0.94, -3)               # last year a little below this year's run-rate
    profit = round(turnover * 0.085, -2)
    lines = ["INCOME TAX DEPARTMENT", "Income Tax Return Acknowledgement – ITR-4 (Sugam)", "Assessment Year: 2026-27",
             f"Name of Assessee: {applicant}", f"PAN: {pan}", "Acknowledgement Number: 739164825031947",
             "Verification: e-Verified through Aadhaar OTP", f"Total Turnover: {f2(turnover)}", f"Net Profit: {f2(profit)}",
             f"Gross Total Income: {f2(profit)}", f"Total Income: {f2(profit - 50000)}", f"Total Tax Paid: {f2(round(profit * 0.12, -2))}"]
    SimpleDocTemplate(str(path), pagesize=A4).build([Paragraph(l, ss["BodyText"]) for l in lines])


def write_kyc_pdf(path, applicant, pan, aadhaar):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    ss = getSampleStyleSheet()
    lines = ["INCOME TAX DEPARTMENT", "GOVT. OF INDIA", f"Name: {applicant.upper()}", f"Permanent Account Number: {pan}",
             "Date of Birth: 22/08/1984", "", "Government of India", f"Name: {applicant.upper()}", "Date of Birth: 22/08/1984",
             f"Aadhaar No: {aadhaar[:4]} {aadhaar[4:8]} {aadhaar[8:]}", "Unique Identification Authority of India"]
    SimpleDocTemplate(str(path), pagesize=A4).build([Paragraph(l, ss["BodyText"]) if l else Spacer(1, 14) for l in lines])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--applicant", default="Nivesh")
    ap.add_argument("--business", default="G3")
    ap.add_argument("--declared", type=float, default=600_000, help="declared monthly revenue (₹)")
    ap.add_argument("--emi", type=float, default=49_988, help="existing EMI (₹/month)")
    ap.add_argument("--scenario", choices=["clean", "mismatch"], default="clean")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    slug = re.sub(r"[^a-z0-9]+", "_", f"{a.business}_{a.applicant}".lower()).strip("_")
    out = Path(a.out or Path(__file__).resolve().parent.parent / "sample_documents" / (slug + ("_mismatch" if a.scenario == "mismatch" else "")))
    (out / "ai_fallback_demo").mkdir(parents=True, exist_ok=True)
    seed = sum(map(ord, slug))
    pan = make_pan(a.applicant, seed)
    gstin = make_gstin("29", pan)
    aadhaar = make_aadhaar(f"{random.Random(seed).randint(2, 9)}{random.Random(seed + 1).randint(10**9, 10**10 - 1)}")
    acct, ifsc = f"1100{random.Random(seed).randint(10**7, 10**8 - 1)}", "CNRB0004521"

    rows, opening = build_rows(a.declared, a.emi, a.scenario, seed)
    write_statement_pdf(out / "bank_statement.pdf", rows, opening, a.business, acct, ifsc)
    write_register_txt(out / "ai_fallback_demo" / "bank_statement_register.txt", rows, opening, a.business, acct, ifsc)
    write_gst_docx(out / "gst_return.docx", a.applicant, a.business, gstin, rows, a.scenario, seed)
    write_itr_pdf(out / "itr_acknowledgement.pdf", a.applicant, pan, a.declared)
    write_kyc_pdf(out / "kyc_pan_aadhaar.pdf", a.applicant, pan, aadhaar)
    print(f"Documents written to {out}")
    print(f"  applicant {a.applicant} · business {a.business} · PAN {pan} · GSTIN {gstin} · {len(rows)} bank rows")


if __name__ == "__main__":
    main()
