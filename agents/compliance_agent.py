"""Agent 5 – Compliance Agent.

Model / tooling : Deterministic rule engine – India identifier validators (PAN format + entity code,
                  Aadhaar Verhoeff checksum, GSTIN mod-36 checksum + embedded-PAN), fuzzy name matching
                  (difflib), cross-document consistency and illustrative credit-policy checks.
Output          : checklist with pass / warn / fail / missing for each item, missing documents,
                  inconsistencies and an overall COMPLIANT / CONDITIONAL / NON-COMPLIANT status.
"""
from __future__ import annotations

from datetime import date

from agents.base import AgentContext, AgentResult, BaseAgent
from core.utils import best_match, inr, name_match, parse_date
from core.validators import pan_entity, pan_from_gstin


def item(group, label, status, detail, evidence="", identity=False):
    return {"group": group, "item": label, "status": status, "detail": detail, "evidence": evidence, "identity": identity}


def name_item(group, label, declared, on_doc, result):
    """A checklist row for a name comparison. Identity rows decide whether the documents belong to the applicant."""
    status, score, note = result
    return item(group, label, status, f"Application '{declared}' vs document '{on_doc}' ({score:.0%}, {note})", identity=True)


def name_issue(what, result):
    status, score, _ = result
    if status == "fail":
        return f"{what} does not match ({score:.0%}) – the document may belong to someone else"
    return f"{what} only partly matches ({score:.0%}) – confirm the full, exact name"


class ComplianceAgent(BaseAgent):
    key = "compliance"
    name = "Compliance Agent"
    model = "Rule engine · PAN / Aadhaar / GSTIN validators"
    description = "KYC, GST, ITR and policy verification; missing documents and inconsistencies."

    def run(self, ctx: AgentContext, **kw) -> AgentResult:
        cons = ctx.data("document_intelligence").get("consolidated", {})
        bank, gst, itr, kyc = (cons.get(k, {}) for k in ("bank", "gst", "itr", "kyc"))
        app, pol = ctx.app, ctx.policy
        checks: list[dict] = []
        missing, inconsistencies = [], []

        # ---- document presence ----
        checks.append(item("Documents", "Loan application form", "pass", f"Submitted online for {inr(app['loan_amount'])}"))
        for key, label, data in (("bank_statement", "Bank statement", bank), ("gst_return", "GST return", gst),
                                 ("itr", "Income-tax return (ITR)", itr), ("kyc", "KYC document", kyc)):
            if data.get("available"):
                checks.append(item("Documents", label, "pass", "Received and readable"))
            else:
                checks.append(item("Documents", label, "missing", "Not received / unreadable"))
                missing.append(label)
        for d in ctx.data("document_intelligence").get("documents", []):
            review = d.get("review") or {}
            if review.get("required"):
                checks.append(item("Documents", f"Needs human verification: {d['name']}", "warn",
                                   "Not used by the agents until a person checks it – " + "; ".join(review.get("reasons") or ["could not be extracted"])))
            elif d.get("extraction") == "ai_assisted":
                checks.append(item("Documents", f"AI-assisted extraction: {d['name']}", "warn",
                                   "Read by the AI fallback; every value was matched to the document text and validated. Spot-check recommended."))
            elif d.get("type") == "unclassified":
                checks.append(item("Documents", f"Unrecognised file: {d['name']}", "warn", "Could not be classified – officer should open it"))

        # ---- KYC ----
        if kyc.get("available"):
            if kyc.get("pan"):
                ok = kyc.get("pan_valid")
                checks.append(item("KYC", "PAN format", "pass" if ok else "fail",
                                   f"{kyc['pan']} – {pan_entity(kyc['pan'])}" if ok else f"{kyc['pan']} is not a valid PAN pattern",
                                   kyc["pan"]))
            else:
                checks.append(item("KYC", "PAN", "missing", "No PAN found in KYC document")); missing.append("PAN")
            if kyc.get("aadhaar_masked"):
                checks.append(item("KYC", "Aadhaar number", "pass" if kyc.get("aadhaar_valid") else "fail",
                                   f"{kyc['aadhaar_masked']} – " + ("checksum valid" if kyc.get("aadhaar_valid") else "Verhoeff checksum FAILED"),
                                   kyc["aadhaar_masked"]))
            else:
                checks.append(item("KYC", "Aadhaar number", "warn", "No Aadhaar found (acceptable only if another identity proof is on file)"))
            if kyc.get("name"):
                r = name_match(app["applicant_name"], kyc["name"], "person")
                checks.append(name_item("KYC", "Applicant name matches KYC", app["applicant_name"], kyc["name"], r))
                if r[0] != "pass":
                    inconsistencies.append(name_issue("Applicant name vs KYC name", r))
            else:
                checks.append(item("KYC", "Name on KYC", "warn", "Name could not be read from KYC document"))

        # ---- GST ----
        if gst.get("available"):
            if gst.get("gstin"):
                ok = gst.get("gstin_valid")
                checks.append(item("GST", "GSTIN validity", "pass" if ok else "fail",
                                   f"{gst['gstin']} – " + ("checksum valid" if ok else "checksum / PAN-structure invalid"), gst["gstin"]))
            else:
                checks.append(item("GST", "GSTIN", "missing", "No GSTIN found in return")); missing.append("GSTIN")
            m = gst.get("months_covered") or 0
            checks.append(item("GST", "GST return coverage", "pass" if m >= 6 else "warn" if m else "fail",
                               f"{m} month(s) of turnover found" + ("" if m >= 6 else f" (policy expects ≥ {pol['min_statement_months']})")))
            # trade name = the business; legal name = the proprietor (sole proprietorship) or the firm itself
            if gst.get("trade_name"):
                r = name_match(app["business_name"], gst["trade_name"], "business")
                checks.append(name_item("GST", "Business name matches GST trade name", app["business_name"], gst["trade_name"], r))
                if r[0] != "pass":
                    inconsistencies.append(name_issue("Business name vs GST trade name", r))
            if gst.get("legal_name"):
                r = best_match(name_match(app["applicant_name"], gst["legal_name"], "person"),
                               name_match(app["business_name"], gst["legal_name"], "business"))
                checks.append(name_item("GST", "GST legal name matches applicant or business",
                                        f"{app['applicant_name']} / {app['business_name']}", gst["legal_name"], r))
                if r[0] != "pass":
                    inconsistencies.append(name_issue("GST legal name", r))

        # ---- ITR ----
        if itr.get("available"):
            if itr.get("pan"):
                checks.append(item("ITR", "PAN on ITR", "pass", itr["pan"], itr["pan"]))
            ay = itr.get("assessment_year")
            if ay:
                start = int(ay[:4])
                fresh = start >= date.today().year - 2
                checks.append(item("ITR", "ITR recency", "pass" if fresh else "warn", f"Assessment year {ay}" + ("" if fresh else " – older than two years")))
            else:
                checks.append(item("ITR", "Assessment year", "warn", "Could not be read"))
            if itr.get("name"):
                r = name_match(app["applicant_name"], itr["name"], "person")
                checks.append(name_item("ITR", "Name on ITR matches applicant", app["applicant_name"], itr["name"], r))
                if r[0] != "pass":
                    inconsistencies.append(name_issue("Applicant name vs ITR name", r))

        # ---- bank statement ----
        if bank.get("available"):
            ps, pe = parse_date(bank.get("period_start")), parse_date(bank.get("period_end"))
            months_cov = round(((pe - ps).days + 1) / 30.4, 1) if ps and pe else len(bank.get("months_present", []))
            ok = months_cov >= pol["min_statement_months"] - 0.6
            checks.append(item("Bank statement", "Statement period", "pass" if ok else "warn",
                               f"{ps} → {pe} (~{months_cov} months)" + ("" if ok else f"; policy requires {pol['min_statement_months']} months")))
            if bank.get("account_holder"):
                r = best_match(name_match(app["business_name"], bank["account_holder"], "business"),
                               name_match(app["applicant_name"], bank["account_holder"], "person"))
                checks.append(name_item("Bank statement", "Account holder matches applicant / business",
                                        f"{app['applicant_name']} / {app['business_name']}", bank["account_holder"], r))
                if r[0] != "pass":
                    inconsistencies.append(name_issue("Bank account holder", r))
            integ = bank["integrity"]
            checks.append(item("Bank statement", "Running-balance integrity", "pass" if integ["ok"] else "fail",
                               f"{integ['checked']} rows checked" + ("" if integ["ok"] else f"; {len(integ['mismatches'])} row(s) do not reconcile – statement may be altered or mis-read")))
            if not integ["ok"]:
                inconsistencies.append("Bank statement running balance does not reconcile")

        # ---- cross-document PAN consistency ----
        pans = {}
        if kyc.get("pan"): pans["KYC"] = kyc["pan"]
        if itr.get("pan"): pans["ITR"] = itr["pan"]
        if gst.get("gstin"): pans["GSTIN"] = pan_from_gstin(gst["gstin"])
        if len(pans) >= 2:
            same = len(set(pans.values())) == 1
            checks.append(item("Cross-check", "PAN consistent across KYC / ITR / GSTIN", "pass" if same else "fail",
                               ", ".join(f"{k}: {v}" for k, v in pans.items()), identity=True))
            if not same:
                inconsistencies.append("PAN differs across documents: " + ", ".join(f"{k}={v}" for k, v in pans.items()))

        # ---- policy ----
        v = float(app["vintage_years"])
        checks.append(item("Policy", "Business vintage", "pass" if v >= pol["min_vintage_years"] else "fail",
                           f"{v:g} year(s) vs minimum {pol['min_vintage_years']}"))
        la = float(app["loan_amount"])
        checks.append(item("Policy", "Loan amount within MSME limit", "pass" if la <= pol["max_loan_amount"] else "fail",
                           f"{inr(la)} vs limit {inr(pol['max_loan_amount'])}"))
        if v < pol["min_vintage_years"]:
            inconsistencies.append("Business vintage is below policy minimum")

        n_fail = sum(c["status"] == "fail" for c in checks)
        n_miss = sum(c["status"] == "missing" for c in checks)
        n_warn = sum(c["status"] == "warn" for c in checks)
        n_pass = sum(c["status"] == "pass" for c in checks)
        status = "NON-COMPLIANT" if (n_fail or n_miss) else "CONDITIONAL" if n_warn else "COMPLIANT"
        # Identity verdict: any failed name / PAN check means the documents do not prove who is applying.
        # That is a hard stop – no loan terms are computed on someone else's documents.
        id_fail = [c for c in checks if c.get("identity") and c["status"] == "fail"]
        identity = {"mismatch": bool(id_fail),
                    "failures": [f"{c['group']}: {c['item']} – {c['detail']}" for c in id_fail],
                    "partial": [f"{c['group']}: {c['item']} – {c['detail']}" for c in checks if c.get("identity") and c["status"] == "warn"]}
        if id_fail:
            ctx.trace(f"IDENTITY MISMATCH: {len(id_fail)} identity check(s) failed – documents do not match the applicant")
        ctx.trace(f"{len(checks)} checks: {n_pass} pass, {n_warn} warn, {n_fail} fail, {n_miss} missing → {status}")
        data = {"available": True, "status": status, "identity": identity, "checklist": checks, "missing": missing,
                "inconsistencies": inconsistencies,
                "counts": {"pass": n_pass, "warn": n_warn, "fail": n_fail, "missing": n_miss, "total": len(checks)}}
        return AgentResult(data=data,
                           summary=("IDENTITY MISMATCH · " if id_fail else "") + f"{status} · {n_pass}/{len(checks)} checks passed"
                                   + (f" · missing: {', '.join(missing)}" if missing else ""),
                           status="ok",
                           evidence=[{"ref": "COMPLIANCE", "doc": "policy engine", "note": f"{status}: {n_pass} pass / {n_warn} warn / {n_fail} fail / {n_miss} missing"}])
