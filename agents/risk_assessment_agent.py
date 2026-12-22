"""Agent 4 – Risk Assessment Agent.

Model / tooling : Transparent DSCR engine + weighted credit scorecard (NumPy). Deliberately NOT a
                  black-box model: with no labelled repayment history, a trained classifier would be fake.
Phases          : "preliminary"  – uses the bank figures as presented by the Financial agent.
                  "recalculated" – after the Orchestrator forwards the Fraud agent's evidence, flagged credits
                                   and debits are removed and DSCR / score are recomputed.
DSCR            : (verified monthly revenue − operating outflow) ÷ (existing EMI + proposed EMI)
"""
from __future__ import annotations

from agents.base import AgentContext, AgentResult, BaseAgent
from core.utils import emi, inr, safe_div


class RiskAssessmentAgent(BaseAgent):
    key = "risk_assessment"
    name = "Risk Assessment Agent"
    model = "DSCR engine · weighted risk scorecard (NumPy)"
    description = "Repayment capacity, DSCR and low / medium / high risk grading."

    def run(self, ctx: AgentContext, fraud: dict | None = None, **kw) -> AgentResult:
        fin = ctx.data("financial_analysis")
        doc = ctx.data("document_intelligence")
        app, pol = ctx.app, ctx.policy
        if not fin.get("available"):
            return AgentResult(data={"available": False}, summary="Insufficient data: financial analysis unavailable",
                               status="insufficient_data")
        bank = doc["consolidated"]["bank"]
        txns = {t["id"]: t for t in bank["transactions"]}
        months = fin["months"]
        phase = "recalculated" if fraud else "preliminary"

        gross_m = fin["bank"]["gross_business_credits_monthly"]
        recurring_m = fin["bank"]["recurring_credits_monthly"]
        op_out_m = fin["operating_outflow_monthly"]
        existing_emi = max(float(app["existing_emi"]), fin["emi_detected_monthly"])
        rate = pol["indicative_rate"]
        tenure = int(app["tenure_months"]) or pol["default_tenure_months"]
        proposed_emi = emi(float(app["loan_amount"]), rate, tenure)
        debt_service = existing_emi + proposed_emi

        if fraud is None:
            # Take the bank figures at face value: everything classified as business credit counts.
            revenue_m, basis = gross_m, "Bank business credits as presented (before fraud evidence)"
            excluded_c, excluded_d = 0.0, 0.0
        else:
            ex_c = [txns[i]["amount"] for i in fraud.get("excluded_credit_ids", []) if i in txns]
            ex_d = [txns[i]["amount"] for i in fraud.get("excluded_debit_ids", []) if i in txns]
            # flagged credits that were already set aside by the Financial agent are not subtracted twice
            already = set(fin["bank"]["large_credit_ids"])
            extra_c = [txns[i]["amount"] for i in fraud.get("excluded_credit_ids", []) if i in txns and i not in already]
            excluded_c = sum(extra_c) + fin["bank"]["large_credits_total"]
            excluded_d = sum(ex_d)
            revenue_m = max(0.0, gross_m - excluded_c / months)
            basis = (f"Verified revenue: gross credits less {inr(excluded_c)} of flagged / unusual credits "
                     f"pending investigation")
        noi_m = revenue_m - op_out_m
        dscr = safe_div(noi_m, debt_service, 0.0)
        # Stress test: sales fall by the policy %. Purchases (stock / raw material) fall with sales; salaries, rent,
        # utilities, tax and cash withdrawals are treated as fixed. The variable share comes from the statement itself.
        exp = fin.get("expenses", {})
        op_total = sum(v for k, v in exp.items() if k not in ("emi_loan", "owner_drawings")) or 1.0
        variable_share = min(1.0, exp.get("purchases_operating", 0.0) / op_total)
        drop = pol["stress_revenue_drop"]
        stressed_noi = revenue_m * (1 - drop) - op_out_m * (1 - variable_share * drop)
        dscr_stress = safe_div(stressed_noi, debt_service, 0.0)

        # ---- scorecard (higher points = higher risk) ----
        comps = []

        def add(name, pts, maxpts, why):
            comps.append({"factor": name, "points": pts, "max": maxpts, "reason": why})

        if dscr <= 1.0: p = 40
        elif dscr < pol["min_dscr"]: p = 30
        elif dscr < 1.5: p = 20
        elif dscr < 2.0: p = 10
        else: p = 0
        add("DSCR", p, 40, f"DSCR {dscr:.2f}× vs policy minimum {pol['min_dscr']:.2f}×")

        declared = float(app["declared_monthly_revenue"])
        var = safe_div(declared - revenue_m, declared, 0.0)
        p = 20 if var > 0.40 else 12 if var > 0.20 else 5 if var > 0.10 else 0
        add("Declared vs verified revenue", p, 20, f"Verified revenue is {var:.0%} below the declared figure" if var > 0 else "Declared revenue supported")

        fr_counts = (fraud or {}).get("counts", {"high": 0, "medium": 0})
        p = 20 if fr_counts.get("high") else 10 if fr_counts.get("medium") else 0
        add("Transaction-integrity flags", p, 20,
            f"{fr_counts.get('high', 0)} high / {fr_counts.get('medium', 0)} medium flag(s)" if fraud else "Fraud evidence not yet received")

        cv = fin["revenue_cv"]
        add("Revenue stability", 10 if cv > 0.5 else 5 if cv > 0.3 else 0, 10, f"Coefficient of variation {cv:.2f}")
        b = fin["bounces"]
        add("Returned instruments", 10 if b >= 3 else 5 if b >= 1 else 0, 10, f"{b} returned instrument(s)")
        v = float(app["vintage_years"])
        add("Business vintage", 10 if v < pol["min_vintage_years"] else 5 if v < 3 else 0, 10, f"{v:g} year(s) in business")
        add("Liquidity buffer", 5 if fin["avg_balance"] < proposed_emi else 0, 5,
            f"Average balance {inr(fin['avg_balance'])} vs proposed EMI {inr(proposed_emi)}")
        if not fin["statement_integrity_ok"]:
            add("Statement integrity", 10, 10, "Running balance breaks in the statement")
        score = min(100, sum(c["points"] for c in comps))
        category = "Low" if score < 30 else "Medium" if score < 55 else "High"

        snap = {
            "phase": phase, "verified_revenue_monthly": round(revenue_m, 2), "operating_outflow_monthly": round(op_out_m, 2),
            "noi_monthly": round(noi_m, 2), "existing_emi": round(existing_emi, 2), "proposed_emi": round(proposed_emi, 2),
            "debt_service_monthly": round(debt_service, 2), "dscr": round(dscr, 3), "dscr_stressed": round(dscr_stress, 3), "stress_variable_cost_share": round(variable_share, 3),
            "risk_score": score, "risk_category": category, "components": comps, "basis": basis,
            "excluded_credits_total": round(excluded_c, 2), "excluded_debits_total": round(excluded_d, 2),
            "meets_policy_dscr": dscr >= pol["min_dscr"], "indicative_rate": rate, "tenure_months": tenure,
            "max_affordable_emi": round(max(0.0, noi_m / pol["min_dscr"] - existing_emi), 2),
        }
        ctx.trace(f"[{phase}] revenue {inr(revenue_m)}/mo − operating outflow {inr(op_out_m)} = NOI {inr(noi_m)}/mo; "
                  f"debt service {inr(debt_service)}/mo → DSCR {dscr:.2f}×; score {score} ({category})")
        data = {"available": True, "current": snap}
        prev = kw.get("previous")
        data["preliminary"] = prev if prev else snap
        data["final"] = snap if fraud else None
        return AgentResult(data=data,
                           summary=f"{phase.title()}: DSCR {dscr:.2f}× · risk {category} ({score}/100)",
                           evidence=[{"ref": "DSCR", "doc": "computed",
                                      "note": f"{inr(noi_m)} NOI ÷ {inr(debt_service)} debt service = {dscr:.2f}×"}])
