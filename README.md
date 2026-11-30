# NEXORA — Next-Generation Intelligence for Organizations

**NEXORA** is a multi-tenant, AI-powered enterprise analytics and decision-support platform that converts uploaded business spreadsheets (CSV and Excel) into governed, verifiable, evidence-backed business intelligence.

- **Live Production Deployment:** https://nexora-iota-seven-96.vercel.app/
- **Demonstration Video:** https://drive.google.com/file/d/1YJ1wxIpIkUCxyydtHMeTExhLYi_XtjfQ/view?usp=drive_link

---

## Problem Statement

Small and medium-sized enterprises frequently store operational records across disconnected CSV and Excel spreadsheets. Extracting reliable business insights requires manual formulas, pivot tables, or specialized SQL knowledge. Furthermore, when metric definitions (such as gross vs. net revenue) are inconsistent across reports—or when unverified language models compute arithmetic directly—decision-makers face inaccurate numbers and weak traceability.

## Proposed Solution

NEXORA separates **natural-language understanding** from **deterministic numerical computation**:
1. Users upload CSV/XLSX files, review inferred schemas, and explicitly approve metric definitions in a workspace semantic catalogue.
2. Natural-language questions are routed by a bounded LangGraph workflow to specialist tools.
3. Internal analytics build parameterized, read-only SQL queries validated by **SQLGlot** and executed against isolated per-tenant **SQLite** databases.
4. Numerical verification checks bind every reported figure to SQL execution proofs, while external market research uses **Tavily Search** and **Google Gemini** with source-number grounding.
5. Strategic recommendations, schema mappings, and governance actions remain under explicit human-in-the-loop control.

---

## Key Features

- **Dashboard:** Executive KPI cards, period trends, ranked insights, and active alert summaries.
- **AI Analyst:** Natural-language analytics with disambiguation, numerical verification checks, confidence scoring, and inspectable SQL execution proofs.
- **Investigations:** Bounded LangGraph root-cause decomposition across business dimensions.
- **Market Intelligence:** External web research (Tavily + Gemini) with source grounding, company comparison, and manual competitor price monitoring.
- **Monitoring:** Configurable threshold and statistical rules, alert deduplication, and acknowledge/snooze/resolve workflows (plus Vercel Cron support).
- **Decision Center:** Evidence-backed recommendations with explicit human approval tracking.
- **Data Uploads:** Fast CSV and multi-sheet Excel ingestion, profiling, column mapping, relationship detection, and versioned activation.
- **Governance:** RBAC (`owner`, `admin`, `analyst`, `viewer`), row-level scoping, SHA-256 hash-chained audit logs, and persistent **HTML (print-to-PDF)**, **CSV**, and **XLSX** business performance reports.

---

## Technology Stack

| Layer | Technology |
|---|---|
| **Backend & API** | Python 3.12, FastAPI, Uvicorn, Pydantic |
| **Frontend** | HTML5, CSS3, Vanilla JavaScript |
| **Orchestration** | LangGraph (bounded routing & investigation) |
| **SQL Safety & Analytics** | SQLGlot (read-only AST guard), Pandas, NumPy, OpenPyXL |
| **External Intelligence** | Google Gemini API, Tavily Search API |
| **Persistence** | Neon PostgreSQL (`ap-southeast-1`, SQLAlchemy + `pg8000`) + Per-Tenant SQLite + `TenantArtifact` |
| **Security & Auth** | PBKDF2-HMAC-SHA256 (200,000 iterations), HS256 JWT, RBAC, SHA-256 Audit Chain |
| **Deployment & Testing** | Vercel Serverless (`sin1` Singapore), `pytest`, `httpx` |

---

## System Architecture Overview

NEXORA uses a hybrid cloud-and-tenant storage architecture co-located in Singapore (**Vercel `sin1`** + **Neon PostgreSQL `ap-southeast-1`**):
- **Neon PostgreSQL** stores platform metadata, users, workspaces, memberships, datasets, metric definitions, monitoring rules, alerts, investigations, recommendations, proofs, reports, SHA-256 audit events, and durable binary `TenantArtifact` records (raw uploads, tenant SQLite snapshots, and generated reports).
- **Per-Tenant SQLite** executes analytical queries in isolation (~28 ms query runtime) with stale-writer version guards.

![NEXORA System Architecture](docs/evidence/fig_system_architecture.png)
![NEXORA Agent Decision Loop](docs/evidence/fig_hybrid_data_workflow.png)

---

## Project Directory Structure

```text
NEXORA-Public/
├── api/                     # Vercel ASGI entrypoint
├── backend/
│   ├── app/
│   │   ├── engine/          # Semantic catalog, SQL builder, SQLGlot guardian, sandbox, verifier, narrator
│   │   ├── ingest/          # CSV/XLSX inspection, normalization, profiling, activation pipeline
│   │   ├── main.py          # FastAPI routes and application lifecycle
│   │   ├── db.py            # SQLAlchemy models (Neon PostgreSQL / local SQLite)
│   │   ├── storage.py       # Per-tenant SQLite & TenantArtifact persistence
│   │   ├── security.py      # PBKDF2 hashing, HS256 JWT, RBAC, upload screening
│   │   ├── reports.py       # HTML, CSV, XLSX governance report generation
│   │   └── ...              # dashboard, monitoring, investigate, research, decisions, competitors
│   └── seed_demo.py         # Synthetic demo workspace seeder
├── frontend/                # Single-page dark-and-gold web interface
├── samples/                 # Synthetic sample CSV/XLSX datasets for testing
├── scripts/                 # Utility and verification scripts
├── tests/                   # Automated pytest regression & integration test suite
├── docs/
│   ├── evidence/            # Architecture diagrams and sanitized application screenshots
│   ├── NEXORA_FINAL_PERFORMANCE_AND_ACCEPTANCE_REPORT.md
│   └── PROJECT_ARCHITECTURE.md
├── .env.example             # Sanitized environment variable template
├── .gitignore
├── requirements.txt
├── run.py
└── vercel.json
```

---

## Installation & Environment Configuration

1. **Create and activate a virtual environment:**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```
2. **Install dependencies:**
   ```powershell
   python -m pip install -r requirements.txt
   ```
3. **Configure environment variables:**
   ```powershell
   Copy-Item .env.example .env
   ```
   Edit `.env` locally (never commit `.env`):
   - `APP_ENV=development`
   - `AUTH_SECRET=<long-random-secret>`
   - `DATABASE_URL=` *(leave blank for local SQLite in `./data`, or set a PostgreSQL connection string)*
   - `LLM_PROVIDER=none` *(set `gemini` and `GEMINI_API_KEY` for LLM features)*
   - `TAVILY_API_KEY=` *(optional, for external market research)*

---

## Local Execution & Automated Testing

- **Start the local server:**
  ```powershell
  python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8080
  ```
  Open `http://127.0.0.1:8080/` in your browser.

- **Run automated tests (isolated SQLite test environment):**
  ```powershell
  python -m pytest tests -v
  ```

---

## Evaluation Results

> **Verified Results** *(measured on local/pre-deploy suite and `sin1` Vercel + `ap-southeast-1` Neon production)*:

| Metric | Result | Notes |
|---|---|---|
| **Automated pytest suite** | **77 / 77 (100%)** | Unit & integration tests |
| **Deployed AI Analyst benchmark** | **52 / 52 (100%)** | `92.7 ms` server median, `354.2 ms` p95 (`sin1`) |
| **Dataset ingestion & activation** | **6 / 6 (100%)** | `342.5 ms` (2k CSV); scaled 100–50,000 CSV & 1,000 XLSX rows |
| **Governance report persistence** | **3 / 3 (100%)** | HTML, CSV, XLSX stored durably in `TenantArtifact` |
| **Security & tenant boundary tests** | **5 / 5 (100%)** | PBKDF2, RBAC, SQLGlot read-only guard, Preview isolation |

See [NEXORA_FINAL_PERFORMANCE_AND_ACCEPTANCE_REPORT.md](docs/NEXORA_FINAL_PERFORMANCE_AND_ACCEPTANCE_REPORT.md) for the full `iad1` vs. `sin1` latency comparison.

---

## Current Limitations & Future Work

- **Operational Validation Pending:** Extended multi-hour load testing, sustained production cron alert delivery over time, and formal backup/restore drills require further operational validation.
- **External Service Dependencies:** Market Intelligence depends on Google Gemini and Tavily API availability and quotas.
- **Competitor Pricing:** Competitor price observations are manually/structurally recorded rather than scraped automatically.
- **Forecasting Scope:** Short-history projections rely on linear regression and do not guarantee future outcomes.
- **Future Work:** Authorized automated competitor feeds, multi-year seasonal forecasting validation, ERP/database connectors, and extended load testing.
