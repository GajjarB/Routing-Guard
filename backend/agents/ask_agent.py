"""Ask Anything — natural-language Q&A over routing/BOM data.

Read-only. The OpenRouter model writes a DuckDB SELECT grounded on the real
catalog; the caller (main) runs it through the strong SELECT-only gate and the
DataSource. A second model call phrases a one-line answer from the rows — if it
fails, a plain row-count summary is used instead, so results are never blocked.

No keyword fallback here: open-ended Q&A genuinely needs the LLM, so when
OpenRouter is unavailable the agent raises a clear, actionable error.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from backend.agents.llm import LLMError, chat, chat_stream, llm_disabled
from backend.agents.spec_extractor import MUTATION_WORDS


def load_table_descriptions() -> dict[str, str]:
    """Load SAP table context from description files, keyed by table name."""
    descriptions: dict[str, str] = {}
    tableinfos_dir = Path(__file__).resolve().parents[1] / "tableinfos"
    for name, table_key in [("routings", "routing"), ("bom", "bom")]:
        p = tableinfos_dir / f"{name}.description"
        if p.exists():
            descriptions[table_key] = p.read_text(encoding="utf-8")
    return descriptions

# Compact, business-relevant schema shown to the model. The strong read-only
# gate in main validates against the full real catalog, so this is grounding,
# not the trust boundary.
_SCHEMA_HINT = """Tables (DuckDB):
routing(
  Material_MAPL_MATNR, Group_PLPO_PLNNR, Activity_PLPO_VORNR,
  Operation_short_text_PLPO_LTXA1, Object_ID_PLPO_ARBID,
  Number_of_employees_PLPO_ANZMA, Base_Quantity_PLPO_BMSCH,
  Standard_Value_PLPO_VGW01, Standard_Value_PLPO_VGW02, Standard_Value_PLPO_VGW03
)
bom(
  Material_MAST_MATNR, Bill_of_Material_STPO_STLNR, Component_STPO_IDNRK,
  Component_Quantity_STPO_MENGE, Component_UoM_STPO_MEINS, Component_Scrap__STPO_AUSCH
)"""

_SQL_RULES = (
    "You are a careful analytics assistant for SAP routing/BOM data in DuckDB. "
    "Given a business question, output ONE read-only DuckDB SQL query and nothing else.\n\n"
    "STRICT RULES:\n"
    "1. SELECT only — never INSERT/UPDATE/DELETE/DROP/ALTER/CREATE/TRUNCATE.\n"
    "2. Use ONLY tables 'routing' and 'bom' (lowercase). No other tables exist.\n"
    "3. Column names are CASE-SENSITIVE and long (e.g. Material_MAPL_MATNR) — copy them EXACTLY from the schema.\n"
    "4. Always include LIMIT 200.\n"
    "5. COLUMN TYPES matter — the schema shows each column's DuckDB type:\n"
    "   - BIGINT and DOUBLE columns are natively numeric — compare directly without any casting: col > 0, col = 0, COALESCE(col, 0).\n"
    "   - NEVER apply UPPER(), TRIM(), LIKE, LENGTH(), or any string function to a BIGINT or DOUBLE column — it will cause a runtime error.\n"
    "   - VARCHAR columns: use UPPER(TRIM(COALESCE(col, ''))) for string comparisons.\n"
    "   - TIMESTAMP_NS / TIMESTAMP columns: use date/time functions as needed.\n"
    "6. NULL-safe numeric zero check: COALESCE(numeric_col, 0) = 0 (works for BIGINT and DOUBLE).\n"
    "7. Final inspection detection (Operation_short_text_PLPO_LTXA1 is VARCHAR):\n"
    "   UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) LIKE '%ENDPRUEFUNG%'\n"
    "   OR UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) LIKE '%ENDPRÜFUNG%'\n"
    "   OR UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) LIKE '%FINAL INSPECTION%'.\n"
    "8. Return ONLY the SQL — no explanation, no <think> blocks, no markdown fences, no commentary.\n"
    "9. When counting or aggregating: COUNT(*) for rows, SUM(col) for native numeric cols (BIGINT/DOUBLE).\n"
    "10. For VARCHAR string comparisons: UPPER(TRIM(COALESCE(col, ''))).\n"
    "11. Use TRY_CAST(col AS DOUBLE) ONLY for VARCHAR columns that store numbers as text — not needed for BIGINT/DOUBLE columns.\n"
    "12. The schema below shows every available column with its DuckDB type. Use it to pick correct column names and avoid type errors."
)


def _build_sql_system(
    catalog: dict[str, list[str]] | None,
    descriptions: dict[str, str] | None = None,
    types: dict[str, dict[str, str]] | None = None,
) -> str:
    """System prompt grounded on the REAL catalog so any column is answerable.

    Falls back to the compact static hint when no catalog is supplied (tests,
    direct calls). The strong read-only gate in main is still the trust boundary.
    If SAP table descriptions are provided they are prepended so the model
    understands field meanings without hallucinating column names.
    Column types are included so the model knows which columns are BIGINT/DOUBLE
    (numeric, compare directly) vs VARCHAR (string, use UPPER/TRIM/LIKE).
    """
    schema = _schema_context(catalog, types)
    if descriptions:
        desc_block = "\n\n".join(
            f"--- {table.upper()} TABLE DESCRIPTION ---\n{desc}"
            for table, desc in descriptions.items()
            if desc
        )
        return _SQL_RULES + "\n\n" + desc_block + "\n\n" + schema
    return _SQL_RULES + "\n\n" + schema


def _schema_context(
    catalog: dict[str, list[str]] | None,
    types: dict[str, dict[str, str]] | None = None,
) -> str:
    if not catalog:
        return _SCHEMA_HINT
    lines = ["Tables (DuckDB) — exact column names with DuckDB types (use types to write correct SQL):"]
    for table, columns in catalog.items():
        table_types = (types or {}).get(table, {})
        col_parts: list[str] = []
        for col in columns:
            col_type = table_types.get(col, "")
            col_parts.append(f"{col} {col_type}".strip() if col_type else col)
        cols = ",\n  ".join(col_parts) if col_parts else "(no columns)"
        lines.append(f"{table}(\n  {cols}\n)")
    return "\n".join(lines)


# Business-relevant columns always offered to the model regardless of the
# question, so common asks work even when nothing else matches. The full real
# catalog remains the validation trust boundary in main.
CORE_COLUMNS: dict[str, list[str]] = {
    "routing": [
        # Material identification
        "Material_MAPL_MATNR", "Plant_MAPL_WERKS", "Routing_Version_MAPL_VERSN",
        "Material_Description_E_MAKT_MAKTX_MAPL", "Material_Description_D_MAKT_MAKTX_MAPL",
        "Deletion_Indicator_MAPL_LOEKZ",
        # Routing header
        "Group_PLPO_PLNNR", "Group_PLKO_PLNNR", "Base_Quantity_PLKO_BMSCH",
        "Overall_Status_PLKO_STATU", "Usage_PLKO_VERWE", "Description_PLKO_KTEXT",
        "Planner_Group_PLKO_VAGRP",
        # Operations (most important)
        "Activity_PLPO_VORNR", "Control_key_PLPO_STEUS", "Object_ID_PLPO_ARBID",
        "Plant_PLPO_WERKS", "Operation_short_text_PLPO_LTXA1",
        "Standard_Value_PLPO_VGW01", "Standard_Value_PLPO_VGW02", "Standard_Value_PLPO_VGW03",
        "Standard_Value_PLPO_VGW04", "Standard_Value_PLPO_VGW05", "Standard_Value_PLPO_VGW06",
        "Standard_Value_Unit_PLPO_VGE01", "Standard_Value_Unit_PLPO_VGE02", "Standard_Value_Unit_PLPO_VGE03",
        "Number_of_employees_PLPO_ANZMA", "Base_Quantity_PLPO_BMSCH",
        "Activity_Type_PLPO_LAR01", "Activity_Type_PLPO_LAR02", "Activity_Type_PLPO_LAR03",
        "Routing_Version_PLPO_VERSN", "Deletion_Indicator_PLPO_LOEKZ",
        # Work center
        "Object_ID_CRHD_OBJID", "Work_center_CRHD_ARBPL", "Plant_CRHD_WERKS",
        "Standard_Value_Key_CRHD_VGWTS", "Control_key_CRHD_STEUS",
    ],
    "bom": [
        # Material assignment
        "Material_MAST_MATNR", "Bill_of_Material_MAST_STLNR", "Alternative_BOM_MAST_STLAL",
        "BOM_Usage_MAST_STLAN", "Plant_MAST_WERKS",
        "Material_Description_E_MAKT_MAKTX_MAST", "Material_Description_D_MAKT_MAKTX_MAST",
        # BOM header
        "Bill_of_Material_STKO_STLNR", "Alternative_BOM_STKO_STLAL",
        "BOM_Status_STKO_STLST", "Base_quantity_STKO_BMENG", "Base_Unit_of_Measure_STKO_BMEIN",
        # BOM items (most important)
        "Bill_of_Material_STPO_STLNR", "Component_STPO_IDNRK", "Item_Number_STPO_POSNR",
        "Item_category_STPO_POSTP", "Component_Quantity_STPO_MENGE", "Component_UoM_STPO_MEINS",
        "Component_Scrap__STPO_AUSCH", "Operation_Scrap_in__STPO_AVOAU",
        "Fixed_Quantity_STPO_FMENG", "Net_Scrap_Indicator_STPO_NETAU",
        "Production_relevant_STPO_SANFE", "Plant_maintenance_STPO_SANIN",
        "Relevancy_to_costing_STPO_SANKA", "Deletion_Indicator_STPO_LKENZ",
        "Usage_Probability_STPO_EWAHR", "AltItemGroup_STPO_ALPGR",
    ],
}

# How many columns per table to expose to the model. The old "send all ~917
# columns" prompt was the main latency/token cost; ranking by relevance keeps the
# prompt small and the model fast while still covering the asked-about fields.
_COLUMNS_PER_TABLE = int(os.environ.get("ASK_COLUMNS_PER_TABLE", "60"))


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def select_relevant_columns(
    question: str,
    catalog: dict[str, list[str]],
    history: list[dict[str, Any]] | None = None,
    per_table: int = _COLUMNS_PER_TABLE,
) -> dict[str, list[str]]:
    """Trim the catalog to columns relevant to the question (+ core columns).

    Scores each column by token overlap with the question and recent history,
    keeps the best ``per_table`` per table, and always includes CORE_COLUMNS.
    Dramatically shrinks the SQL-generation prompt versus sending every column.
    """
    query_tokens = _tokens(question)
    for turn in history or []:
        query_tokens |= _tokens(str(turn.get("question", "")))

    trimmed: dict[str, list[str]] = {}
    for table, columns in catalog.items():
        column_set = set(columns)
        kept: list[str] = [c for c in CORE_COLUMNS.get(table, []) if c in column_set]
        scored = sorted(
            ((len(query_tokens & _tokens(c)), c) for c in columns),
            key=lambda pair: (-pair[0], pair[1]),
        )
        for score, column in scored:
            if score <= 0 or len(kept) >= per_table:
                break
            if column not in kept:
                kept.append(column)
        trimmed[table] = kept[:per_table] if kept else columns[:per_table]
    return trimmed

_ANSWER_SYSTEM = (
    "You are a data reporting assistant for SAP routing/BOM data.\n\n"
    "A pre-formatted DATA BLOCK is provided below the question — it is the exact "
    "ground truth from the database. Your job is to present this data faithfully.\n\n"
    "STRICT RULES — breaking these produces wrong, unverifiable answers:\n"
    "1. Copy ALL numeric values VERBATIM from the DATA BLOCK. NEVER round, convert, "
    "or approximate.\n"
    "   • '0.38 employees' must be written as '0.38' — never as '3' or 'less than 1'.\n"
    "   • '3.0' must stay '3.0' — never collapse to '3 workers'.\n"
    "2. NEVER invent or add routing groups, activities, components, or values that "
    "are NOT in the DATA BLOCK.\n"
    "3. NEVER merge or mix data between different routing groups or BOMs.\n"
    "4. Start with one concise sentence that directly answers the question "
    "(e.g. total count, key finding).\n"
    "5. Then list the data using the same structure as the DATA BLOCK — exact "
    "routing group numbers, exact activity numbers, exact operation texts, exact "
    "employee counts.\n"
    "6. Plain text only — '•' or '-' bullets are fine. No markdown tables, no code.\n"
    "7. If there are more than 15 items, list the first 10 exactly and state "
    "'... and N more rows (see table below)'. Never fabricate the omitted rows.\n"
    "8. If zero rows returned, say 'No data matched' and do not invent results."
)


class AskError(RuntimeError):
    """Raised when the Q&A agent cannot serve a question (e.g. LLM not configured)."""


def _strip_sql(text: str) -> str:
    """Extract a single SELECT/WITH statement from a model reply.

    Free and reasoning models often wrap the answer in <think> blocks, prose, or
    markdown fences even when told not to. Be liberal: strip reasoning, prefer a
    fenced block, otherwise grab the first SELECT/WITH and run to the first
    statement terminator.
    """
    cleaned = (text or "").strip()
    # Drop <think>...</think> reasoning blocks some models emit inline.
    cleaned = re.sub(r"<think>.*?</think>", " ", cleaned, flags=re.DOTALL | re.IGNORECASE).strip()
    # Prefer the contents of a ```sql ... ``` (or plain ``` ... ```) fence anywhere.
    fence = re.search(r"```(?:sql)?\s*(.*?)\s*```", cleaned, re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    # If prose precedes the query, start at the first SELECT or WITH keyword.
    match = re.search(r"\b(select|with)\b", cleaned, re.IGNORECASE)
    if match:
        cleaned = cleaned[match.start():]
    # Keep only the first statement.
    cleaned = cleaned.split(";")[0].strip()
    return cleaned


def _llm_chat(system: str, user: str) -> str:
    if llm_disabled():
        raise AskError(
            "Ask Anything needs an OpenRouter model. Set OPENROUTER_API_KEY in "
            "your .env (free key at https://openrouter.ai/keys), then try again."
        )
    try:
        return chat(system, user)
    except LLMError as exc:
        raise AskError(str(exc)) from exc


def guard_question(question: str) -> str:
    cleaned = question.strip()
    if len(cleaned) < 5:
        raise AskError("Please ask a fuller question about routing or BOM data.")
    lowered = cleaned.lower()
    if any(word in lowered for word in MUTATION_WORDS):
        raise AskError("This assistant is read-only and cannot change data.")
    return cleaned


def _history_context(history: list[dict[str, Any]] | None) -> str:
    """Render prior turns so follow-ups ('now only critical') can be resolved.

    Each item is {"question": str, "sql": str}. Only the last few are used to
    keep the prompt small and focused.
    """
    if not history:
        return ""
    lines: list[str] = []
    for turn in history[-4:]:
        q = str(turn.get("question", "")).strip()
        sql = str(turn.get("sql", "")).strip()
        if not q:
            continue
        lines.append(f"Q: {q}")
        if sql:
            lines.append(f"SQL: {sql}")
    if not lines:
        return ""
    return (
        "Earlier in this conversation (most recent last):\n"
        + "\n".join(lines)
        + "\n\nThe next question may be a follow-up that refines the previous "
        "one (e.g. 'only critical', 'group by material', 'sort descending'). "
        "Resolve it against that context.\n\n"
    )


def generate_sql(
    question: str,
    catalog: dict[str, list[str]] | None = None,
    history: list[dict[str, Any]] | None = None,
    types: dict[str, dict[str, str]] | None = None,
) -> str:
    """Turn a question (with optional prior turns) into a read-only SQL string."""
    cleaned = guard_question(question)
    descriptions = load_table_descriptions()
    system = _build_sql_system(catalog, descriptions, types)
    user = _history_context(history) + f"Question: {cleaned}"
    raw = _llm_chat(system, user)
    sql = _strip_sql(raw)
    if not sql.lower().startswith(("select", "with")):
        snippet = (raw or "").strip().replace("\n", " ")[:160]
        raise AskError(
            "The model did not return a SELECT query. Try rephrasing your "
            f"question. (model said: {snippet!r})"
        )
    return sql


def repair_sql(
    question: str,
    failed_sql: str,
    error: str,
    catalog: dict[str, list[str]] | None = None,
    types: dict[str, dict[str, str]] | None = None,
) -> str:
    """Ask the model to fix a query that parsed but failed at execution.

    DuckDB binder/type errors (e.g. UPPER(BIGINT), TRIM(BIGINT)) are common from
    free models that don't see column types. One repair round with the real error
    and type info fed back recovers most failures.
    Returns a new SELECT string; raises AskError if it still isn't a query.
    """
    descriptions = load_table_descriptions()
    system = _build_sql_system(catalog, descriptions, types)
    user = (
        f"Question: {question}\n\n"
        f"This query failed to run:\n{failed_sql}\n\n"
        f"DuckDB error:\n{error}\n\n"
        "Return a corrected read-only SELECT query that fixes the error.\n"
        "Key fix: BIGINT and DOUBLE columns are numeric — never apply UPPER(), TRIM(), or LIKE to them.\n"
        "Only VARCHAR columns need UPPER(TRIM(COALESCE(col, ''))).\n"
        "The schema above shows each column's type. Return only the corrected SQL."
    )
    raw = _llm_chat(system, user)
    sql = _strip_sql(raw)
    if not sql.lower().startswith(("select", "with")):
        raise AskError("Could not repair the query. Try rephrasing your question.")
    return sql


def _format_rows_verbatim(rows: list[dict[str, Any]]) -> str:
    """Deterministic structured formatter — all values copied exactly, no rounding.

    Groups routing rows by routing group so the LLM cannot mix values across groups.
    Falls back to flat key=value format for non-routing/BOM queries (aggregates, counts).
    """
    if not rows:
        return "0 rows returned."

    first = rows[0]
    total = len(rows)

    # Routing query: group by routing group, list activities with exact values
    if "Group_PLPO_PLNNR" in first and "Activity_PLPO_VORNR" in first:
        groups: dict[Any, list[dict[str, Any]]] = {}
        for row in rows:
            grp = row.get("Group_PLPO_PLNNR", "?")
            groups.setdefault(grp, []).append(row)

        lines: list[str] = [
            f"Total: {total} operation row(s) across {len(groups)} routing group(s)\n"
        ]
        _routing_skip = {
            "Group_PLPO_PLNNR", "Activity_PLPO_VORNR",
            "Operation_short_text_PLPO_LTXA1", "Number_of_employees_PLPO_ANZMA",
            "Material_MAPL_MATNR",
        }
        for grp, grp_rows in groups.items():
            lines.append(f"Routing Group {grp} — {len(grp_rows)} operation(s):")
            for row in grp_rows:
                act = row.get("Activity_PLPO_VORNR", "?")
                txt = (row.get("Operation_short_text_PLPO_LTXA1") or "").strip()
                emp = row.get("Number_of_employees_PLPO_ANZMA")
                mat = row.get("Material_MAPL_MATNR")

                parts: list[str] = [f"  Activity {act}"]
                if txt:
                    parts.append(f'"{txt}"')
                if emp is not None:
                    parts.append(f"employees={emp}")
                if mat is not None:
                    parts.append(f"material={mat}")

                extras = [
                    (k, v) for k, v in row.items()
                    if k not in _routing_skip and v is not None and v != ""
                ]
                for k, v in extras[:4]:
                    short_key = k.rsplit("_", 2)[0] if k.count("_") >= 2 else k
                    parts.append(f"{short_key}={v}")

                lines.append(" | ".join(parts))
            lines.append("")
        return "\n".join(lines)

    # BOM query: flat list with key BOM fields shown verbatim
    _bom_keys = [
        "Bill_of_Material_STPO_STLNR", "Material_MAST_MATNR", "Component_STPO_IDNRK",
        "Item_Number_STPO_POSNR", "Item_category_STPO_POSTP",
        "Component_Quantity_STPO_MENGE", "Component_UoM_STPO_MEINS",
        "Component_Scrap__STPO_AUSCH", "Operation_Scrap_in__STPO_AVOAU",
    ]
    if any(k in first for k in _bom_keys):
        lines = [f"Total: {total} BOM item row(s)\n"]
        for i, row in enumerate(rows[:50], 1):
            parts = []
            for k in _bom_keys:
                if k in row and row[k] is not None:
                    label = k.split("_")[0]
                    parts.append(f"{label}={row[k]}")
            # Any remaining columns
            shown = set(_bom_keys)
            for k, v in row.items():
                if k not in shown and v is not None and v != "":
                    parts.append(f"{k.split('_')[0]}={v}")
                    if len(parts) >= 8:
                        break
            lines.append(f"  Row {i}: {', '.join(parts)}")
        if total > 50:
            lines.append(f"  ... and {total - 50} more rows")
        return "\n".join(lines)

    # Generic / aggregate: flat key=value per row
    lines = [f"Total: {total} row(s)\n"]
    for i, row in enumerate(rows[:30], 1):
        pairs = [f"{k}={v}" for k, v in row.items() if v is not None and v != ""]
        lines.append(f"  Row {i}: {', '.join(pairs)}")
    if total > 30:
        lines.append(f"  ... and {total - 30} more rows")
    return "\n".join(lines)


def _answer_prompt(question: str, rows: list[dict[str, Any]], sql: str | None) -> str:
    formatted = _format_rows_verbatim(rows)
    return (
        f"Question: {question}\n\n"
        f"DATA BLOCK (exact values from database — copy verbatim, never round):\n"
        f"{formatted}\n\n"
        f"SQL executed: {sql or '(not provided)'}"
    )


def _fallback_answer(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "No rows matched your question."
    return f"{len(rows)} row(s) returned."


def summarize(question: str, rows: list[dict[str, Any]], sql: str | None = None) -> str:
    """Natural-language answer composed by the model from the rows. Never raises."""
    try:
        answer = _llm_chat(_ANSWER_SYSTEM, _answer_prompt(question, rows, sql)).strip()
        if answer:
            return answer
    except AskError:
        pass
    # Deterministic fallback if the model is unavailable or returns nothing.
    return _fallback_answer(rows)


def summarize_stream(question: str, rows: list[dict[str, Any]], sql: str | None = None):
    """Yield answer text deltas. Falls back to a deterministic summary on failure.

    Never raises — if the model is unavailable or streams nothing, yields the
    deterministic summary so the user always gets an answer.
    """
    if llm_disabled():
        yield _fallback_answer(rows)
        return
    streamed_any = False
    try:
        for piece in chat_stream(_ANSWER_SYSTEM, _answer_prompt(question, rows, sql)):
            if piece:
                streamed_any = True
                yield piece
    except LLMError:
        streamed_any = False
    if not streamed_any:
        yield _fallback_answer(rows)
