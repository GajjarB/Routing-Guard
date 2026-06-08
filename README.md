# Wieland Data Validation Agent

Read-only full-stack MVP for validating SAP routing and BOM master data from Databricks Excel exports.

## Problem

Business users need SAP routing/BOM quality checks without writing Python, SQL, or changing SAP data directly. This app loads exported CA03/CS03 Excel files, understands SAP-style column names, generates deterministic validation rules, runs safe SQL against DuckDB, and reports traceable issues with business explanations.

The system never writes to SAP. It only reads local Excel extracts and reports suspected problems.

## Stack

- Backend: FastAPI
- Analytical DB: DuckDB
- SQL safety: SQLGlot
- Frontend: React + Vite
- Data: Excel files in `data/`
- Rule generation: deterministic local Python, no paid API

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

SQL Safety Agent enforces:

- only `SELECT`
- mutation/DDL blocked: `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `CREATE`, `TRUNCATE`, `MERGE`
- SQL parsed by SQLGlot
- unknown columns rejected
- preview `LIMIT 500` added

Execution Agent runs safe SQL in DuckDB.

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

## Governance

`GET /governance` returns rule history and quality warnings. Governance metadata is stored in DuckDB:

- rule id/name
- created by `system_agent`
- created timestamp
- version
- SQL
- explanation
- source fields
- status
- last run timestamp
- last issue count

The Governance page shows duplicate, overlap, and possible contradiction warnings from the Rule Quality Checker.

## API

- `POST /upload`
- `GET /schema`
- `GET /rules`
- `POST /run-rule/{rule_id}`
- `POST /run-all`
- `GET /report`
- `GET /governance`
- `POST /simulate-scheduled-run`

Scheduled simulation returns a Monday 08:00 run summary. No real cron is installed.

## Tests

```powershell
python -m pytest backend/tests
```

Tests cover SQL safety, schema parsing, built-in rules, generated rule SQL, governance, scheduled simulation, and `/run-all`.
