# Agentic AI MSME Loan Underwriting Desk

A multi-agent system that underwrites MSME (small business) loans from the documents an applicant uploads.
Six specialist agents read the documents, analyse cash flow, check compliance, detect fraud, assess risk and
structure a loan offer. An orchestrator coordinates them, the system produces a Credit Appraisal Memo (CAM) PDF,
and a **human loan officer always makes the final decision**.

```
Login → New application + documents → AI Orchestrator → 6 agents → CAM report (PDF + e-mail) → Officer decision → Audit log
```

> Built for a hackathon / exhibition. Policy values are illustrative, not any bank's real credit policy.

---

## Highlights

- **Six cooperating agents** with agent-to-agent (A2A) requests through the orchestrator, parallel execution and failure isolation.
- **Any document format**: PDF (text or scanned), DOCX, XLSX, CSV, TXT, PNG and JPG. Legacy DOC, XLS, RTF and ODT need LibreOffice. The format is detected from the file content, not the extension.
- **No LLM required**. Parsing uses OCR, regex and table readers. An LLM is an *optional fallback* only for documents Python cannot read, it receives **masked text only**, and every value it returns is re-validated.
- **Explainable**: every number in the CAM traces back to a document, a formula or a rule.
- **Fraud flags, never convicts**: an Isolation Forest plus explainable rules (pass-through, round-tripping, structuring, bounces).
- **Identity hard stop**: if the documents belong to someone other than the applicant, approval is blocked in the UI, on the server and in the CAM.
- **Security basics**: login with roles, CSRF protection, account lockout, upload limits, Aadhaar stored masked, a full audit trail.

---

## The six agents

| # | Agent | File | What it does | Built with |
|---|---|---|---|---|
| 1 | Document Intelligence | `agents/document_intelligence_agent.py` | Detects the format, extracts text (OCR if needed), classifies the document (KYC, bank, GST, ITR) and parses its fields and transactions. Checks running balances for tampering. | pdfplumber, Tesseract, python-docx, openpyxl, regex |
| 2 | Financial Analysis | `agents/financial_analysis_agent.py` | Reconciles declared revenue with bank inflows, removes outliers, and measures recurring revenue, operating outflow and volatility (CV). A gap above 20% sends an A2A request to Fraud. | pandas, NumPy |
| 3 | Compliance | `agents/compliance_agent.py` | A 21-item checklist: PAN, Aadhaar (Verhoeff), GSTIN checksums, document recency, strict name matching across all documents, PAN cross-check. | Rule engine and name matcher |
| 4 | Risk Assessment | `agents/risk_assessment_agent.py` | EMI, DSCR, a stress test at −20% revenue, and a weighted scorecard giving Low, Medium or High. Recalculates after Fraud flags credits. | NumPy |
| 5 | Fraud Detection | `agents/fraud_detection_agent.py` | Isolation Forest (8 features) plus rules: pass-through, round-trip, cash structuring of ₹40k–49,999, large credits, bounces, round sums. | scikit-learn |
| 6 | Loan Structuring | `agents/loan_structuring_agent.py` | Finds the largest loan the cash flow supports at the risk-based rate. Recommends APPROVE, CONDITIONAL_APPROVE, REFER_TO_OFFICER, REQUEST_DOCUMENTS or IDENTITY_MISMATCH. | EMI/DSCR constraint solver |

Supporting modules:

| File | Purpose |
|---|---|
| `core/orchestrator.py` | Task plan, A2A router, parallel execution (Financial and Compliance together), failure isolation |
| `agents/llm_fallback.py`, `core/llm.py`, `core/privacy.py` | Optional LLM fallback, provider gateway, PII masking |
| `core/cam_report.py`, `core/mailer.py`, `core/activity_log.py` | CAM PDF (reportlab), e-mail (SMTP or `.eml`), audit log |
| `core/utils.py`, `core/validators.py` | Name matching, PAN, Aadhaar and GSTIN validators, helpers |
| `web/` | Flask app: login, application form, live agent view, decision page |

### Key formulas

```
EMI            = P·r·(1+r)^n / ((1+r)^n − 1)                  r = monthly rate, n = months
DSCR           = Net operating income / (existing EMI + proposed EMI)          minimum 1.25
Max EMI        = NOI / 1.25 − existing EMI
Max loan       = Max EMI · (1 − (1+r)^−n) / r                 floored to ₹25,000
Revenue gap    = (declared − bank-evidenced) / declared       > 20% → A2A investigation
Outlier limit  = max(₹1,00,000, 4 × median, Q3 + 3 × IQR)
```

The rate bands are Low 10.5–11.75%, Medium 12–13.5% and High 14–16%. High risk is capped at 60% of the requested amount.
All policy values live in `config.py` (`POLICY`).

---

## Quick start

### 1. Prerequisites

- Python 3.10+
- [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki), for scanned PDFs and images. On Windows, the default install path `C:\Program Files\Tesseract-OCR` is detected automatically.
- *Optional:* LibreOffice, only for legacy `.doc`, `.xls`, `.rtf` and `.odt` files.

### 2. Install and run

```bash
git clone https://github.com/NiveshVar/virtusa-msme.git
cd virtusa-msme
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # optional: change passwords, enable the LLM fallback
python run.py               # open http://127.0.0.1:5000
```

On Windows, if the ₹ sign causes console errors, run `$env:PYTHONIOENCODING="utf-8"` first.

### 3. Log in

| User | Password (default) | Can |
|---|---|---|
| `officer` | `Officer@123` | upload, run, **approve or reject** |
| `analyst` | `Analyst@123` | upload and run, cannot decide |

Change these with `UW_OFFICER_PASSWORD` and `UW_ANALYST_PASSWORD` in `.env`.

---

## Try it with the test documents

Ready-made document sets are in **`test_docs/`**. See [`test_docs/README.md`](test_docs/README.md) for the exact form values for each one.

| Folder | Applicant / business | Expected result |
|---|---|---|
| `01_clean_approve` | Rajesh Kumar / Sri Lakshmi Textiles | COMPLIANT, DSCR ≈ 1.35×, Low risk, **APPROVE** |
| `02_mismatch_fraud_flag` | Rajesh Kumar / Sri Lakshmi Textiles | 40% revenue gap, ₹8L pass-through flagged, High risk, **REFER_TO_OFFICER** with a reduced offer |
| `03_custom_clean` | Priya Sharma / Annapurna Foods | **APPROVE** |
| `04_custom_mismatch` | Priya Sharma / Annapurna Foods | Fraud flags, **REFER_TO_OFFICER** |
| any folder, wrong names | e.g. "Nivesh" / "Garage" | **IDENTITY_MISMATCH**: hard stop, Approve disabled |

Example form for `01_clean_approve`: loan ₹10,00,000, 60 months, declared monthly revenue ₹3,00,000,
existing EMI ₹15,000, 6 years in business, purpose "Working capital".


To regenerate the documents:

```bash
python tools/make_sample_docs.py --alt       # sample_documents/ (clean, mismatch, alt formats)
python tools/make_case_docs.py --applicant "X" --business "Y" --declared 250000 --emi 10000 --out test_docs/05_mine
```

---

## Optional LLM fallback

The desk runs **fully offline by default** (`LLM_PROVIDER=none`). When it is turned on:

1. **Python parsers run first.** Most documents never touch an LLM.
2. **Only if extraction fails** (unknown layout, no bank rows found, no GST or ITR figures), the extracted text is **masked locally**:
   - PAN, GSTIN and names are replaced with placeholders, which are restored locally afterwards.
   - Aadhaar, account numbers, phone numbers, e-mail addresses, UPI IDs and dates of birth are redacted.
   - A second leak check refuses to send the text if any identifier is still visible.
3. **Python re-validates the answer.** Every value must appear verbatim in the document, checksums must pass, and bank rows must reconcile with the running balance.
4. **Anything that fails** is marked "Needs human verification", and that document's data is not used.

Some documents are never sent: **KYC documents**, and statements whose running balance does not reconcile (a tampering signal).
The LLM never decides anything and never computes DSCR, risk or loan figures.

```ini
# .env
LLM_PROVIDER=groq            # none | groq | anthropic | xai
GROQ_API_KEY=gsk_...         # testing (default model openai/gpt-oss-120b)
# ANTHROPIC_API_KEY=...      # production (default model claude-haiku-5-5)
# XAI_API_KEY=...            # Grok (default model grok-4.3)
# LLM_MODEL=                 # optional override
```

Every LLM call is audited (the `llm_extractions` table and the activity log record metadata only). Answers are cached by document content.
Use free or test tiers **only with sample documents**. Real applicant data needs a provider under a data-processing agreement, or a self-hosted model.

---

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `UW_HOST` / `UW_PORT` | `127.0.0.1` / `5000` | Server address |
| `UW_SECRET_KEY` | random | Flask session key (set this in production) |
| `UW_OFFICER_PASSWORD` / `UW_ANALYST_PASSWORD` | demo values | Login passwords |
| `UW_STEP_DELAY` | `0.8` | Seconds between visible agent stages (`0` = full speed) |
| `UW_BASE_URL` | `http://localhost:5000` | Link placed in the CAM e-mail |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` | unset | Real e-mail. If unset, the `.eml` file is saved in `data/outbox/` |
| `LLM_PROVIDER`, `*_API_KEY`, `LLM_MODEL` | `none` | Optional LLM fallback (see above) |

See `.env.example` for the full list.

---

## Tests

```bash
python tests/test_system.py       # 17 tests
python tests/test_ai_fallback.py  # 11 tests
```

They cover:
- every file format, the A2A order and tamper detection
- SMTP, login, CSRF and lockout, and the full web flow
- name matching and the identity hard stop, including blocking an officer's approval
- masking, rejection of hallucinated or broken AI output, and KYC never being sent to an LLM

No test calls a real LLM: the provider APIs are mocked.
`test_every_format_yields_same_transactions` needs LibreOffice installed for the legacy formats.

---

## Project structure

```
agents/          six agents + LLM fallback
core/            orchestrator, DB (SQLite), CAM report, mailer, audit log, privacy, validators
web/             Flask app, templates, static JS/CSS
tests/           system and AI-fallback test suites
tools/           sample-document generators
test_docs/       ready-to-upload test cases (see test_docs/README.md)
sample_documents/ generated sample sets
config.py        credit policy, limits, LLM settings
run.py           entry point
```

Runtime data (the SQLite database, uploads, CAM PDFs and the outbox) is written to `data/`, which is gitignored.

---

## Limitations and notes

- **Illustrative policy**: the minimum DSCR (1.25), maximum loan (₹50L), minimum vintage (2 years) and rate bands are demo values, not a real bank's policy.
- **No trained credit model**: without labelled repayment data, Risk uses a transparent scorecard.
- **No live government verification yet**: PAN, GSTIN and Aadhaar are checked by format and checksum only. The planned integrations are the NSDL PAN API, the GSTN API and Account Aggregator.
- **OCR quality** depends on the scan. Low-confidence reads are flagged for review.
- **Human in the loop**: agents never auto-reject. Only an officer's decision changes a case's outcome.
- **Production deployment** needs:
  - real secrets
  - a production server such as waitress or gunicorn, behind HTTPS
  - PostgreSQL instead of SQLite
  - encryption at rest
  - hosting in India, for RBI data-localisation
