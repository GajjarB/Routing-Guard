# Routing Guard

Read-only full-stack application for validating SAP routing and BOM master data from Databricks Excel exports. Business users validate SAP data quality without writing Python, SQL, or touching SAP directly.

## Problem

SAP routing and BOM master data accumulates quality issues over time — missing work centers, zero employee counts on inspection operations, negative component quantities, inconsistent base quantities. Finding these requires SQL knowledge and SAP table expertise that most business users do not have.

Routing Guard loads exported CA03/CS03 Excel files, understands SAP-style column names, runs built-in and AI-generated validation rules against the data, and reports suspected problems with business explanations and recommended actions.

The system never writes to SAP. It only reads local Excel extracts and reports issues.

## What It Does

- **Validation Rules** — 25+ built-in rules covering routing operations and BOM components. Run all at once or individually.
- **Ask Anything** — type a plain-English question ("which operations have zero employees on final inspection?") and get a precise, data-grounded answer. Results are grouped by routing group with exact values — no rounding or approximation.
- **Create Rule** — describe a validation idea in plain English; the system converts it to a governed SQL rule via LLM → spec → deterministic compiler → safety gate.
- **Governance** — every rule has a lifecycle (draft → active → inactive), version history, duplicate detection, and quality warnings.
- **Export** — download the latest validation report as CSV.

## Stack

| Layer | Technology |
|-------|-----------|
| Backend | FastAPI + Uvicorn (Python 3.x) |
| Data layer | DuckDB (local mock) or Databricks SQL REST API (one env swap) |
| SQL safety | SQLGlot — blocks all mutation/DDL SQL |
| Frontend | React + Vite (TypeScript) |
| LLM | OpenRouter → `openai/gpt-oss-120b:free` (free model) |

## Run Locally

### Backend

```bash
cd backend
pip install -r requirements.txt
cd ..
uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload
```

### Frontend

```bash
cd frontend
npm install
npm run dev
```

- Backend: http://127.0.0.1:8000
- Frontend: http://127.0.0.1:5173

### Environment

Create a `.env` file at the repo root (already gitignored — never committed):

```text
OPENROUTER_API_KEY=sk-or-...       # get a free key at https://openrouter.ai/keys
OPENROUTER_MODEL=openai/gpt-oss-120b:free
OPENROUTER_TIMEOUT=60
OPENROUTER_DISABLED=               # set 1 to force keyword fallback (e.g. for tests)
DATA_SOURCE=mock                   # or: databricks
APP_API_KEY=                       # optional: set to require X-API-Key on all state-changing endpoints
RULE_AUTO_ACTIVATE=false           # set true to publish NL rules without manual approval
```

Only `OPENROUTER_API_KEY` is required to enable the LLM. Everything else has safe defaults.

### Tests

```bash
cd backend
pytest tests/
```

## Data Source (Swappable)

The app never talks to a database directly. All queries go through `backend/datasource.py`:

- **`DuckDBDataSource`** (`DATA_SOURCE=mock`, default) — local offline mode. Loads `data/routing.xlsx` and `data/bom.xlsx` into DuckDB on startup. No internet required beyond the LLM.
- **`DatabricksRestDataSource`** (`DATA_SOURCE=databricks`) — real Databricks SQL Warehouse REST API. Set `DATABRICKS_HOST`, `DATABRICKS_TOKEN`, `DATABRICKS_WAREHOUSE_ID` in `.env`.

Switching to live Databricks = one env variable change. No code above the data layer changes.

## Ask Anything

The **Ask Anything** tab accepts any plain-English question about routing or BOM data. The pipeline:

1. LLM generates a read-only `SELECT` query grounded on the real column catalog with DuckDB native types
2. SQLGlot safety gate validates it — SELECT only, known tables/columns, forced `LIMIT`
3. Query runs against DuckDB (or Databricks)
4. Results are pre-formatted in Python, grouped by routing group, with exact values
5. LLM presents the data faithfully — exact employee counts, exact activity numbers, no rounding

**Accuracy guarantee:** the answer is built from a deterministic Python formatter that groups rows by routing group before the LLM sees them. The LLM cannot cross-contaminate data between routing groups or round numeric values. The generated SQL is always shown for traceability.

Use `/ask` for a single JSON response or `/ask/stream` for a streaming response.

> **Cloud note:** the question and a schema summary (no raw SAP data rows) are sent to OpenRouter. Result rows (up to 30) are sent for answer generation. No data is stored by OpenRouter beyond the request lifetime.

## Agent Flow

### Schema parsing

Column names follow the SAP convention:

```
[Description]_[SAP_Table]_[SAP_Field]
```

Example: `Number_of_employees_PLPO_ANZMA`

The schema agent parses every column into description, SAP table, and SAP field, making it possible to explain results in business terms.

### Rule generation

Plain-English idea → **OpenRouter LLM** proposes a structured JSON spec (never raw SQL) → deterministic compiler validates every field against the live catalog → SQLGlot safety gate → saved as draft.

A hallucinated column is rejected before any SQL is generated. If no API key is configured, a keyword extractor produces the spec instead, so the app always works offline.

### Rule lifecycle

```
submit text → guard → LLM/keyword spec → compiler (catalog-validated SQL)
           → SELECT-only gate → quality gate → duplicate check → saved as DRAFT
           → approve → ACTIVE (runs in /run-all)
                     → deactivate → INACTIVE → delete → removed
```

Re-submitting the same idea updates the rule in place and increments its version.

## Validation Rules

### Built-in rules (always active)

Key rules include:

| Rule | What it checks |
|------|---------------|
| `ENDPRUEFUNG_ZERO_WORKLOAD` | Final inspection ops with zero employees and zero time |
| `EMPLOYEE_COUNT_INCONSISTENCY` | Same work center with different employee counts across routings |
| `BASE_QUANTITY_INCONSISTENCY` | Header and operation base quantities that do not match |
| `BOM_NEGATIVE_COMPONENT_QTY` | BOM components with negative or zero quantity |
| `BOM_MISSING_SCRAP` | Stock items with no scrap percentage defined |

And 20+ more covering work centers, activity types, costing fields, BOM status, circular references, and data completeness.

### Agent-generated rules (deterministic)

Generated automatically from known SAP field patterns:

- `AGENT_ROUTING_EMPLOYEE_COUNT_MISSING`
- `AGENT_ROUTING_WORK_CENTER_MISSING`
- `AGENT_ROUTING_BASE_QTY_NONPOSITIVE`
- `AGENT_BOM_COMPONENT_QTY_MISSING_OR_ZERO`
- `AGENT_BOM_COMPONENT_UOM_MISSING`
- `AGENT_BOM_COMPONENT_SCRAP_ZERO`

### Natural-language rules (business-authored)

Created from the Create Rule page or `POST /generate-rule-from-text`. Saved as **draft** until manually approved. Bounded by `MAX_NL_RULES` and a per-IP rate limit (`RULE_RATE_LIMIT_PER_MIN`). Duplicate detection runs at creation time — an equivalent rule cannot be submitted twice.

## SAP Table Reference

The app combines data from two sets of SAP tables:

**Routing tables:** MAPL (material-to-routing assignment), PLKO (routing header), PLAS (routing sequence), PLPO (routing operations — richest table), CRHD (work center master data)

**BOM tables:** MAST (material BOM assignment), STKO (BOM header), STAS (BOM item selection), STPO (BOM items — richest table)

## Governance

`GET /governance` returns rule history and quality analysis. Every rule stores:

- ID, name, status (`draft` / `active` / `inactive`), version
- Created by (`system_agent` for built-in/generated, `nl_rule_agent` for business rules)
- Author (human who submitted a business rule)
- SQL, explanation, source SAP fields
- Last run timestamp and last issue count
- Confidence (`high` / `medium` / `low`) and automation risk (`low` / `medium` / `high`)
- Duplicate, overlap, and contradiction warnings from the Rule Quality Checker

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/upload` | Load new Excel files |
| `GET` | `/schema` | Parsed column catalog |
| `GET` | `/catalog` | INFORMATION_SCHEMA-style from active data source |
| `GET` | `/llm-status` | OpenRouter configuration status |
| `POST` | `/llm/model` | Switch active OpenRouter model |
| `GET` | `/rules` | List all rules |
| `POST` | `/generate-rule-from-text` | NL → spec → SQL → saved as draft |
| `POST` | `/rules/{id}/activate` | Approve a draft or re-enable a rule |
| `POST` | `/rules/{id}/deactivate` | Pause a rule without deleting |
| `DELETE` | `/rules/{id}` | Remove a business-authored rule |
| `POST` | `/ask` | Ask Anything — NL question → SQL → exact answer |
| `POST` | `/ask/stream` | Ask Anything with streaming response |
| `POST` | `/run-rule/{id}` | Run a single rule |
| `POST` | `/run-all` | Run all active rules |
| `GET` | `/report` | Latest validation report |
| `GET` | `/report/export` | Download report as CSV |
| `GET` | `/governance` | Rule history and quality warnings |
| `POST` | `/simulate-scheduled-run` | Simulate a Monday 08:00 scheduled run |
| `POST` | `/demo-reset` | Reset to built-in rules and sample data |
| `GET` | `/health` | Health check |

State-changing endpoints require `X-API-Key` header when `APP_API_KEY` is set server-side.

## Security

- **No SAP write path** — the application has zero mutation endpoints to SAP
- **SQL safety gate** — SQLGlot parses and rejects any non-SELECT SQL before execution
- **Blocked SQL** — `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `CREATE`, `TRUNCATE`, `MERGE` all return HTTP 400
- **Column validation** — only columns that exist in the live catalog are allowed in generated SQL
- **Rate limiting** — per-IP rate limit on NL rule creation
- **API key** — optional `APP_API_KEY` guards all state-changing endpoints
- **No secrets in source** — `.env` and `validation.duckdb` are gitignored

## Data Files

Place SAP Excel exports in `data/`:

| File | DuckDB table |
|------|-------------|
| `routing.xlsx` (CA03 export) | `routing` |
| `bom.xlsx` (CS03 export) | `bom` |

Raw Excel files are gitignored (`data/*.xlsx`) to prevent accidental commit of company data. The `data/` folder contains only documentation files in source control.

## 3-Minute Demo

1. **Dashboard** — show rule counts, issue counts, last run timestamp, and latest rule created
2. **Schema Explorer** — show how SAP column names are parsed into table / field / business area
3. **Run All** — click Run All, then show Results with material, routing group, wrong value, expected logic, and recommended action
4. **Ask Anything** — type "which operations have zero employees on final inspection?" and verify the answer matches the Results table
5. **Governance** — show rule history, confidence, automation risk, duplicate warnings
6. **Create Rule** — type a validation idea, show generated SQL, preview rows, draft status, then Approve & Activate
7. **Export** — click Export CSV from the Results tab

Reset to a clean demo state:

```bash
curl -X POST http://127.0.0.1:8000/demo-reset
```
