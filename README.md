# Routing Guard - SAP Master Data Quality & AI Validation Workspace

**Routing Guard** is a read-only, enterprise-grade validation application for auditing SAP routing and BOM (Bill of Materials) master data from Databricks Excel exports. It empowers business users to discover, compile, and govern complex SQL validations in plain English-without writing code, querying databases, or touching SAP production systems directly.

The application is built on a swappable local-to-cloud data architecture, secured by a strict read-only SQL parser, and wrapped in a typography-first, borderless open-canvas visual interface.

---

## The Administrative Console (`http://localhost:8000/admin`)

Routing Guard includes a built-in, real-time administrative and system monitoring dashboard served directly by the FastAPI backend at `http://localhost:8000/admin`. 

This console provides administrators, developers, and data owners with deep visibility into the application's health, data pipelines, and AI compilers:

* **Real-Time Live Log Stream**: Connects to the backend via a live Server-Sent Events (SSE) stream (`/api/admin/stream`). It outputs a scrolling console of structured system events, SQL compilation steps, LLM prompt payloads, and security safety gate audits as they occur.
* **Run History Table**: Records a chronological, detailed audit of every validation run. It lists the timestamp, number of rules evaluated, total issues detected, and a breakdown of critical issues vs. warnings.
* **Rule Statistics Bar**: Displays live counters for Total Rules, Active Rules, Critical Rules, Warning Rules, and the total number of issues identified in the last run.
* **System Status & Integration Badges**:
  * **Active Data Source**: Instantly shows if the app is in offline **Mock DuckDB** mode or connected to a live **Databricks SQL Warehouse**.
  * **LLM Integration Status**: Shows if the OpenRouter API connection is active and displays the name of the active model (e.g., `openai/gpt-oss-120b:free`).
* **Live Execution Control**: Includes a primary **"Run All Rules"** trigger button that executes the full validation suite and refreshes the stats and run history in real-time.

---

## Design Philosophy & Recent Visual Polishes

The user interface is designed around a flat, high-contrast, typography-first aesthetic (utilizing Google Fonts *Outfit* for displays and *Inter* for body text) on a warm off-white sand canvas (`#fafaf8`). We have recently refined the entire workspace to ensure a premium, handcrafted, and completely cohesive look and feel:

* **Premium Card Enclosures & Spacing**: Restored solid card panels (`.panel`) with deep dual-layer shadows, rounded corners, and padding to the **Governance** tab, replacing unstyled, flat borderless container overrides.
* **Clickable Carousel Arrow Controls**: Integrated Lucide-based carousel arrow scroll buttons (`ChevronLeft`/`ChevronRight`) directly into the template selector header. Clicking them smoothly slides templates left and right, eliminating default browser scrollbar arrows.
* **Uniform Card Heights**: Set a consistent `min-height: 140px` on all suggest template cards to ensure they align in a perfectly uniform grid row.
* **Custom SQL Syntax Highlighting**: Developed a zero-dependency React SQL syntax highlighter (`HighlightedSql`) that tokenizes and colorizes SQL keywords, functions, strings, numbers, and comments inside a premium midnight-obsidian editor theme.
* **High-Contrast Floating Sidebar Toggle**: Fixed vertical squishing on the sticky drawer button (`height: 48px !important`) and gave it a high-contrast dark obsidian background, crisp white text, and a glowing flame-orange left border. On hover, it shifts to glowing orange, scales up, and slides leftwards.
* **Clean Validation Empty State**: Replaced the basic, empty table shell with a gorgeous full-width validation-clean dashboard panel featuring an animated green check shield, a detailed verification checklist, and a prominent re-run action button.
* **Chat Details Expanded by Default**: Configured the **Ask Anything** workspace to automatically render SQL queries and result tables in a fully expanded view upon response generation.
* **Fluid-Responsive Columns**: Implemented fluid-responsive flexbasis proportions for split-pane views, ensuring they scale down gracefully on medium screens and prevent horizontal layout overflows when sidebars are expanded.
* **Smart Badge Formatting**: The warning formatter normalizes spacing and underscores, transforming long, raw API warning strings into compact, highly legible badges (e.g. `"DUPLICATE SHAPE"` instead of `"DUPLICATE OR OVERLAP RESULT SHAPE"`).
* **Sidebar Close Buttons**: Sidebar close buttons utilize custom-styled circular designs (`.closeBtn`) that smoothly rotate on hover and transition to a soft red background.
* **Orange Tab Icon**: Updated the browser tab favicon to match the brand's primary orange-flame accent color (`#e8491d`).

---

## Core Features & Workspaces

### 1. Interactive Validation Dashboard
Overview of validation health, displaying key metrics (active rules, detected issues, critical alerts), the timestamp of the last run, and the latest rule additions.

### 2. Schema Explorer
Maps cryptic SAP-style column names (following the convention `[Description]_[SAP_Table]_[SAP_Field]`, such as `Number_of_employees_PLPO_ANZMA`) into clear business descriptions, their source tables, and their functional business areas (BOM, Routing, Costing, etc.).

### 3. Ask Anything (AI Chat Workspace)
An open-canvas chat interface where users can ask plain-English questions about their data (e.g., *"How many routing operations have zero employees?"*). The system compiles the question into SQL, runs it, and presents exact values (grouped by routing group) with zero rounding or approximations.

### 4. Create Rule (NL-to-SQL Compiler)
Allows users to describe a validation idea in plain English. The backend compiles the text into a catalog-validated, read-only SQL query, performs a safety check, runs it against the data, and saves it as a **Draft** rule.

### 5. Governance & Rule Lifecycle
Provides administrators with full lifecycle management (Draft → Active → Inactive → Deleted) of all business-authored and system rules. It displays version history, active statuses, and runs duplicate, overlap, and contradiction quality audits.

### 6. Results Audit
A detailed table of all master data anomalies detected during the latest run. It lists the rule, material number, routing group, operation, incorrect value, expected logic, and recommended correction. Reports are exportable as CSV or JSON.

---

## Technology Stack

| Layer | Technology | Description |
|-------|-----------|-------------|
| **Backend** | FastAPI + Uvicorn | High-performance Python web framework |
| **Data Engine** | DuckDB (Mock) / Databricks SQL | Local vector/SQL database or Cloud REST API |
| **SQL Safety Gate** | SQLGlot | Strict AST parser to block DDL and mutation queries |
| **LLM Gateway** | OpenRouter | Integrates `openai/gpt-oss-120b:free` or custom models |
| **Frontend** | React + Vite | Fast, responsive Single-Page Application (SPA) |
| **Styling** | Vanilla CSS | Custom, flat, high-contrast Sand/Ink/Flame theme |

---

## Swappable Data Source (Local-to-Cloud)

The application isolates all data access behind `backend/datasource.py`. You can switch between offline development and live cloud data via a single environment variable in your `.env` file:

* **Mock Mode** (`DATA_SOURCE=mock`, default): Automatically loads the sample routing export `data/Michael_Ruhland_CA03.xlsx` (CA03) and BOM export `data/Michael_Ruhland_CS03.xlsx` (CS03) into an in-memory DuckDB instance on startup. No cloud connection is required.
* **Databricks Mode** (`DATA_SOURCE=databricks`): Connects directly to a live Databricks SQL Warehouse using the official REST API. Requires `DATABRICKS_HOST`, `DATABRICKS_TOKEN`, and `DATABRICKS_WAREHOUSE_ID` in `.env`.

---

## Security & Safety Gates

* **Strict Read-Only Guard**: The backend parses all generated or user-typed SQL queries through **SQLGlot**. Any query containing write, modification, or structural keywords (`INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `CREATE`, `TRUNCATE`, `MERGE`) is blocked and rejected with an HTTP 400.
* **Catalog Constraints**: Generated SQL can only reference tables and columns that exist in the live database schema catalog, preventing SQL injection and LLM hallucinations.
* **Rate Limiting & Safeguards**: Business-authored rules are subject to per-IP rate limits and a total cap (`MAX_NL_RULES`) to protect server resources.

---

## Local Development Setup

### Quick Start (one command)
From the project root, install both stacks and run backend + frontend together:

```bash
npm run install:all   # pip install backend deps + npm install frontend
npm run dev           # runs backend (:8000) and frontend (:5173) concurrently
```

Or follow the manual steps below.

### 1. Environment Configuration
Copy the template and edit values as needed. All variables are optional — the defaults run fully offline and free:

```bash
cp .env.example .env
```

The most relevant variables (see `.env.example` for the complete, commented list):

```text
DATA_SOURCE=mock                   # 'mock' for local Excel, 'databricks' for cloud
OPENROUTER_API_KEY=                # Optional: free key at openrouter.ai (falls back to keyword compiler)
OPENROUTER_MODEL=openai/gpt-oss-120b:free
OPENROUTER_TIMEOUT=60
OPENROUTER_RETRIES=2               # Retries on 429 / 5xx / empty completion
ASK_COLUMNS_PER_TABLE=60           # Columns per table sent to the model in Ask Anything
APP_API_KEY=                       # Optional: shared secret for state-changing APIs
RULE_AUTO_ACTIVATE=false           # Set true to bypass manual admin approval
MAX_NL_RULES=200                   # Ceiling on stored business rules
RULE_RATE_LIMIT_PER_MIN=50         # Per-IP rule-creation rate limit

# Databricks mode only:
DATABRICKS_HOST=                   # https://your-workspace.cloud.databricks.com
DATABRICKS_WAREHOUSE_ID=
DATABRICKS_TOKEN=
DATABRICKS_CATALOG=dev_gold
DATABRICKS_SCHEMA=GX_P
```

### 2. Backend Setup
Ensure you have Python 3.9+ installed:

```bash
# Install dependencies
python -m pip install -r backend/requirements.txt

# Start backend server (runs at http://127.0.0.1:8000)
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload
```

### 3. Frontend Setup
Ensure you have Node.js installed:

```bash
# Navigate to frontend and install dependencies
cd frontend
npm install

# Start Vite dev server (runs at http://127.0.0.1:5173)
npm run dev
```

### 4. Running Tests
To run the backend test suite:
```bash
cd backend
pytest tests/
```

---

## 3-Minute Demonstration Script

1. **Upload Data**: Click the **Upload** icon in the topbar to load CA03/CS03 Excel files (the sample `Michael_Ruhland_CA03.xlsx` / `Michael_Ruhland_CS03.xlsx` ship in `data/` and load automatically on startup).
2. **Explore Schema**: Go to **Schema Explorer** to show how cryptic SAP fields (e.g. `PLPO_ANZMA`) are mapped to clean business terms.
3. **Run Suite**: Click the primary **Run All** button in the topbar, which redirects to **Results** showing all detected data quality issues.
4. **Natural Language Query**: Open **Ask Anything** and type *"List materials whose BOM components have negative quantity"* to see exact, structured data responses.
5. **Create a Rule**: Go to **Create Rule**, type *"Flag BOM components where the component quantity is zero or missing"*, click **Generate Rule**, inspect the SQL and data preview, and click **Approve & Activate**.
6. **Rule Governance**: Navigate to **Governance** to show the newly activated rule in the rule history and review its quality warning audits.
7. **Monitor Logs**: Open **`http://localhost:8000/admin`** in a separate browser tab to show real-time system logs, compilation events, and execution run history.

---

## License & Attribution

No open-source license has been assigned yet — treat this repository as **proprietary / internal MVP** unless a `LICENSE` file is added. Third-party dependency licenses are listed in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
