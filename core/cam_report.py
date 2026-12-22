"""Credit Appraisal Memorandum – structured content + PDF rendering (reportlab)."""
from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

import config
from core import crypto

import config
from core.utils import inr
from agents.loan_structuring_agent import LABELS

_FONT, _FONT_B, _HAS_RUPEE = "Helvetica", "Helvetica-Bold", False


def _register_fonts() -> None:
    global _FONT, _FONT_B, _HAS_RUPEE
    cands = [(config.FONT_DIR / "DejaVuSans.ttf", config.FONT_DIR / "DejaVuSans-Bold.ttf"),
             (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
             (Path("C:/Windows/Fonts/segoeui.ttf"), Path("C:/Windows/Fonts/segoeuib.ttf")),
             (Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"), Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"))]
    for reg, bold in cands:
        if reg.exists() and bold.exists():
            try:
                pdfmetrics.registerFont(TTFont("UWFont", str(reg)))
                pdfmetrics.registerFont(TTFont("UWFont-Bold", str(bold)))
                _FONT, _FONT_B, _HAS_RUPEE = "UWFont", "UWFont-Bold", True
                return
            except Exception:
                continue


_register_fonts()


def _m(x, d=0):
    s = inr(x, d)
    return s if _HAS_RUPEE else s.replace("₹", "Rs. ")


def build_cam(app: dict, results: dict, officer: dict, docs: list[dict], evidence: list[dict]) -> dict:
    doc = results.get("document_intelligence", {})
    cons = doc.get("consolidated", {})
    fin, fr, risk = results.get("financial_analysis", {}), results.get("fraud_detection", {}), results.get("risk_assessment", {})
    comp, loan = results.get("compliance", {}), results.get("loan_structuring", {})
    final = (risk.get("final") or risk.get("current") or {}) if risk.get("available") else {}
    prelim = risk.get("preliminary") or {}
    return {
        "reference": app["ref"], "generated_at": datetime.now().strftime("%d %b %Y %H:%M"),
        "prepared_for": officer["full_name"],
        "applicant": {"Applicant name": app["applicant_name"], "KYC name": cons.get("kyc", {}).get("name") or "—",
                      "PAN": cons.get("kyc", {}).get("pan") or cons.get("itr", {}).get("pan") or "—",
                      "Aadhaar": cons.get("kyc", {}).get("aadhaar_masked") or "—"},
        "business": {"Business name": app["business_name"], "Type": app.get("business_type") or "—",
                     "Vintage": f"{app['vintage_years']:g} years", "GSTIN": cons.get("gst", {}).get("gstin") or "—",
                     "Purpose": app.get("purpose") or "—",
                     "Requested loan": f"{_m(app['loan_amount'])} over {app['tenure_months']} months",
                     "Declared monthly revenue": _m(app["declared_monthly_revenue"])},
        "financial": fin if fin.get("available") else {"available": False},
        "fraud": fr, "risk": {"preliminary": prelim, "final": final}, "compliance": comp, "loan": loan,
        "evidence": evidence,
        "documents": [{"name": d.get("name"), "type": d.get("type_label") or "Unclassified",
                       "extraction": {"parser": "Rule-based parser", "ai_assisted": "AI-assisted (validated)"}.get(d.get("extraction"), "Not extracted"),
                       "review": (d.get("review") or {}).get("required", False),
                       "reasons": (d.get("review") or {}).get("reasons", [])} for d in doc.get("documents", [])],
        "ai_fallback": doc.get("ai_fallback") or {"enabled": False},
        "recommendation": {"code": loan.get("recommendation"), "label": loan.get("recommendation_label"),
                           "rationale": loan.get("rationale", []), "conditions": loan.get("conditions", [])},
    }


def render_pdf(cam: dict, path: Path) -> Path:
    ss = getSampleStyleSheet()
    base = ParagraphStyle("b", parent=ss["BodyText"], fontName=_FONT, fontSize=8.8, leading=12)
    small = ParagraphStyle("s", parent=base, fontSize=7.6, leading=10, textColor=colors.HexColor("#555555"))
    h1 = ParagraphStyle("h1", parent=base, fontName=_FONT_B, fontSize=17, leading=21, textColor=colors.HexColor("#0b1b3a"))
    h2 = ParagraphStyle("h2", parent=base, fontName=_FONT_B, fontSize=10.5, leading=14, spaceBefore=10, spaceAfter=4,
                        textColor=colors.HexColor("#0b1b3a"))
    cell = ParagraphStyle("c", parent=base, fontSize=8, leading=10.5)
    cellb = ParagraphStyle("cb", parent=cell, fontName=_FONT_B)
    ink, line = colors.HexColor("#0b1b3a"), colors.HexColor("#c9ced8")

    def P(t, st=cell):
        return Paragraph(str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br/>"), st)

    def kv(rows):
        t = Table([[P(k, cellb), P(v)] for k, v in rows], colWidths=[48 * mm, 120 * mm])
        t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.3, line), ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f2f4f8")),
                               ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
        return t

    def grid(header, rows, widths):
        t = Table([[P(h, ParagraphStyle("hh", parent=cellb, textColor=colors.white)) for h in header]] + [[P(c) for c in r] for r in rows],
                  colWidths=widths, repeatRows=1)
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), ink), ("GRID", (0, 0), (-1, -1), 0.3, line),
                               ("VALIGN", (0, 0), (-1, -1), "TOP"), ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f7f8fb")]),
                               ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5)]))
        return t

    S: list = []
    S.append(Paragraph("Credit Appraisal Memorandum", h1))
    S.append(P(f"{cam['reference']} · generated {cam['generated_at']} · prepared for {cam['prepared_for']}", small))
    banner = Table([[P("AI-ASSISTED DRAFT. The AI agents produce a recommendation and supporting evidence only. "
                       "The final lending decision is made by the human bank officer. All figures derive from the uploaded documents "
                       "and illustrative policy parameters.", ParagraphStyle("bn", parent=cell, textColor=colors.white))]],
                   colWidths=[168 * mm])
    banner.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), ink), ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    S += [Spacer(1, 4), banner]

    rec = cam["recommendation"]
    if rec.get("code") == "IDENTITY_MISMATCH":
        stop = Table([[P("IDENTITY MISMATCH – HARD STOP. The names / PAN on the submitted documents do not match the applicant. "
                         "The financial, fraud and risk sections below describe the owner of those documents, not this applicant. "
                         "No loan terms were calculated and the case cannot be approved until the applicant's own documents are run.",
                         ParagraphStyle("st", parent=cell, textColor=colors.white))]], colWidths=[168 * mm])
        stop.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#b42318")),
                                  ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
        S += [Spacer(1, 4), stop]
    sm = cam.get("summary")
    if sm:
        S.append(Paragraph("Summary in plain English", h2))
        rows = [("In short", sm["overview"])]
        rows += [(p["agent_name"], {"serious": "Serious: ", "concern": "To check: ", "good": "OK: "}[p["severity"]] + p["text"])
                 for p in sm["points"]]
        if sm["next_steps"]:
            rows.append(("Next steps", "\n".join(f"• {x}" for x in sm["next_steps"])))
        S.append(kv(rows))
        S.append(P("Worded by AI from the agents' findings; every number and finding was checked by the system." if sm["source"] == "ai"
                   else "Generated from the agents' findings.", small))
    S.append(Paragraph("1. AI recommendation", h2))
    S.append(kv([("Recommendation", rec.get("label") or "—")] +
                [("Rationale", " ".join(rec.get("rationale", [])) or "—")] +
                [("Conditions / open items", "\n".join(f"• {c}" for c in rec.get("conditions", [])) or "None")]))

    S.append(Paragraph("2. Applicant details", h2)); S.append(kv(list(cam["applicant"].items())))
    S.append(Paragraph("3. Business details", h2)); S.append(kv(list(cam["business"].items())))

    fin = cam["financial"]
    S.append(Paragraph("4. Financial analysis", h2))
    if fin.get("available"):
        v = fin["variance"]
        S.append(kv([
            ("Declared monthly revenue", _m(fin["declared_monthly"])),
            ("Bank recurring credits / month", _m(fin["bank"]["recurring_credits_monthly"])),
            ("Bank gross business credits / month", _m(fin["bank"]["gross_business_credits_monthly"])),
            ("GST turnover / month", _m(fin["gst"]["monthly_turnover"]) if fin["gst"]["monthly_turnover"] else "—"),
            ("Declared vs bank gap", f"{v['declared_vs_bank']:.0%}" if v["declared_vs_bank"] is not None else "—"),
            ("Operating outflow / month", _m(fin["operating_outflow_monthly"])),
            ("Average / minimum balance", f"{_m(fin['avg_balance'])} / {_m(fin['min_balance'])}"),
            ("Returned instruments", str(fin["bounces"])),
        ] + ([("Existing EMI: declared vs statement",
               f"{_m(fin['emi_check']['declared'])} vs {_m(fin['emi_check']['detected_monthly'])} – "
               + {"match": "matches", "undeclared": "UNDECLARED EMI FOUND", "not_found": "declared EMI not seen in statement",
                  "partial": "only part of declared EMI seen", "none": "no existing loans"}.get(fin["emi_check"]["status"], fin["emi_check"]["status"]))]
             if fin.get("emi_check") else [])))
        S.append(Spacer(1, 4))
        S.append(grid(["Month", "Gross credits", "Recurring credits", "Operating outflow"],
                      [[m["month"], _m(m["gross_credits"]), _m(m["recurring_credits"]), _m(m["operating_outflow"])] for m in fin["monthly"]],
                      [30 * mm, 46 * mm, 46 * mm, 46 * mm]))
        emis = (fin.get("emi_check") or {}).get("obligations") or []
        if emis:
            S.append(Spacer(1, 4))
            S.append(grid(["Lender (from statement)", "EMI / month", "Months paid", "Pattern"],
                          [[e["lender"], _m(e["monthly_amount"]), f"{e['months_paid']} of {e['months_in_statement']}",
                            "regular" if e["regular"] else ("irregular" if e["running"] else "one-off")
                            + (f" – missed {', '.join(e['missed_months'])}" if e["missed_months"] else "")] for e in emis],
                          [56 * mm, 36 * mm, 30 * mm, 46 * mm]))
        for f in fin["findings"]:
            S.append(P(f"[{f['severity'].upper()}] {f['text']}", small))
    else:
        S.append(P("Financial analysis could not be completed – bank statement missing or unreadable."))

    fr = cam["fraud"]
    S.append(Paragraph("5. Fraud investigation findings", h2))
    if fr.get("available"):
        S.append(P(f"Isolation Forest + rule engine screened {fr['counts']['total']} transactions; {fr['counts']['flagged']} flagged "
                   f"({fr['counts']['high']} high, {fr['counts']['medium']} medium). {fr['disclaimer']}", base))
        if fr.get("gap_analysis"):
            S.append(P(fr["gap_analysis"]["statement"], base))
        if fr["flagged"]:
            S.append(Spacer(1, 3))
            S.append(grid(["Txn", "Date", "Amount", "Severity", "Why flagged"],
                          [[f["txn_id"], f["date"], _m(f["amount"]), f["severity"], "; ".join(f["reasons"][:2])] for f in fr["flagged"][:12]],
                          [14 * mm, 22 * mm, 28 * mm, 18 * mm, 86 * mm]))
    else:
        S.append(P("No transaction screening was possible."))

    risk = cam["risk"]
    fin_r, pre = risk["final"], risk["preliminary"]
    S.append(Paragraph("6. Risk assessment and DSCR", h2))
    if fin_r:
        rows = [["Verified revenue / month", _m(pre.get("verified_revenue_monthly", 0)), _m(fin_r["verified_revenue_monthly"])],
                ["Operating outflow / month", _m(pre.get("operating_outflow_monthly", 0)), _m(fin_r["operating_outflow_monthly"])],
                ["Net operating income / month", _m(pre.get("noi_monthly", 0)), _m(fin_r["noi_monthly"])],
                ["Debt service / month (existing + proposed EMI)", _m(pre.get("debt_service_monthly", 0)), _m(fin_r["debt_service_monthly"])],
                ["DSCR", f"{pre.get('dscr', 0):.2f}×", f"{fin_r['dscr']:.2f}×"],
                ["Stressed DSCR (revenue −20%)", f"{pre.get('dscr_stressed', 0):.2f}×", f"{fin_r['dscr_stressed']:.2f}×"],
                ["Risk score / category", f"{pre.get('risk_score', 0)} / {pre.get('risk_category', '')}", f"{fin_r['risk_score']} / {fin_r['risk_category']}"]]
        S.append(grid(["Measure", "Preliminary (before fraud evidence)", "Recalculated (after evidence)"], rows, [72 * mm, 48 * mm, 48 * mm]))
        S.append(Spacer(1, 3))
        S.append(grid(["Scorecard factor", "Points", "Reason"], [[c["factor"], f"{c['points']}/{c['max']}", c["reason"]] for c in fin_r["components"]],
                      [48 * mm, 18 * mm, 102 * mm]))
    else:
        S.append(P("Risk assessment unavailable."))

    comp = cam["compliance"]
    S.append(Paragraph("7. Compliance status", h2))
    if comp.get("available"):
        S.append(P(f"Overall: {comp['status']} ({comp['counts']['pass']} pass, {comp['counts']['warn']} warn, {comp['counts']['fail']} fail, {comp['counts']['missing']} missing)", base))
        S.append(grid(["Area", "Check", "Result", "Detail"],
                      [[c["group"], c["item"], c["status"].upper(), c["detail"]] for c in comp["checklist"]],
                      [24 * mm, 52 * mm, 18 * mm, 74 * mm]))

    loan = cam["loan"]
    S.append(Paragraph("8. Suggested loan structure (indicative)", h2))
    if loan.get("available"):
        S.append(kv([("Requested", _m(loan["requested_amount"])), ("Suggested amount", _m(loan["suggested_amount"])),
                     ("Interest-rate range", f"{loan['rate_min']}% – {loan['rate_max']}% p.a."),
                     ("Tenure", f"{loan['tenure_months']} months"),
                     ("EMI estimate", f"{_m(loan['emi_min'])} – {_m(loan['emi_max'])}"),
                     ("DSCR at suggested EMI", f"{loan['dscr_at_suggested']:.2f}×" if loan.get("dscr_at_suggested") else "—")]))
    elif rec.get("code") == "IDENTITY_MISMATCH":
        S.append(P("Not calculated: the documents do not match the applicant (identity mismatch)."))
    else:
        S.append(P("Loan structure could not be derived from verified financials."))

    S.append(Paragraph("9. Document provenance and verification", h2))
    ai = cam.get("ai_fallback") or {}
    S.append(P("AI fallback: " + (f"enabled ({ai.get('model')}). Used only for documents the rule-based parsers could not read; "
                                  "identifiers were masked before sending and every value was re-validated against the document."
                                  if ai.get("enabled") else "off. Documents the rule-based parsers could not read are left for human verification."), small))
    docs_rows = [[d["name"], d["type"], d["extraction"], ("NEEDS HUMAN VERIFICATION: " + "; ".join(d["reasons"])) if d["review"] else "OK"]
                 for d in cam.get("documents", [])]
    if docs_rows:
        S.append(grid(["File", "Read as", "Extraction", "Verification"], docs_rows, [44 * mm, 28 * mm, 34 * mm, 62 * mm]))

    S.append(Paragraph("10. Evidence references", h2))
    S.append(grid(["Ref", "Source document", "Note"], [[e["ref"], e["doc"], e["note"]] for e in cam["evidence"][:40]],
                  [22 * mm, 52 * mm, 94 * mm]))

    S.append(Spacer(1, 10))
    sign = Table([[P("OFFICER DECISION (to be completed by the bank officer)", cellb), ""],
                  [P("☐ Approve    ☐ Reject    ☐ Request documents"), ""],
                  [P("Remarks: ______________________________________________"), P("Signature / date: ______________")]],
                 colWidths=[100 * mm, 68 * mm])
    sign.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.6, ink), ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                              ("SPAN", (0, 0), (1, 0)), ("SPAN", (0, 1), (1, 1))]))
    S.append(KeepTogether([sign]))

    def footer(canv, d):
        canv.saveState(); canv.setFont(_FONT, 7); canv.setFillColor(colors.HexColor("#777777"))
        canv.drawString(18 * mm, 10 * mm, f"{cam['reference']} · AI-assisted draft – final decision by human officer")
        canv.drawRightString(192 * mm, 10 * mm, f"Page {d.page}"); canv.restoreState()

    buf = io.BytesIO()                       # rendered in memory, written to disk only encrypted
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=16 * mm,
                      title=f"CAM {cam['reference']}", author="Agentic MSME Underwriting Desk").build(S, onFirstPage=footer, onLaterPages=footer)
    crypto.write_file(path, buf.getvalue())
    return path


def email_bodies(app: dict, cam: dict, url: str) -> tuple[str, str]:
    rec = cam["recommendation"]
    loan = cam["loan"]
    risk = cam["risk"]["final"]
    lines = [
        f"Credit Appraisal Memorandum ready for your decision – {app['ref']}",
        "",
        f"Applicant : {app['applicant_name']} ({app['business_name']})",
        f"Requested : {_m(app['loan_amount'])} over {app['tenure_months']} months",
        f"AI recommendation : {rec.get('label')}",
    ]
    if rec.get("code") == "IDENTITY_MISMATCH":
        lines.append("HARD STOP : the documents do not match the applicant – no loan terms calculated; approval is disabled")
    elif risk:
        lines.append(f"DSCR (recalculated) : {risk['dscr']:.2f}x · risk {risk['risk_category']} ({risk['risk_score']}/100)")
    if loan.get("available"):
        lines.append(f"Indicative structure : {_m(loan['suggested_amount'])} @ {loan['rate_min']}–{loan['rate_max']}% for {loan['tenure_months']} months")
    for c in rec.get("conditions", []):
        lines.append(f"  - {c}")
    sm = cam.get("summary")
    if sm:
        lines += ["", "In plain English:", sm["overview"]]
        lines += [f"  [{p['agent_name']}] {p['text']}" for p in sm["points"]]
    lines += ["", "The AI agents only recommend and supply evidence. The decision is yours.", f"Open the case: {url}",
              "The full CAM is attached as PDF." if config.EMAIL_ATTACH_CAM else
              "For data protection the CAM is not attached – open the case (sign-in required) to read or download it."]
    text = "\n".join(lines)
    html = "<div style='font-family:Arial,sans-serif;font-size:14px;color:#111'>" + "<br>".join(
        l.replace("&", "&amp;").replace("<", "&lt;") for l in lines) + "</div>"
    return text, html
