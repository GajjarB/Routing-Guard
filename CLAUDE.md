# CLAUDE.md — BVC / Wieland Data Validation Agent

## Project Overview

Read-only full-stack MVP for validating SAP routing and BOM master data from Databricks Excel exports.
Business users validate SAP data without writing Python, SQL, or modifying SAP directly.

## Stack

- **Backend:** FastAPI + Uvicorn (Python 3.x)
- **Frontend:** React + Vite (TypeScript)
- **Data layer:** DuckDB (local mock Databricks) or real Databricks SQL REST API (env swap)
- **SQL safety:** SQLGlot (no mutation SQL allowed)
- **Rule generation:** OpenRouter LLM → structured spec → deterministic compiler
- **Testing:** pytest (backend)

## Key Entry Points

- `backend/main.py` — FastAPI app entry point
- `backend/datasource.py` — swappable DataSource layer (DuckDB/Databricks)
- `backend/agents/` — validation, rule generation, governance, report agents
- `frontend/` — React + Vite app

## Running the App

```bash
# Backend
cd backend
pip install -r requirements.txt
uvicorn main:app --reload

# Frontend
cd frontend
npm install
npm run dev
```

## Running Tests

```bash
cd backend
pytest tests/
```

## Development Notes

- **Never add SAP write paths** — app is strictly read-only
- `DATA_SOURCE=mock` uses DuckDB (default, fully offline)
- `DATA_SOURCE=databricks` requires `DATABRICKS_HOST`, `DATABRICKS_TOKEN`, `DATABRICKS_WAREHOUSE_ID`
- `OPENROUTER_API_KEY` optional — falls back to deterministic keyword compiler
- `validation.duckdb` is the local database file
- All SQL goes through SQLGlot safety check before execution

## ECC Integration

ECC rules active: `common`, `python`, `typescript`, `react`
Relevant ECC skills: `/python-review`, `/react-review`, `/fastapi-review`, `/tdd-workflow`, `/security-scan`
