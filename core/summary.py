"""Plain-English case summary for the analyst and the credit officer.

Hybrid design ("facts from the agents, words from the LLM, checked by Python"):
  1. build_facts()  – the agents' findings become a short list of facts, each tagged with the agent that found it
                      and a severity (serious / concern / good). This list is the ONLY thing the summary may say.
  2. template       – a deterministic summary from those facts. Always produced; it is the result whenever the AI
                      is off, fails, or its answer does not pass the checks.
  3. LLM rewording  – the masked fact list goes to the configured LLM (Groq / Grok / Claude), which only rewords it.
  4. verification   – the answer is refused unless: every number in it appears in the facts, it uses no decision
                      words (the recommendation is shown separately and never comes from the LLM), every serious
                      fact is kept, it cites only real fact ids, and it keeps the next steps one-for-one.

The LLM never decides anything and never sees names, PAN, GSTIN, Aadhaar or account numbers."""
from __future__ import annotations

import json
import re
from datetime import datetime

import config
from core import db, llm, privacy
from core.utils import inr

PROMPT_VERSION = "summary-v1"

AGENT_NAMES = {
    "document_intelligence": "Document check", "financial_analysis": "Financial analysis",
    "fraud_detection": "Fraud screening", "risk_assessment": "Repayment capacity",
    "compliance": "Compliance & identity", "loan_structuring": "Loan structuring",
}
# tone for the banner + the fixed headline. The recommendation itself always comes from the agents, never the LLM.
VERDICTS = {
    "APPROVE": ("ok", "The checks support this loan."),
    "CONDITIONAL_APPROVE": ("warn", "The checks support this loan, with conditions to settle first."),
    "REFER_TO_OFFICER": ("warn", "Some points could not be cleared automatically and need an officer's review."),
    "REQUEST_DOCUMENTS": ("warn", "More documents are needed before a decision can be made."),
    "IDENTITY_MISMATCH": ("bad", "Stop: the documents do not belong to the applicant."),
}
_SEVERITY = {"high": "serious", "medium": "concern", "low": "concern", "ok": "good"}
_RANK = {"serious": 0, "concern": 1, "good": 2}
_DECISION_WORDS = re.compile(r"\b(approv\w*|reject\w*|declin\w*|sanction\w*|disburs\w*)\b", re.I)
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
MAX_POINTS = 7


# ------------------------------------------------------------------------------------------------ facts
def _pct(detail: str) -> str:
    m = re.search(r"\((\d+)%", detail or "")
    return f" ({m.group(1)}% similar)" if m else ""


def build_facts(app: dict, results: dict) -> dict:
    """Everything the summary is allowed to say. Holds no personal identifiers: identity failures are described
    by check name and similarity only, never by the names themselves."""
    di, fin = results.get("document_intelligence") or {}, results.get("financial_analysis") or {}
    fr, risk = results.get("fraud_detection") or {}, results.get("risk_assessment") or {}
    comp, loan = results.get("compliance") or {}, results.get("loan_structuring") or {}
    code = loan.get("recommendation")
    facts: list[dict] = []

    def add(agent: str, severity: str, text: str) -> None:
        facts.append({"agent": agent, "severity": severity, "text": text.strip()})

    # compliance & identity
    if comp.get("available"):
        checks = comp.get("checklist") or []
        for c in checks:
            if c.get("identity") and c.get("status") == "fail":
                add("compliance", "serious", f"{c['group']}: the name on this document does not match the name on the application "
                                             f"form{_pct(c.get('detail'))} (check “{c['item']}” failed), so the document may belong "
                                             f"to someone else.")
        for c in checks:
            if not c.get("identity") and c.get("status") in ("fail", "warn"):
                add("compliance", "serious" if c["status"] == "fail" else "concern", f"{c['group']}: {c['item']} – {c.get('detail') or c['status']}.")
        for m in comp.get("missing") or []:
            add("compliance", "concern", f"Missing: {m}.")
        n = (comp.get("counts") or {})
        if comp.get("status") == "COMPLIANT":
            add("compliance", "good", f"All {n.get('total', 0)} compliance checks passed (KYC, GST, income tax and bank policy).")

    # documents that a person must check
    for d in di.get("documents") or []:
        rv = d.get("review") or {}
        if rv.get("required"):
            why = "; ".join(rv.get("reasons") or [])[:220] or "it could not be read reliably"
            add("document_intelligence", "concern", f"The {d.get('type_label') or 'document'} needs a person to check it: {why}.")
    for t in di.get("missing_types") or []:
        add("document_intelligence", "concern", f"No {str(t).replace('_', ' ')} was found among the uploaded files.")

    # financial findings (already plain sentences written by the Financial agent)
    if fin.get("available"):
        for f in fin.get("findings") or []:
            add("financial_analysis", _SEVERITY.get(f.get("severity"), "concern"), f["text"])

    # fraud screening
    if fr.get("available"):
        flagged = [t for t in fr.get("flagged") or [] if t.get("severity") == "high"]
        for t in flagged[:3]:
            date = datetime.fromisoformat(t["date"]).strftime("%d-%b-%Y") if t.get("date") else ""
            why = "; ".join((t.get("reasons") or [])[:2])
            add("fraud_detection", "serious", f"A {t.get('direction', 'transaction')} of {inr(t['amount'])} on {date} looks unusual: {why}.")
        if not (fr.get("counts") or {}).get("flagged"):
            add("fraud_detection", "good", f"None of the {(fr.get('counts') or {}).get('total', 0)} transactions looked suspicious.")
        elif len(flagged) < (fr.get("counts") or {}).get("flagged", 0):
            c = fr["counts"]
            add("fraud_detection", "concern", f"{c['flagged']} transaction(s) in total were flagged for a person to review "
                                              f"({c.get('high', 0)} high, {c.get('medium', 0)} medium).")

    # repayment capacity – not meaningful for documents of another person
    rf = (risk.get("final") or risk.get("current") or {}) if risk.get("available") else {}
    min_dscr = config.POLICY["min_dscr"]
    if rf and rf.get("dscr") is not None and code != "IDENTITY_MISMATCH":
        ok = rf["dscr"] >= min_dscr
        add("risk_assessment", "good" if ok else "serious",
            f"Ability to repay (DSCR) is {rf['dscr']:.2f}× on verified income of {inr(rf['verified_revenue_monthly'])}/month; "
            f"the bank's minimum is {min_dscr:.2f}×.")
        if rf.get("dscr_stressed") is not None and rf["dscr_stressed"] < 1:
            add("risk_assessment", "concern", f"If sales fell by 20%, DSCR would drop to {rf['dscr_stressed']:.2f}× – the EMIs would not be covered.")
        add("risk_assessment", "good" if rf["risk_category"] == "Low" else "concern" if rf["risk_category"] == "Medium" else "serious",
            f"Overall risk grade: {rf['risk_category']} (score {rf['risk_score']}/100).")

    facts.sort(key=lambda f: _RANK[f["severity"]])                  # stable: agent order kept within a severity
    for i, f in enumerate(facts, 1):
        f["id"] = f"F{i}"

    steps = [c for c in loan.get("conditions") or [] if not c.startswith("Failed identity check")]
    if code == "APPROVE" and not steps:
        steps = ["No open conditions – the officer can decide on the basis of this report."]

    numbers: list[list[str]] = [["Requested", f"{inr(app['loan_amount'])} · {app['tenure_months']} months"]]
    if loan.get("available"):
        numbers += [["Suggested loan", inr(loan["suggested_amount"])],
                    ["EMI", f"{inr(loan['emi_min'])} – {inr(loan['emi_max'])}"],
                    ["Interest", f"{loan['rate_min']:g}% – {loan['rate_max']:g}%"]]
    if rf and rf.get("dscr") is not None and code != "IDENTITY_MISMATCH":
        numbers += [["Verified income", f"{inr(rf['verified_revenue_monthly'])}/month"],
                    ["Declared income", f"{inr(app['declared_monthly_revenue'])}/month"],
                    ["DSCR", f"{rf['dscr']:.2f}× (min {min_dscr:.2f}×)"], ["Risk", rf["risk_category"]]]
    tone, headline = VERDICTS.get(code, ("bad", "The analysis could not be completed."))
    return {"verdict": {"code": code, "label": loan.get("recommendation_label") or "No recommendation", "tone": tone,
                        "headline": headline},
            "facts": facts, "next_steps": steps, "numbers": numbers}


# ------------------------------------------------------------------------------------------------ template
def template_summary(facts: dict) -> dict:
    fs = facts["facts"]
    n = {s: sum(f["severity"] == s for f in fs) for s in _RANK}
    parts = []
    if n["serious"]:
        parts.append(f"{n['serious']} serious issue(s)")
    if n["concern"]:
        parts.append(f"{n['concern']} point(s) to check")
    found = " and ".join(parts) if parts else "no issues"
    overview = f"{facts['verdict']['headline']} The agents found {found}; {n['good']} check(s) were fine."
    keep = [f for f in fs if f["severity"] == "serious"]
    keep += [f for f in fs if f["severity"] != "serious"][:max(0, MAX_POINTS - len(keep))]
    return {"overview": overview, "points": [_point(f, f["text"]) for f in keep], "next_steps": list(facts["next_steps"])}


def _point(f: dict, text: str) -> dict:
    return {"fact_id": f["id"], "agent": f["agent"], "agent_name": AGENT_NAMES.get(f["agent"], f["agent"]),
            "severity": f["severity"], "text": text}


# ------------------------------------------------------------------------------------------------ LLM rewording
SYSTEM_PROMPT = """You rewrite the findings of a bank's loan-underwriting system as a short plain-English summary for
branch staff (an analyst and the credit officer). Strict rules:
1. Use ONLY the facts given. Never add a reason, number, name, date or opinion that is not in them.
2. Copy every number exactly as written (same digits, ₹ sign, commas, %, ×). Never round, convert to lakh/crore or calculate.
3. Never state or hint at a decision. Do not use the words approve, approval, reject, decline, sanction or disburse –
   the system shows its recommendation separately.
4. overview: 2–3 short sentences explaining the overall situation to a non-technical reader.
5. points: one entry per fact, most important first, each with that fact's id and ONE plain sentence of at most 30
   words. Include EVERY fact with importance "serious" or "concern", and at most 3 of the "good" ones.
   Say only what the fact says: do not add causes, sources or explanations of your own.
6. next_steps: rewrite each given next step as one short instruction (at most 25 words), same meaning, same order,
   same count. Do not add steps.
7. Use everyday words; explain any term (e.g. "ability to repay (DSCR)"). Keep placeholders like [APPLICANT_NAME] as they are."""

_S = {"type": "string"}
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["overview", "points", "next_steps"], "properties": {
    "overview": _S,
    "points": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["fact_id", "text"],
                                          "properties": {"fact_id": _S, "text": _S}}},
    "next_steps": {"type": "array", "items": _S}}}


def _nums(text: str) -> set[float]:
    out = set()
    for m in _NUMBER.findall(text or ""):
        try:
            out.add(round(float(m.replace(",", "")), 4))
        except ValueError:
            pass
    return out


def verify(answer: dict, facts: dict, source_text: str) -> str | None:
    """None when the LLM answer may be shown; otherwise the reason it was refused."""
    if not isinstance(answer, dict):
        return "the answer was not a JSON object"
    overview, points, steps = answer.get("overview"), answer.get("points"), answer.get("next_steps")
    if not isinstance(overview, str) or not isinstance(points, list) or not isinstance(steps, list):
        return "the answer is missing a field"
    if not overview.strip() or len(overview) > 700:
        return "the overview is empty or too long"
    ids = {f["id"]: f for f in facts["facts"]}
    seen = []
    for p in points:
        if not isinstance(p, dict) or p.get("fact_id") not in ids:
            return f"it cited a fact that does not exist ({(p or {}).get('fact_id') if isinstance(p, dict) else p!r})"
        if p["fact_id"] in seen:
            return f"it repeated fact {p['fact_id']}"
        if not isinstance(p.get("text"), str) or not p["text"].strip() or len(p["text"]) > 320:
            return f"the sentence for {p['fact_id']} is empty or too long"
        seen.append(p["fact_id"])
    missing = [f["id"] for f in facts["facts"] if f["severity"] != "good" and f["id"] not in seen]
    if missing:
        return f"it left out finding(s) {', '.join(missing)}"
    if len(steps) != len(facts["next_steps"]) or any(not isinstance(s, str) or not s.strip() or len(s) > 300 for s in steps):
        return "it did not keep the next steps one-for-one"
    allowed = _nums(source_text) | {0.0, 1.0}
    written = " ".join([overview] + [p["text"] for p in points] + steps)
    invented = sorted(_nums(written) - allowed)
    if invented:
        return "it wrote number(s) that are not in the findings: " + ", ".join(("%.4f" % v).rstrip("0").rstrip(".") for v in invented[:5])
    # decision words are allowed only where a finding or next step itself uses them – never because of the label
    basis = " ".join([f["text"] for f in facts["facts"]] + list(facts["next_steps"]))
    banned = {w.lower() for w in _DECISION_WORDS.findall(written)} - {w.lower() for w in _DECISION_WORDS.findall(basis)}
    if banned:
        return "it used decision words (" + ", ".join(sorted(banned)) + ") – the recommendation is never left to the AI"
    if privacy.residual_findings(written):
        return "it contained an identifier"
    return None


def _llm_summary(app: dict, facts: dict) -> tuple[dict | None, dict]:
    """(summary or None, meta). Never raises."""
    meta = {"attempted": False}
    if not (llm.enabled() and config.LLM.get("summary", True)):
        meta["note"] = "AI rewording is off – summary generated from the agents' findings"
        return None, meta
    payload = {"recommendation_shown_separately": facts["verdict"]["label"],
               "facts": [{"id": f["id"], "source": AGENT_NAMES[f["agent"]], "importance": f["severity"], "text": f["text"]}
                         for f in facts["facts"]],
               "next_steps": facts["next_steps"], "key_numbers": dict(facts["numbers"])}
    masked = privacy.mask(json.dumps(payload, ensure_ascii=False, indent=1),
                          {"APPLICANT_NAME": app.get("applicant_name"), "BUSINESS_NAME": app.get("business_name")})
    leftover = privacy.residual_findings(masked.text)
    audit = (None, app.get("id"), None, config.LLM["provider"], config.LLM["model"], PROMPT_VERSION, len(masked.text), masked.summary())
    if leftover:
        meta["note"] = "privacy guard kept the findings from the AI (" + ", ".join(leftover) + ")"
        return None, meta
    meta["attempted"] = True
    try:
        resp = llm.extract_json(SYSTEM_PROMPT, masked.text, SCHEMA)
    except Exception as e:                                           # LLMError, network, anything: the template stands
        _audit(audit, "error", error=str(e)[:500])
        meta["note"] = f"AI rewording unavailable ({str(e)[:120]}) – summary generated from the agents' findings"
        return None, meta
    answer = masked.unmask(resp.get("data"))
    problem = verify(answer, facts, masked.unmask(masked.text))
    _audit(audit, "ok" if problem is None else "rejected", model=resp.get("model"), error=problem, response=answer, usage=resp.get("usage"))
    meta.update(model=resp.get("model"))
    if problem:
        meta["note"] = f"AI wording refused by the checks: {problem} – summary generated from the agents' findings"
        return None, meta
    by_id = {f["id"]: f for f in facts["facts"]}
    return {"overview": answer["overview"].strip(), "points": [_point(by_id[p["fact_id"]], p["text"].strip()) for p in answer["points"]],
            "next_steps": [s.strip() for s in answer["next_steps"]]}, meta


def _audit(audit: tuple, status: str, model=None, error=None, response=None, usage=None) -> None:
    key, app_id, doc_id, provider, model0, version, chars, summary = audit
    try:
        db.execute("INSERT INTO llm_extractions(cache_key,application_id,document_id,provider,model,prompt_version,input_chars,"
                   "masked_summary,status,error,response_json,usage_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (key or "summary", app_id, doc_id, provider, model or model0, version, chars, summary, status, error,
                    db.seal(response) if response is not None else None, db.dumps(usage) if usage else None, db.now()))
    except Exception:
        pass                                                           # auditing must never break the case


# ------------------------------------------------------------------------------------------------ entry point
def build(app: dict, results: dict, use_llm: bool = True) -> dict:
    facts = build_facts(app, results)
    text, meta = _llm_summary(app, facts) if use_llm else (None, {"note": "generated from the agents' saved findings"})
    source = "ai" if text else "template"
    text = text or template_summary(facts)
    return {"source": source, "model": meta.get("model") if source == "ai" else None, "note": meta.get("note"),
            "verdict": facts["verdict"], "numbers": facts["numbers"], **text,
            "generated_at": datetime.now().strftime("%d %b %Y %H:%M")}
