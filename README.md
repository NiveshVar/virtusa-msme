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
- **Desk view for daily users**: upload and see. A plain-English result names the agent behind each finding, with the decision buttons for the officer. The full agent workbench stays available for demos and audits.
- **Hybrid plain-English summary**: the agents supply the facts and the LLM (Groq, Grok or Claude) only rewords them. Python refuses any answer that invents a number, uses a decision word, drops a finding or changes the next steps, and then uses a built-in template instead.
- **Bank-grade data protection**: branch-level access control, ClamAV virus scanning, a sandboxed document worker, encryption at rest, two-factor sign-in, a tamper-evident audit log and a retention policy (see [Security](#security)).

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

## Desk view and plain-English summary

There are two views of the same case:

| | Desk (`/desk`) | Workbench (`/`, the case page) |
|---|---|---|
| For | analysts and officers in daily work | demos, the jury, auditors, IT |
| Shows | the recommendation, a short summary, findings tagged by agent, next steps, key numbers, the decision | agents, the A2A flow, traces and every output |

- **Analyst**: *Upload & analyse* starts the analysis as soon as the files are accepted. A progress bar shows the steps, then the result appears. The analyst never sees decision buttons.
- **Officer**: *Waiting for your decision* lists the cases assigned to them. Approval stays blocked on an identity mismatch.
- `UW_HOME=desk` makes the desk the page you land on after sign-in.

**How the summary is made** (`core/summary.py`):
1. **Facts.** The agents' findings become a list of facts. Each fact is tagged with its agent and a severity (serious / to check / OK). Identity failures are described without the names.
2. **Template.** A deterministic summary is always built from those facts.
3. **AI wording.** The masked facts go to the configured LLM, which is asked only to reword them.
4. **Verification.** The AI answer is shown only if it passes every check:
   - every number in it appears in the facts
   - it uses no decision words (the recommendation is always the agents', shown separately)
   - every serious and to-check finding is kept, and only real fact IDs are cited
   - the next steps stay one-for-one
   - no identifier slipped through

   Otherwise the template is shown, and the reason is recorded in the trace and in `llm_extractions`.

The summary appears in the desk view, at the top of the CAM PDF and in the officer's e-mail. `UW_AI_SUMMARY=0` keeps it template-only. Cases analysed before this feature get a template summary rebuilt from their saved findings.

---

## Security

| Threat | Control | Where |
|---|---|---|
| One branch reading another branch's customers | Every user and application has a branch. Lists, case pages, APIs, CAM downloads and the activity log show only the user's own branch; another branch's case answers **404** and is logged as `ACCESS_DENIED` | `web/app.py` `get_app_or_404` |
| Infected upload | Every file is scanned with **ClamAV** (clamd INSTREAM, or clamscan) *before* it is stored. A hit is blocked, logged as `MALWARE_BLOCKED` and kept encrypted in `data/quarantine/`. `UW_AV_REQUIRED=1` refuses uploads when no scanner is reachable | `core/antivirus.py` |
| Weaponised document (parser exploit, zip bomb, macro, PDF script) | Before storage, a structural check refuses: content that is not a real document, PDF JavaScript / launch actions / attachments, password-protected files, >150 pages, >80 MP images, zip bombs, macros/ActiveX and RTF objects | `core/extraction.py` `inspect_file` |
| Parser compromise | All parsing and OCR run in a **separate worker process**: isolated interpreter (`-I`), no secrets in its environment, network calls blocked, temp working folder, hard timeout with process-tree kill, memory/CPU limits on Linux. A file that times out goes to human review | `core/sandbox.py`, `core/sandbox_worker.py` |
| Stolen disk / backup | Uploads, CAM PDFs, outbox e-mails, quarantine, agent outputs, A2A payloads, traces and authenticator secrets are encrypted with **Fernet (AES-128-CBC + HMAC-SHA256)**; keys rotate via `UW_DATA_KEY=new,old`. SQLite `secure_delete` is on | `core/crypto.py` |
| Stolen password | Optional or mandatory (`UW_ENFORCE_MFA=1`) **TOTP two-factor sign-in** (RFC 6238, a used code cannot be replayed); lockout after 5 failures that survives restarts | `core/mfa.py`, `/account/security` |
| Unattended screen / stolen cookie | Signed out after 30 min idle (background polling does not count), 8 h maximum; `HttpOnly`, `SameSite`, `Secure` + HSTS behind HTTPS; strict CSP; pages not cached | `web/app.py` |
| Altered or deleted audit entries | The activity log is append-only (database triggers) and each entry carries an **HMAC chain** over the previous one; the Activity page and `tools/manage_users.py verify-audit` detect any edit | `core/activity_log.py` |
| Data kept forever / sent by e-mail | Decided cases older than `UW_RETENTION_DAYS` (365) are erased by `tools/purge_expired.py` (the decision record and audit stay). The CAM e-mail carries a link, not the PDF (`UW_EMAIL_ATTACH_CAM=1` to attach) | `core/retention.py` |
| CSV formula injection | Exported cells starting with `= + - @` are neutralised | `/activity.csv` |

**Production checklist:**
- Run ClamAV (`clamd`, `freshclam` for updates) and set `UW_AV_REQUIRED=1`.
- Set `UW_ENFORCE_MFA=1`, and set `UW_COOKIE_SECURE=1` behind HTTPS.
- Set a fixed `UW_SECRET_KEY`. Keep `UW_DATA_KEY` and `UW_AUDIT_KEY` in a key vault (or HSM), not on the data disk.
- Run the app in a container. Give the document worker its own `--network none` container for OS-level isolation.
- Schedule `python tools/purge_expired.py` daily, and run `pip-audit -r requirements.txt` in CI.

**Admin tools:**
- `tools/manage_users.py`: add a user with a role and branch, reset a password, move a branch, reset 2FA, verify the audit chain.
- `tools/decrypt_file.py`: decrypt a stored file for an authorised administrator.
- `tools/purge_expired.py [--dry-run]`: apply the retention policy.
- `tools/encrypt_existing.py`: one-time, encrypts data stored before this version. Safe to re-run.

---

## Tests

```bash
python tests/test_system.py       # 19 tests
python tests/test_ai_fallback.py  # 11 tests
python tests/test_security.py     # 18 tests
python tests/test_desk.py         # 12 tests
```

They cover:
- every file format, the A2A order and tamper detection
- SMTP, login, CSRF and lockout, and the full web flow
- name matching and the identity hard stop, including blocking an officer's approval
- masking, rejection of hallucinated or broken AI output, and KYC never being sent to an LLM
- the security controls:
  - branch isolation
  - a fake ClamAV blocking and quarantining a file
  - zip bomb, macro, PDF script, encrypted PDF, pixel-bomb and RTF-object rejection
  - a sandbox with no network and a timeout
  - encryption on disk
  - TOTP against the RFC 6238 test vectors, replay refused
  - idle timeout and lockout surviving a restart
  - audit-chain tamper detection and retention
- the desk view flow and the summary checks: invented numbers, decision words, dropped findings, unknown facts, an AI outage, and no names sent

No test calls a real LLM: the provider APIs are mocked.
`test_every_format_yields_same_transactions` needs LibreOffice installed for the legacy formats.

---

## Project structure

```
agents/          six agents + LLM fallback
core/            orchestrator, DB (SQLite), CAM report, mailer, audit log, privacy, validators,
                 extraction, sandbox worker, antivirus, encryption, 2FA, retention
web/             Flask app, templates, static JS/CSS
tests/           system and AI-fallback test suites
tools/           sample-document generators, user admin, decrypt, retention purge
test_docs/       ready-to-upload test cases (see test_docs/README.md)
sample_documents/ generated sample sets
config.py        credit policy, limits, LLM settings
run.py           entry point
```

Runtime data (the SQLite database, encrypted uploads, CAM PDFs and the outbox, and the auto-generated keys `.data_key` / `.audit_key` when no key is set in the environment) is written to `data/`, which is gitignored.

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
  - the security production checklist above
  - hosting in India, for RBI data-localisation
