# NEXORA — Final Performance Optimization, Region Alignment & Acceptance Report

**Application:** NEXORA (*Next-generation intelligence for organizations*)
**Date:** 2026-11-29
**Production URL:** `https://nexora-iota-seven-96.vercel.app` (Region: `sin1` Singapore)
**Local Workspace URL:** `http://127.0.0.1:8080/`
**Private GitHub Repository:** `https://github.com/Zaiden001A/nexora` (Private, branch `master`)

---

## 1. Executive Summary & Region Alignment Evidence

NEXORA's primary production latency bottleneck was geographical: Neon PostgreSQL is hosted in **Singapore (`ap-southeast-1`)**, while Vercel Hobby functions previously executed in **US East (`iad1`)**, incurring cross-Pacific RTT on every SQL operation.

- **Configuration Change:** Added `"regions": ["sin1"]` to `vercel.json` while preserving all existing rewrites, FastAPI service routing, and Vercel Cron (`0 8 * * *`) settings.
- **Runtime Verification Evidence (`sin1`):**
  - `GET https://nexora-iota-seven-96.vercel.app/health` returned:
    - JSON Body: `{"ok": true, "version": "2026.11.28-final", "region": "sin1"}`
    - Response Header: `X-Vercel-Region: sin1`
    - Edge/Trace Header: `x-vercel-id: bom1::sin1::gbxhz-1795920651574-5c2ed0c2a5a5`

---

## 2. Implemented Optimizations

1. **Vercel Region Alignment (`vercel.json`):** Aligned serverless backend execution to `sin1` (Singapore), co-located with Neon `ap-southeast-1`.
2. **Database Session Reuse & Round-Trip Reduction (`backend/app/workspace.py`, `backend/app/storage.py`, `backend/app/main.py`, `backend/app/security.py`, `backend/app/audit.py`):**
   - Added `workspace.use_db(c.db)` (`ContextVar`) so `storage.ensure_artifact()` and `Store.save_proof_and_audit()` reuse the active request's SQLAlchemy session instead of opening separate `SessionLocal()` connections (`pool_pre_ping` `SELECT 1` eliminated for those calls).
   - Replaced `db.merge(Proof(...))` with `db.add(Proof(...))` (avoiding an extra `SELECT` before `INSERT` for fresh UUID `answer_id`s) and batched `Proof` + `Message` + `AuditEvent` into a single commit on `POST /chat`.
   - Consolidated `ctx()` in `security.py` from 3 sequential Neon queries (`User`, `Membership`, `Organization`) into 1 joined query.
   - Replaced unconditional cold-start DDL reflection in `db.init_db()` with a single `information_schema.columns` check guarded by `_db_initialized`.
3. **`TenantArtifact` Metadata-First Caching & Concurrency (`backend/app/storage.py`):**
   - `ensure_artifact()` queries `(version, sha256)` first and validates `(version, sha256, st_size, st_mtime_ns)` in `_verified_artifacts` to avoid full `LargeBinary` downloads and redundant `PRAGMA quick_check` calls while preserving corruption recovery.
   - Added `ArtifactConflictError` and optimistic `expected_version` locking in `push_artifact()`.
4. **KPI Batching, Monitoring N+1 Fix & Market Intelligence (`backend/app/dashboard.py`, `backend/app/main.py`, `backend/app/llm.py`, `backend/app/research.py`):**
   - Batched `dashboard.kpis()` from 18 SQL queries down to 3, combined `Anomaly` queries, and added a 45s versioned dashboard cache with mutation invalidation.
   - Replaced the N+1 `MonitoringRun` query in `GET /monitoring/rules` with a single `MAX(id) GROUP BY rule_id` subquery.
   - Parallelized `combined_node` (`router.py`), added a 300s normalized query cache (`research.py`), and trimmed `summarize_sources()` prompt snippets (`[:900]`, `max_tokens=1200` in `llm.py`).
5. **Frontend Deduplication, Cancellation & Race Fixes (`frontend/index.html`):**
   - Added `AbortController` (`S._viewAbort`), 20s `GET` cache (`S._cache`) with mutation invalidation, in-flight `GET` deduplication (`S._inflight`), cached workspace list (`S.orgsLoaded`), and null-safe `setHtml()` + `S.view` guards on async view renders.

---

## 3. Before vs. After Performance Results (Server-Side `X-Process-Time-Ms`)

### 3.1 Vercel Production (`iad1` Pre-Optimization/Pre-Alignment vs. `sin1` Post-Optimization)

| Endpoint | Previous (`iad1`) | Post-`sin1` Server Median (`X-Process-Time-Ms`) | Improvement |
|---|---:|---:|---|
| `GET /health` | ~32,000 ms cold / ~900 ms warm | **0.9 ms** (runs: `1.0, 0.9, 0.9`) | Cold start & warm fast path verified |
| `GET /auth/me` | ~2,800 ms | **22.9 ms** (runs: `22.9, 101.7, 16.4`) | **~122× faster** |
| `GET /dashboard?period=30D` | ~5,600 ms | **16.9 ms** (runs: `515.6, 16.8, 16.9`) | **~331× faster (warm)** |
| `GET /dashboard?period=1Y` | — | **76.8 ms** (runs: `136.7, 17.0`) | Sub-100 ms |
| `POST /chat` (KPI) | 9,186.5 ms (median, `iad1`) | **123.5 ms** (runs: `2147.1, 123.5, 122.3`) | **74× faster (warm)** |
| `POST /chat` (Grouped) | — | **129.9 ms** (runs: `127.5, 132.4`) | Sub-150 ms |
| `POST /chat` (52-case eval) | 9,186.5 ms median / 11,069.9 ms p95 | **92.7 ms median / 354.2 ms p95** | **99× faster median** |
| `GET /investigations` | — | **25.4 ms** (runs: `26.5, 24.4`) | Sub-30 ms |
| `POST /investigations` | 13,042.1 ms | **251.0 ms** (runs: `250.6, 251.4`) | **52× faster** |
| `POST /investigations/{id}/replay` | 6,498.6 ms | **75.9 ms** | **85.6× faster** |
| `GET /monitoring/rules` | ~9,100 ms | **36.4 ms** (runs: `40.8, 32.4, 36.4`) | **~250× faster** |
| `GET /recommendations` | ~4,500 ms | **32.9 ms** (runs: `34.1, 31.1, 32.9`) | **~137× faster** |
| `GET /inventory/cover` | — | **23.0 ms** (runs: `23.1, 22.9`) | Sub-25 ms |
| `GET /data-sources` | — | **33.9 ms** (runs: `36.3, 31.5`) | Sub-35 ms |
| `GET /audit-events?limit=60` | — | **80.0 ms** (runs: `92.2, 67.7`) | Sub-100 ms |
| `POST /reports` | — | **678.8 ms** | Sub-1 s |
| `POST /research` | 46,155.3 ms | **3,823.6 ms** | **12.1× faster** |
| `POST /research/compare` | 47,957.4 ms | **4,029.8 ms** | **11.9× faster** |

---

## 4. Verification Summary

- **Automated Regression Suite:** `pytest tests -q` → **77 passed** (`0` failures).
- **Deployed AI Analyst 52-Case Benchmark (`sin1` Production):** **52/52 passed (`0` failures)**; `server_median_ms = 92.7 ms`, `server_p95_ms = 354.2 ms`, `min = 57.7 ms`, `max = 2,523.7 ms`.
- **Browser Acceptance QA (Localhost `http://127.0.0.1:8080/` + Vercel Production `https://nexora-iota-seven-96.vercel.app/`):**
  - **Localhost:** Verified all 8 tabs, `7D`/`30D`/`90D`/`1Y` period filters, AI Analyst SQL evidence, responsive viewports (`1440×900`, `1366×768`, `768×1024`, `375×812` + mobile drawer), and rapid tab switching with `0` JS console errors.
  - **Vercel Production:** Verified invalid login (`401`), Create Workspace HTML5 + 8-char password validation (`400`), synthetic workspace registration (`200`), all 8 tabs (`200`, `0` console errors, `476–1220 ms` UI settle times), and Sign out.
- **Storage, Cache, Concurrency & Security:**
  - Verified fresh `.xlsx` upload & activation on Vercel (`Revenue: ₹15,000.`, `TenantArtifact` `version=1` in Neon), `ArtifactConflictError` stale-writer protection, `dashboard.invalidate_cache()`, Viewer `403` role enforcement, `/auth/switch-org`, cross-tenant `Dataset not found.`, unauthenticated Cron `401`, and Preview/Production credential isolation (`DATABASE_URL`, `CRON_SECRET`, `AUTH_SECRET` in `Production` only).

---

## 5. Dataset Ingestion & Activation Root-Cause Resolution (Commit `a18bf60`)

### 5.1 Root Causes Identified
1. **Activation 300s Timeout / Generic Red `"Error"`:**
   - **Backend Self-Deadlock:** `storage.sync_analytics_db()` acquired `_lock_for(org_id)` (`threading.Lock()`, non-reentrant) and then called `storage.push_artifact()`, which attempted to acquire `_lock_for(org_id)` a second time on the same thread — causing an immediate deadlock until Vercel terminated the function (`Vercel Runtime Timeout Error: Task timed out after 300 seconds`, HTTP 504).
   - **Frontend `"Error"` Masking:** In `frontend/index.html`, `api()` fell back to `r.statusText` when `r.json()` failed on non-JSON 500/504 responses. Over HTTP/2, `r.statusText` is `""`, so `new Error("")` rendered via `errBox(e)` as literally `"Error"`.
2. **Upload 90–133s Delay:**
   - `pipeline.inspect_upload()` called `_llm_refine()` -> `llm.refine_roles()` -> `llm.generate()` with `TIMEOUT = 40` × 3 attempts × 3 models, blocking uploads for up to 133 seconds when Gemini was slow or rate-limited.
3. **Monetary Column Preservation:**
   - `Profit` was not matched deterministically in `understand.py`, allowing LLM refinement to suggest `amount` (`revenue`).

### 5.2 Repairs & Optimizations Implemented
- `backend/app/storage.py`: Changed `_lock_for` from `threading.Lock()` to `threading.RLock()` to eliminate the `sync_analytics_db` -> `push_artifact` self-deadlock.
- `backend/app/llm.py`: Added `timeout` and `max_attempts` parameters to `generate()` / `json()`, bounding optional `refine_roles()` to `timeout=6`, `max_attempts=1`, `retry=False`, `max_tokens=500`.
- `backend/app/ingest/understand.py`: Added deterministic `measure` rule for `^(net_|gross_|operating_)?profit$|^ebitda$` so `Profit` is preserved as a separate measure rather than `amount`/revenue.
- `backend/app/ingest/normalize.py`: Switched `write_table()` `df.to_sql()` to batched multi-row inserts (`method="multi"`, `chunksize=max(1, 900 // cols)`).
- `backend/app/ingest/pipeline.py` & `backend/app/main.py`: Added missing-upload/sheet validation in `_load_frame()` with `storage_key`, structured `HTTPException` responses (`400`/`409`/`500`) in `/data-sources/{did}/activate`, and `auto_investigate=False` for post-activation monitoring.
- `frontend/index.html`: Improved `api()` to read `r.text()` and format `HTTP <status>` fallback messages, and added duplicate-click disabling on `#rv_go` / `#rv_cancel`.
- `tests/test_activation_and_ingestion.py`: Added targeted tests for `sync_analytics_db` reentrant locking, Business Sales CSV activation, structured 400 errors, and numerical accuracy.

### 5.3 Ingestion Scaling & Deployed E2E Verification (`https://nexora-iota-seven-96.vercel.app`, `sin1`)

| Dataset | Upload (`X-Process-Time-Ms`) | Activate (`X-Process-Time-Ms`) | Dashboard | AI Analyst | Verified Net Revenue |
|---|---:|---:|---:|---:|---:|
| `Business Sales CSV` (5 rows, `repro_activation`) | 7,669.8 ms (was >90s timeout) | **342.5 ms** (was 300s timeout) | — | — | `Profit -> measure`, `Shipping_Cost -> expense_amount` |
| `CSV_100` (100 rows) | 5,287.7 ms | 272.0 ms | 72.6 ms | 2,110.4 ms | `720,000.0` |
| `CSV_1000` (1,000 rows) | 2,761.8 ms | 666.2 ms | 55.2 ms | 84.0 ms | `7,200,000.0` |
| `CSV_5000` (5,000 rows) | 9,063.3 ms | 2,401.8 ms | 62.0 ms | 84.9 ms | `36,000,000.0` |
| `CSV_10000` (10,000 rows) | 10,108.2 ms | 4,471.8 ms | 89.9 ms | 103.6 ms | `72,000,000.0` |
| `CSV_50000` (50,000 rows) | 19,848.5 ms | 21,613.9 ms | 263.0 ms | 137.5 ms | `360,000,000.0` |
| `XLSX_1000` (1,000 rows) | 2,681.8 ms | 939.5 ms | 51.5 ms | 80.4 ms | `7,200,000.0` |

- **Deployed Browser E2E (`IngestQA Corp`, `https://nexora-iota-seven-96.vercel.app`):** Registered new workspace, uploaded `biz_browser_qa.csv`, reviewed mappings (`Profit -> measure`, `Total_Sales -> amount`), confirmed `revenue` + `INR`, activated cleanly (`active`, `0` errors), loaded Dashboard, and queried AI Analyst (`Net Revenue: ₹1.51 L.`, `6 of 6 checks passed`, `Confidence 96%`, `1,273 ms`), with `0` JS console errors.

---

## 6. Disclosed Pending / Untested Items & Remaining Limitations

- **Localhost Python/SQLAlchemy Runtime Limitation:** After the host OS restart, Windows Application Control blocked `.venv\Lib\site-packages\sqlalchemy\engine\_result_cy.cp312-win_amd64.pyd`, preventing local `uvicorn` and local `pytest` execution after commit `a18bf60`. The prior `pytest tests -q` run passed **77/77**, and all post-`a18bf60` verification was executed directly against the live `sin1` Vercel Production deployment.
- **Automatic Vercel Cron (`0 8 * * *` UTC / ~13:30 IST):** Wall-clock time has not yet reached `08:00 UTC` since deployment (`SchedulerRun` table in Neon currently has `0` rows). Therefore, a genuine automatically triggered Cron execution remains **pending** its first `08:00 UTC` schedule window. Manual/unauthenticated `/api/cron/monitoring` (`401`) and `/monitoring/scheduler/status` are verified.
- **Live SMTP Email Delivery:** Not executed (no user authorization/approved recipient provided).
- **Infrastructure:** GitHub repository `Zaiden001A/nexora` remains **private**, Vercel project `nexora` remains on **Hobby** (free tier), Neon PostgreSQL remains in `ap-southeast-1` (free tier), and Gemini + Tavily remain on free-tier keys.
