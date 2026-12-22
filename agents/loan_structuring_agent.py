"""Agent 6 – Loan Structuring Agent.

Model / tooling : Constraint solver on the standard reducing-balance EMI formula. It finds the largest
                  principal whose EMI keeps DSCR ≥ policy minimum on VERIFIED cash flow, then applies the
                  risk-based rate band from policy.
Recommendation  : APPROVE · CONDITIONAL_APPROVE · REQUEST_DOCUMENTS · REFER_TO_OFFICER · IDENTITY_MISMATCH.
                  IDENTITY_MISMATCH is a hard stop: the documents do not belong to the applicant, so no amount,
                  rate or EMI is computed and the officer cannot approve the case until correct documents are run.
                  The agent never auto-rejects and never decides: the bank officer does.
"""
from __future__ import annotations

import math

from agents.base import AgentContext, AgentResult, BaseAgent
from core.utils import emi, inr, principal_for_emi

LABELS = {
    "APPROVE": "Recommend approval",
    "CONDITIONAL_APPROVE": "Recommend conditional approval",
    "REQUEST_DOCUMENTS": "Request additional documents",
    "REFER_TO_OFFICER": "Refer to officer for detailed review",
    "IDENTITY_MISMATCH": "Identity mismatch – documents do not match the applicant",
}


class LoanStructuringAgent(BaseAgent):
    key = "loan_structuring"
    name = "Loan Structuring Agent"
    model = "Constraint solver · EMI / DSCR optimisation"
    description = "Suggested amount, interest-rate range, tenure and EMI based on findings."

    def run(self, ctx: AgentContext, **kw) -> AgentResult:
        risk = ctx.data("risk_assessment")
        comp = ctx.data("compliance")
        fraud = ctx.data("fraud_detection")
        app, pol = ctx.app, ctx.policy
        requested = float(app["loan_amount"])
        tenure = int(app["tenure_months"]) or pol["default_tenure_months"]
        identity = comp.get("identity") or {}
        if identity.get("mismatch"):
            failures = identity.get("failures", [])
            ctx.trace(f"Hard stop: {len(failures)} identity check(s) failed – no loan terms computed")
            data = {"available": False, "hard_stop": True, "recommendation": "IDENTITY_MISMATCH",
                    "recommendation_label": LABELS["IDENTITY_MISMATCH"], "requested_amount": requested,
                    "rationale": ["The names / PAN on the submitted documents do not match the applicant on the application form, "
                                  "so the documents do not prove the applicant's identity, income or business.",
                                  "Revenue, DSCR and risk figures describe the owner of those documents, not this applicant; "
                                  "no amount, rate or EMI has been calculated."],
                    "conditions": ["Obtain the applicant's own KYC, ITR, GST return and bank statement, then re-run the underwriting."]
                                  + [f"Failed identity check – {f}" for f in failures],
                    "identity_failures": failures}
            return AgentResult(data=data, summary="Identity mismatch – documents do not match the applicant · no loan terms calculated",
                               status="degraded",
                               evidence=[{"ref": "IDENTITY", "doc": "compliance", "note": f} for f in failures])

        if not risk.get("available"):
            data = {"available": False, "recommendation": "REQUEST_DOCUMENTS", "recommendation_label": LABELS["REQUEST_DOCUMENTS"],
                    "requested_amount": requested, "rationale": ["Financial data could not be established from the documents provided."],
                    "conditions": ["Provide a readable 6-month bank statement."]}
            return AgentResult(data=data, summary="Request additional documents (no verifiable financials)", status="insufficient_data")

        final = risk.get("final") or risk["current"]
        category = final["risk_category"]
        lo, hi = pol["rate_bands"][category]
        mid = (lo + hi) / 2
        max_emi = final["max_affordable_emi"]
        max_principal = principal_for_emi(max_emi, hi, tenure)
        step = 25_000
        cap = pol["risk_amount_cap"][category]
        suggested = min(requested * cap, math.floor(max_principal / step) * step)
        suggested = max(0.0, math.floor(suggested / step) * step)

        # tenure alternatives
        options = []
        for t in sorted({36, 48, 60, tenure}):
            p = min(requested * cap, math.floor(principal_for_emi(max_emi, hi, t) / step) * step)
            options.append({"tenure_months": t, "max_amount": float(max(0, p)),
                            "emi_at_mid_rate": round(emi(max(0, p), mid, t), 2) if p else 0})
        emi_lo, emi_hi, emi_mid = emi(suggested, lo, tenure), emi(suggested, hi, tenure), emi(suggested, mid, tenure)
        debt = final["existing_emi"] + emi_mid
        dscr_suggested = (final["noi_monthly"] / debt) if debt else None

        fr_counts = fraud.get("counts", {})
        high_flags, medium_flags = fr_counts.get("high", 0), fr_counts.get("medium", 0)
        comp_status = comp.get("status")
        rationale, conditions = [], []
        rationale.append(f"Risk grade {category} (score {final['risk_score']}/100); recalculated DSCR {final['dscr']:.2f}× on verified revenue "
                         f"{inr(final['verified_revenue_monthly'])}/month.")
        if suggested < requested:
            why = (f"risk grade {category} limits exposure to {cap:.0%} of the request" if requested * cap <= math.floor(max_principal / step) * step
                   else f"DSCR ≥ {pol['min_dscr']:.2f}× on verified cash flow supports only about {inr(max_principal)}")
            rationale.append(f"Suggested amount is {inr(suggested)} against {inr(requested)} requested because {why}.")
        else:
            rationale.append(f"Requested amount is supportable at DSCR ≥ {pol['min_dscr']:.2f}×.")
        if high_flags:
            conditions.append(f"Officer to obtain written explanation and supporting invoices for {high_flags} high-severity flagged transaction(s) "
                              f"({inr(fraud.get('amount_under_review', 0))} of credits under review).")
        elif medium_flags:
            conditions.append(f"Officer to review {medium_flags} medium-severity flagged transaction(s).")
        for m in comp.get("missing", []):
            conditions.append(f"Obtain missing item: {m}.")
        for inc in comp.get("inconsistencies", []):
            conditions.append(f"Resolve inconsistency: {inc}.")

        # findings that must be cleared before disbursal even when the numbers work
        fin = ctx.data("financial_analysis") or {}
        gap = (fin.get("variance") or {}).get("declared_vs_bank")
        revenue_gap = bool(gap is not None and gap > pol["revenue_variance_flag"])
        if revenue_gap:
            conditions.append(f"Declared revenue {inr(fin['declared_monthly'])}/month is {gap:.0%} above the bank-evidenced "
                              f"{inr(final['verified_revenue_monthly'])}/month: obtain the applicant's explanation. "
                              f"This assessment already uses the bank-evidenced figure.")
        ec = fin.get("emi_check") or {}
        emi_issue = ec.get("status") in ("undeclared", "not_found", "partial")
        if ec.get("status") == "undeclared":
            conditions.append(f"Undeclared borrowing: the statement shows EMIs of {inr(ec['detected_monthly'])}/month against "
                              f"{inr(ec['declared'])} declared. Obtain sanction letters / loan statements for all running loans.")
        elif ec.get("status") in ("not_found", "partial"):
            conditions.append(f"Declared EMI {inr(ec['declared'])} is not fully visible in the statement "
                              f"({inr(ec.get('detected_monthly', 0))}/month seen). Obtain the loan account statement showing these repayments.")
        irregular = [o for o in ec.get("obligations", []) if o.get("running") and not o.get("regular")]
        for o in irregular:
            conditions.append(f"Existing EMI to {o['lender']} is irregular"
                              + (f" (missed {', '.join(o['missed_months'])})" if o["missed_months"] else "")
                              + ": obtain the lender's repayment track record.")
        if ec.get("emi_bounces"):
            conditions.append(f"{ec['emi_bounces']} EMI debit(s) returned unpaid: obtain the lender's statement and reason.")
        stressed = final.get("dscr_stressed")
        thin_margin = stressed is not None and stressed < 1.0
        if thin_margin:
            conditions.append(f"Thin margin: if sales fall {pol['stress_revenue_drop']:.0%}, DSCR drops to {stressed:.2f}× "
                              f"(EMIs not covered). Officer to assess sales stability and consider collateral or a CGTMSE guarantee.")

        if comp_status == "NON-COMPLIANT" and (comp.get("missing")):
            rec = "REQUEST_DOCUMENTS"
        elif category == "High" or suggested <= 0 or suggested < 0.5 * requested or high_flags or comp_status == "NON-COMPLIANT":
            rec = "REFER_TO_OFFICER"
        elif (category == "Medium" or suggested < requested or medium_flags or comp_status == "CONDITIONAL"
              or revenue_gap or emi_issue or irregular or ec.get("emi_bounces")):
            rec = "CONDITIONAL_APPROVE"
        else:
            rec = "APPROVE"
        if rec == "REFER_TO_OFFICER":
            rationale.append("Indicative structure below applies only if the officer's review clears the open items.")

        data = {
            "available": True, "recommendation": rec, "recommendation_label": LABELS[rec],
            "requested_amount": requested, "suggested_amount": float(suggested),
            "rate_min": lo, "rate_max": hi, "rate_mid": mid, "tenure_months": tenure,
            "emi_min": round(emi_lo, 2), "emi_max": round(emi_hi, 2), "emi_mid": round(emi_mid, 2),
            "dscr_at_suggested": round(dscr_suggested, 3) if dscr_suggested else None,
            "tenure_options": options, "conditions": conditions, "rationale": rationale,
            "risk_category": category,
        }
        ctx.trace(f"Suggested {inr(suggested)} at {lo}–{hi}% for {tenure} months, EMI {inr(emi_lo)}–{inr(emi_hi)} → {LABELS[rec]}")
        return AgentResult(
            data=data,
            summary=f"{LABELS[rec]} · {inr(suggested)} @ {lo}–{hi}% · EMI ≈ {inr(emi_mid)}",
            evidence=[{"ref": "LOAN-STRUCT", "doc": "computed",
                       "note": f"{inr(suggested)} over {tenure} months; EMI {inr(emi_lo)}–{inr(emi_hi)}"}])
