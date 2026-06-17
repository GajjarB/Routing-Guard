# Wieland Data Validation Agent

Read-only full-stack MVP for validating SAP routing and BOM master data from Databricks Excel exports.

## Problem

Business users need SAP routing/BOM quality checks without writing Python, SQL, or changing SAP data directly. This app loads exported CA03/CS03 Excel files, understands SAP-style column names, generates deterministic validation rules, turns plain-English validation ideas into safe SQL rules, runs safe SQL against DuckDB, and reports traceable issues with business explanations.

The system never writes to SAP. It only reads local Excel extracts and reports suspected problems.

## Challenge Alignment

This MVP is built around the challenge goal: help domain experts use centralized business data without becoming Python, SQL, or SAP table specialists.

- Empower business users: the Create Rule page accepts a plain-English validation idea and converts it into a governed SQL rule when the needed SAP fields are known.
- Reduce IT dependency: common routing/BOM checks can be created, run, explained, and exported by the business team without changing backend code.
- Improve data quality: recurring validation is simulated with `POST /simulate-scheduled-run`, and `/run-all` produces repeatable reports for planning, costing, and master-data cleanup.
- Demonstrate agentic AI: the system chains schema parsing, rule generation, SQL safety, execution, governance, and report agents instead of exposing raw technical steps.
- Stay implementation-ready: Excel files represent Databricks-exported CA03/CS03 data today. A production version can replace the Excel loader with Databricks SQL or REST API reads while keeping the same read-only validation, governance, and reporting layers.

The SAP source-of-record remains protected: the app has no SAP write path and no mutation SQL path.

## Stack

- Backend: FastAPI
- Data source: swappable `DataSource` layer — local **mock Databricks** (DuckDB, default) or real **Databricks SQL Warehouse REST API** (one env swap)
- SQL safety: SQLGlot
- Frontend: React + Vite
- Rule authoring: **OpenRouter LLM** (free model `nvidia/nemotron-3-ultra-550b-a55b:free`) → structured spec → deterministic compiler; deterministic keyword fallback when no key is set
- Cost: **free model** on OpenRouter (requires a free OpenRouter API key); the rest of the stack is free/open-source

## Architecture: swappable data source

The app never talks to a database directly. It talks to a `DataSource`
(`backend/datasource.py`) that speaks the **Databricks SQL Statement Execution
REST contract**:

- `DuckDBDataSource` (default, `DATA_SOURCE=mock`): local mock Databricks. Returns
  the exact `manifest.schema` + `result.data_array` envelope a real warehouse
  returns. Runs fully offline.
- `DatabricksRestDataSource` (`DATA_SOURCE=databricks`): real Databricks REST API
  over httpx. Same request/response shape.

Going live = set `DATA_SOURCE=databricks` + host/warehouse/token env vars. No
code above the data layer changes.

## AI rule authoring (OpenRouter, free model)

Plain-English idea → **OpenRouter** (`nvidia/nemotron-3-ultra-550b-a55b:free`) proposes a
*structured JSON spec* (never raw SQL) → deterministic compiler validates every
field against the **live catalog** and emits safe templated SQL → SQLGlot gate →
live preview.

A hallucinated column is rejected before any SQL exists. If no API key is set
(or `OPENROUTER_DISABLED=1`), a keyword extractor produces the spec instead, so
the app is always executable.

### Ask Anything (read-only Q&A)

The **Ask Anything** tab lets a user type any question about routing/BOM data
("how many BOM components have negative quantity?"). The OpenRouter model writes
a read-only `SELECT`, the strong query gate validates it (SELECT-only, known
tables/columns only, forced `LIMIT`), the DataSource runs it, and the model
phrases a one-line answer over the returned rows. The generated SQL is shown for
traceability. No mutation path exists.

> **Cloud note:** OpenRouter is a hosted service. The question and the data
> schema (and a small sample of result rows, for the summary) are sent to the
> OpenRouter cloud. This replaces the earlier fully-offline Ollama setup.

### Setup (one free key)

1. Create a free key at https://openrouter.ai/keys
2. Put it in `.env` at the repo root (gitignored — never committed):

```text
OPENROUTER_API_KEY=sk-or-...
```

That's it. The **Ask Anything** tab shows a badge (`LLM ready: <model>` or
`OpenRouter not configured`). Switch models at runtime via `POST /llm/model`.

Endpoints: `GET /llm-status`, `POST /llm/model`.

Env (defaults are sane; only the key is required to enable the LLM):

```text
OPENROUTER_API_KEY=          # required to enable the LLM
OPENROUTER_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free
OPENROUTER_TIMEOUT=60
OPENROUTER_DISABLED=         # set 1 to force keyword fallback (e.g. for tests)
DATA_SOURCE=mock             # or: databricks
```

## Run Locally

```powershell
npm install
npm run install:all
npm run dev
```

Backend: http://127.0.0.1:8000  
Frontend: http://127.0.0.1:5173

## Loaded Files

Sample files are copied into `data/`:

- `Michael_Ruhland_CA03.xlsx` -> DuckDB table `routing`
- `Michael_Ruhland_CS03.xlsx` -> DuckDB table `bom`
- `Michael_Ruhland_DataDoctor_number_employees.py` -> source inspiration for employee count checks

Use the upload button or:

```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8000/upload
```

If no files are posted, backend loads default files from `data/`.

## Agent Flow

Schema Agent parses column names shaped like:

```text
[Description]_[SAP Table]_[SAP Field]
```

Example: `Number_of_employees_PLPO_ANZMA`

Rule Agent combines built-in rules with deterministic generated rules from known SAP field patterns:

- employee count fields
- work center fields
- operation text fields
- base quantity fields
- BOM component quantity fields
- unit of measure fields
- scrap fields

Natural Language Rule Agent lets a user type a validation idea such as:

```text
Find routing operations where final inspection has zero employees or zero time
```

It maps known business terms to SAP fields without paid APIs:

- final inspection / ENDPRUEFUNG -> `Operation_short_text_PLPO_LTXA1`
- employee / worker count -> `Number_of_employees_PLPO_ANZMA`
- time / machine time / setup time -> `Standard_Value_PLPO_VGW01-03`
- work center -> `Object_ID_PLPO_ARBID`
- base quantity -> `Base_Quantity_PLPO_BMSCH`
- BOM component quantity -> `Component_Quantity_STPO_MENGE`
- scrap -> `Component_Scrap__STPO_AUSCH` / `Operation_Scrap_in__STPO_AVOAU`
- unit -> `Component_UoM_STPO_MEINS`

SQL Safety Agent enforces:

- only `SELECT`
- mutation/DDL blocked: `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `CREATE`, `TRUNCATE`, `MERGE`
- SQL parsed by SQLGlot
- unknown columns rejected
- preview `LIMIT 500` added

Execution Agent runs safe SQL in DuckDB.

Governance Agent stores safe generated rules as versioned history records. Natural-language rules are stored with `created_by = nl_rule_agent` and an `author` (who submitted it). Business rules are saved as **drafts** and only run after explicit approval (see Governance below).

Report Agent writes `example_report.json` and returns issues with:

- rule name
- severity
- material number
- routing group
- operation number
- BOM/component
- wrong value
- expected logic
- source SAP table + field
- business explanation
- recommended action

Production integration path:

- Databricks SQL can provide the governed warehouse/query layer for centralized SAP extracts.
- Databricks REST APIs can automate job/query access around the same validation workflow.
- SAP table/field traceability remains visible in every schema, rule, governance, and report view.

## Validation Rules

Built-in:

- `ENDPRUEFUNG_ZERO_WORKLOAD`
- `EMPLOYEE_COUNT_INCONSISTENCY`
- `BASE_QUANTITY_INCONSISTENCY`
- `BOM_NEGATIVE_COMPONENT_QTY`
- `BOM_MISSING_SCRAP`

Generated:

- `AGENT_ROUTING_EMPLOYEE_COUNT_MISSING`
- `AGENT_ROUTING_WORK_CENTER_MISSING`
- `AGENT_ROUTING_BASE_QTY_NONPOSITIVE`
- `AGENT_BOM_COMPONENT_QTY_MISSING_OR_ZERO`
- `AGENT_BOM_COMPONENT_UOM_MISSING`
- `AGENT_BOM_COMPONENT_SCRAP_ZERO`

Natural-language generated rules:

- created from the Create Rule page or `POST /generate-rule-from-text` (with an `author`)
- saved as **draft** if safety and quality checks pass (set `RULE_AUTO_ACTIVATE=true` to publish immediately)
- rejected if their SQL duplicates an existing rule (HTTP 409)
- bounded by `MAX_NL_RULES` and a per-IP creation rate limit (`RULE_RATE_LIMIT_PER_MIN`)
- included in `/run-all` only after approval (`POST /rules/{id}/activate`)

### Rule lifecycle

```
submit text ─▶ guard ─▶ LLM/keyword spec ─▶ compiler (catalog-validated, templated SQL)
            ─▶ SELECT-only gate ─▶ quality gate ─▶ duplicate check ─▶ saved as DRAFT
            ─▶ approve ─▶ ACTIVE (runs in /run-all + schedule)
                       ─▶ deactivate ─▶ INACTIVE   ─▶ delete ─▶ removed
```

Re-submitting the same idea updates the rule in place and increments its version.

### Access control

State-changing endpoints (create / activate / deactivate / delete / run / upload /
demo-reset / model switch) honor an optional `APP_API_KEY`. When set, requests must
send a matching `X-API-Key` header (configurable in the UI). Unset = open demo mode.

## Governance

`GET /governance` returns rule history and quality warnings. Governance metadata is stored in DuckDB:

- rule id/name
- created by (`system_agent` for built-in/generated, `nl_rule_agent` for business rules)
- `author` (human who submitted a business rule)
- created timestamp
- version (increments on each edit)
- SQL
- explanation
- source fields
- status (`draft` / `active` / `inactive`)
- last run timestamp
- last issue count

The Governance page shows duplicate, overlap, and possible contradiction warnings from
the Rule Quality Checker, and lets you **Activate / Deactivate / Delete** business rules.

Duplicate detection runs at creation time against **all** existing rules, so an
equivalent rule cannot be created twice.

Rules also expose:

- confidence: `high`, `medium`, or `low`
- automation risk: `low`, `medium`, or `high`
- example issue
- recommended business action

## API

- `POST /upload`
- `GET /schema`
- `GET /catalog` (INFORMATION_SCHEMA-style, from active data source)
- `GET /llm-status` (is OpenRouter configured)
- `POST /llm/model` (switch the active OpenRouter model)
- `GET /rules`
- `POST /demo-reset`
- `POST /generate-rule-from-text` (OpenRouter → spec → compiler; saved as draft; response includes `status`, `version`, `author`, and `source`: `openrouter` or `keyword`)
- `POST /rules/{rule_id}/activate` (approve a draft / re-enable a rule)
- `POST /rules/{rule_id}/deactivate` (stop a rule running without deleting)
- `DELETE /rules/{rule_id}` (delete a business-authored rule)
- `POST /ask` (Ask Anything: read-only NL Q&A — OpenRouter writes a SELECT, gated + run, answered with rows)
- `POST /run-rule/{rule_id}`
- `POST /run-all`
- `GET /report`
- `GET /report/export`
- `GET /governance`
- `POST /simulate-scheduled-run`

State-changing endpoints accept an optional `X-API-Key` header (required only when
`APP_API_KEY` is set server-side).

Scheduled simulation returns a Monday 08:00 run summary. No real cron is installed.

Example natural-language rule request:

```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8000/generate-rule-from-text `
  -ContentType "application/json" `
  -Body '{"rule_text":"Find routing operations where final inspection has zero employees or zero time"}'
```

Response includes generated SQL, source fields, quality warnings, preview rows, and the draft `status`/`version`. Safe rules are saved as drafts; click **Approve & activate** (or `POST /rules/{id}/activate`) to make them run.

`POST /demo-reset` makes demos repeatable. It removes natural-language rules, clears the latest report, reloads sample Excel files, and restores only built-in plus deterministic generated rules.

`GET /report/export` downloads latest issues as CSV with rule, severity, material, routing group, operation, component, wrong value, expected logic, source fields, and recommended action.

## 3-Minute Demo Script

1. Dashboard: show rule counts, issue counts, last run, and latest rule created.
2. Schema Explorer: show SAP-style parsing from Excel columns into SAP table/field/business area.
3. Run all rules: click `Run all`, then show Results with material, routing/BOM, wrong value, expected logic, and recommended action.
4. Governance: show rule history, confidence, automation risk, source fields, last issue count, and duplicate/overlap warnings.
5. Create Rule: type `Find routing operations where final inspection has zero employees or zero time`; show generated SQL, source fields, preview rows, the draft status, then click **Approve & activate**.
6. Report/export: return to Results and click `Export CSV`.

Optional before presenting:

```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8000/demo-reset
```

## Tests

```powershell
python -m pytest backend/tests
```

Tests cover SQL safety, schema parsing, built-in rules, deterministic generated SQL, natural-language rule creation, unsafe text blocking, governance storage, scheduled simulation, and `/run-all`.
