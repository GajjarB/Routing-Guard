# Third-Party Notices

All third-party components used by this project are free and open source under
permissive licenses (MIT / BSD / Apache-2.0 / ISC). No paid or proprietary
dependency is required to run the app.

## Backend (Python — `backend/requirements.txt`)

| Package | License |
|---------|---------|
| fastapi | MIT |
| uvicorn[standard] | BSD-3-Clause |
| duckdb | MIT |
| pandas | BSD-3-Clause |
| openpyxl | MIT |
| python-multipart | Apache-2.0 |
| sqlglot | MIT |
| httpx | BSD-3-Clause |
| python-dotenv | BSD-3-Clause |
| pytest | MIT |

## Frontend (JavaScript — `frontend/package.json`)

| Package | License |
|---------|---------|
| react / react-dom | MIT |
| vite | MIT |
| @vitejs/plugin-react | MIT |
| typescript | Apache-2.0 |
| lucide-react | ISC |

## External services

- **OpenRouter** (`https://openrouter.ai`) — used only as an optional LLM
  provider for *Ask Anything* and the *Create Rule* LLM path. The project
  defaults to a **free** model (`nvidia/nemotron-3-ultra-550b-a55b:free`) and a free API key
  (https://openrouter.ai/keys). The app runs fully without it: *Create Rule*
  falls back to a deterministic keyword extractor, and *Ask Anything* returns a
  clear "not configured" message. No payment is required for the default setup.

  Note: when an OpenRouter key is configured, questions and the data
  schema/sample rows are sent to that cloud service for the LLM calls.

- **Databricks** (optional) — only used when `DATA_SOURCE=databricks`. The
  default `mock` source is a local DuckDB database and needs no account.
