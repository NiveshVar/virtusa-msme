# Test documents – upload these in the app

Every person, number and ID in here is fictitious. PAN, GSTIN and Aadhaar carry valid checksums so the validators run.
To recreate them, see "Regenerate" at the bottom.

## How to run the app
```powershell
cd D:\visutra\msme
pip install -r requirements.txt          # once
python run.py                            # open http://127.0.0.1:5000
```
Log in as **officer / Officer@123** (can approve or reject) or **analyst / Analyst@123** (can upload and run only).
Then: **New application** → fill the form with the values below → attach the files → submit → **Run underwriting**.
Watch the agents work, open the CAM PDF, then record a decision as the officer.

Settings live in `.env`:
* `LLM_PROVIDER=none` → fully offline (no AI at all)
* `LLM_PROVIDER=groq` (your current setting) → AI fallback only for documents the parsers cannot read
* `UW_STEP_DELAY=0` → no pause between agents (0.8 s by default, so you can watch them one by one)

---

## 01_clean_approve – a healthy applicant (expect: approve / few flags)
Upload all 4 files. Form:

| Field | Value |
|---|---|
| Applicant name | Rajesh Kumar |
| Business name | Sri Lakshmi Textiles |
| Business type | Textile manufacturing |
| Loan amount | 1000000 |
| Tenure (months) | 60 |
| Declared monthly revenue | 300000 |
| Existing EMI | 15000 |
| Vintage (years) | 6 |

## 02_mismatch_fraud_flag – the "jury" scenario (expect: flags + reduced/conditional offer)
Same form as 01, **but declared monthly revenue = 500000**. Upload the 4 top-level files.
What the agents should catch:
* the bank statement shows only about ₹3,00,000/month against ₹5,00,000 declared → Financial asks Fraud to investigate (A2A)
* one ₹8,00,000 credit on 28-Aug that goes out again on 29-Aug (round-trip) → Fraud flags it
* GST and ITR figures are inflated to match the claim, not the bank → Compliance flags the inconsistency

`alt_formats/` holds the **same bank statement** as CSV, XLSX, DOCX, TXT, a scanned PDF, PNG and JPG.
Upload any one of them **instead of** `bank_statement.pdf` to test that format (the scans use Tesseract OCR).

## 03_custom_clean – a second applicant (expect: approve)
| Field | Value |
|---|---|
| Applicant name | Priya Sharma |
| Business name | Annapurna Foods |
| Business type | Food processing |
| Loan amount | 1500000 |
| Tenure (months) | 60 |
| Declared monthly revenue | 400000 |
| Existing EMI | 20000 |
| Vintage (years) | 5 |

Upload the 4 top-level files.

## 04_custom_mismatch – same applicant, overstated revenue (expect: flags)
Same form as 03. The bank shows about 60% of the declared revenue, and there is a large credit on 25-Sep that leaves the next day.

## Testing the AI fallback (03 or 04 → `ai_fallback_demo/`)
`bank_statement_register.txt` is the same statement in a layout the rule-based parser **cannot** read.
Upload it **instead of** `bank_statement.pdf`:
* with `LLM_PROVIDER=none` → the document is marked **"Needs human verification"**
* with `LLM_PROVIDER=groq` / `anthropic` → the text is masked, sent to the LLM, and every value is re-checked;
  the activity log shows `LLM_EXTRACTION_ACCEPTED` or `LLM_EXTRACTION_REJECTED`

## Identity tests (names on the form must match the documents)
Use the 01_clean_approve files with these names on the form:

| Applicant name | Business name | Expected result |
|---|---|---|
| Rajesh Kumar | Sri Lakshmi Textiles | Compliant → Recommend approval |
| rajesh | Sri Lakshmi Textiles | Conditional (first name only) → Conditional approval, "confirm the full, exact name" |
| Rajesh Kumar | Siva Textiles | **Identity mismatch** (different business) → hard stop, Approve disabled |
| nivesh | garage | **Identity mismatch** (another person's documents) → hard stop, Approve disabled |

An identity mismatch shows no amount, rate or EMI, and the officer can only Reject or Request documents.

## Extra negative tests you can try
* Upload **only** the KYC file → the agents should report insufficient data and missing documents
* Upload 01's documents with 03's form (Priya Sharma / Annapurna Foods) → identity mismatch, hard stop

## Regenerate
```powershell
$env:PYTHONIOENCODING="utf-8"
python tools/make_sample_docs.py --scenario clean --out test_docs/01_clean_approve
python tools/make_sample_docs.py --scenario mismatch --alt --out test_docs/02_mismatch_fraud_flag
python tools/make_case_docs.py --applicant "Priya Sharma" --business "Annapurna Foods" --declared 400000 --emi 20000 --scenario clean --out test_docs/03_custom_clean
python tools/make_case_docs.py --applicant "Priya Sharma" --business "Annapurna Foods" --declared 400000 --emi 20000 --scenario mismatch --out test_docs/04_custom_mismatch
```
Make a set for any name or amount you want: `python tools/make_case_docs.py --applicant "X" --business "Y" --declared 250000 --emi 10000 --out test_docs/05_mine`
