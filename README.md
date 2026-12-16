# Agentic AI MSME Loan Underwriting Desk

Working Python application: login → application + documents (PDF / DOC / DOCX / images / XLS / CSV / TXT) →
AI Orchestrator → six specialist agents → CAM report (PDF) e-mailed to the officer → human decision → activity log.

## Run
```
pip install -r requirements.txt        # plus system packages: tesseract-ocr, libreoffice (for .doc)
python run.py                          # http://127.0.0.1:5000
```
Logins: `officer / Officer@123` (can decide) · `analyst / Analyst@123` (can upload/run, cannot decide). Change via env vars.

Try it: `python tools/make_sample_docs.py --alt` creates `sample_documents/mismatch/` (the jury scenario: declared ₹5,00,000/month,
bank ≈ ₹3,00,000/month, one ₹8,00,000 credit that leaves next day) and `alt_formats/` (same statement as xlsx, csv, docx, legacy doc, png, jpg, scanned pdf, txt).
Use applicant "Rajesh Kumar", "Sri Lakshmi Textiles", ₹10,00,000, 60 months, declared ₹5,00,000, EMI ₹15,000, 6 years.

## Files (one per agent)
| File | Agent | Model / library |
|---|---|---|
| agents/document_intelligence_agent.py | Document Intelligence | Tesseract OCR, pdfplumber, python-docx, openpyxl, regex NER, PAN/Aadhaar(Verhoeff)/GSTIN validators |
| agents/financial_analysis_agent.py | Financial Analysis | pandas + NumPy (reconciliation, outliers, trend, CV) |
| agents/fraud_detection_agent.py | Fraud Detection | scikit-learn IsolationForest + explainable rules |
| agents/risk_assessment_agent.py | Risk Assessment | DSCR engine + weighted scorecard (NumPy) |
| agents/compliance_agent.py | Compliance | rule engine, fuzzy name match, cross-document checks |
| agents/loan_structuring_agent.py | Loan Structuring | EMI/DSCR constraint solver |
| agents/llm_fallback.py | Document Intelligence (fallback) | optional Claude API call on masked text + Python grounding/validation |
| core/privacy.py · core/llm.py | Data masking · LLM gateway | PAN/GSTIN/name pseudonyms, Aadhaar/account/phone/e-mail redaction · one Anthropic client, one key |
| core/orchestrator.py | AI Orchestrator | task plan, A2A router, parallel execution, failure isolation |
| core/cam_report.py · core/mailer.py · core/activity_log.py | CAM PDF · e-mail · audit log | reportlab · smtplib |

## Hybrid document extraction (optional AI fallback)
1. **Python parsers first** (OCR, regex, table readers). Most documents never touch an AI.
2. **Only if extraction fails** (unrecognised document, no bank rows, no GST turnover, no ITR figures) the text is
   **masked** and sent to the LLM: PAN / GSTIN / applicant and business names become placeholders (restored locally
   afterwards), Aadhaar, account numbers, phone, e-mail, UPI IDs and date of birth are redacted. A second check refuses
   to send anything if an identifier is still visible. Documents are never truncated: too large → human.
3. **Python re-validates the answer**: every date, amount, PAN and GSTIN must appear verbatim in the document;
   PAN/GSTIN checksums must pass; bank rows must reconcile with the running balance.
4. **Anything that fails → "Needs human verification"**, shown in the UI, the compliance checklist and the CAM; that
   document's data is not used by the agents.

Never sent to the AI: **KYC documents**, and **statements whose running balance does not reconcile** (a tampering
signal, kept for the Compliance/Fraud agents). The AI never classifies a document as KYC, never decides, and never
does the DSCR/risk/loan maths.

Turn it on (one key for the whole system), in `.env` or the environment:
```
# testing – Groq free tier                  # production – Claude Haiku
LLM_PROVIDER=groq                           LLM_PROVIDER=anthropic
GROQ_API_KEY=gsk_...                        ANTHROPIC_API_KEY=sk-ant-...
# default model openai/gpt-oss-120b         # default model claude-haiku-5-5
```
(`LLM_PROVIDER=xai` + `XAI_API_KEY` for Grok is also supported; default model `grok-4.3`.)
Switching provider is configuration only: masking, validation, audit and human review are identical for both.
Use only sample / test documents with the Groq or Grok settings; real applicant data should go through the production
provider under a data-processing agreement. Grok requests are sent with `store: false`. Live-tested on Groq (`openai/gpt-oss-120b`): the 86-row sample statement in an unknown layout was extracted, grounded and reconciled in ~25 s.
With `LLM_PROVIDER=none` (default) the desk is fully offline and unreadable documents go straight to a human.
Every AI call is audited (`llm_extractions` table + `LLM_EXTRACTION_ACCEPTED/REJECTED` in the activity log, metadata
only) and the masked answer is cached by content, so a re-run does not pay twice.

## Honest notes
* **E-mail**: real SMTP when `SMTP_HOST` is set (tested against a live local SMTP server). Otherwise the full `.eml` is saved in `data/outbox/` and the UI/log say "not sent". Failures are shown, never hidden.
* **No trained credit model**: Risk uses a transparent scorecard because there is no labelled repayment data. Policy limits (`config.py`) are illustrative.
* **Fraud agent flags, never convicts**; the Loan agent never auto-rejects; only an officer decision changes a case's outcome.
* **OCR** quality depends on scan quality; low-confidence reads are flagged. Aadhaar is stored masked (last 4 digits).
* `UW_STEP_DELAY` only paces the UI so agents are visible one by one; set 0 for full speed.
* Demo passwords and the dev server are for exhibition use; set real secrets and use waitress/gunicorn behind HTTPS otherwise.

## Tests
`python tests/test_system.py` (13 tests: all file formats, A2A order, tamper detection, SMTP, login/CSRF/lockout, full web flow).
`python tests/test_ai_fallback.py` (11 tests: masking, offline → human review, accepted only after validation, hallucinated
value rejected, broken arithmetic rejected, KYC/tampered statements never sent, real Claude SDK, Groq and Grok REST request shapes against local mocks).
No test calls a real LLM.
# msme
