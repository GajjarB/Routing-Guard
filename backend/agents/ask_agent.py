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
import re
from typing import Any

from backend.agents.llm import LLMError, chat, llm_disabled
from backend.agents.spec_extractor import MUTATION_WORDS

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
    "Given a business question, output ONE read-only DuckDB SQL query and nothing "
    "else. Rules: SELECT only; never INSERT/UPDATE/DELETE/DROP/ALTER/CREATE; use "
    "only the tables and columns listed below (match the column names EXACTLY, "
    "they are case-sensitive); always include a LIMIT (max 200); columns are "
    "imported from Excel and many numeric fields are stored as text, so use "
    "TRY_CAST(col AS DOUBLE) whenever you compare, sum, or average a value. "
    "Return only the SQL: no explanation, no commentary, no <think> blocks, no "
    "markdown fences."
)


def _build_sql_system(catalog: dict[str, list[str]] | None) -> str:
    """System prompt grounded on the REAL catalog so any column is answerable.

    Falls back to the compact static hint when no catalog is supplied (tests,
    direct calls). The strong read-only gate in main is still the trust boundary.
    """
    return _SQL_RULES + "\n\n" + _schema_context(catalog)


def _schema_context(catalog: dict[str, list[str]] | None) -> str:
    if not catalog:
        return _SCHEMA_HINT
    lines = ["Tables (DuckDB) with their exact, complete column lists:"]
    for table, columns in catalog.items():
        cols = ", ".join(columns) if columns else "(no columns)"
        lines.append(f"{table}(\n  {cols}\n)")
    return "\n".join(lines)

_ANSWER_SYSTEM = (
    "You are a data analyst answering a business user's question about SAP "
    "routing/BOM data. You are given the question, the SQL that ran, and the "
    "result rows as JSON. Write a clear, helpful answer in plain English.\n"
    "Guidelines:\n"
    "- Lead with the direct answer to the question (the key number or finding).\n"
    "- Add brief, useful context: call out notable values, materials, or "
    "patterns visible in the rows.\n"
    "- If several rows matched, you may summarise them (e.g. ranges, the top "
    "few) instead of listing everything — the full table is shown separately.\n"
    "- Use ONLY values present in the rows. Never invent numbers or facts.\n"
    "- If no rows matched, say so plainly and suggest what that means.\n"
    "- Keep it concise: 1-4 short sentences or a few bullet lines. Plain text "
    "(simple '- ' bullets are fine). Do not output markdown tables or code."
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
) -> str:
    """Turn a question (with optional prior turns) into a read-only SQL string."""
    cleaned = guard_question(question)
    system = _build_sql_system(catalog)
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
) -> str:
    """Ask the model to fix a query that parsed but failed at execution.

    DuckDB binder/type errors (e.g. ``trim(BIGINT)``, bad casts) are common from
    free models. One repair round, with the real error fed back, recovers most of
    them. Returns a new SELECT string; raises AskError if it still isn't a query.
    """
    system = _build_sql_system(catalog)
    user = (
        f"Question: {question}\n\n"
        f"This query failed to run:\n{failed_sql}\n\n"
        f"DuckDB error:\n{error}\n\n"
        "Return a corrected read-only SELECT query that fixes the error. Remember "
        "many columns are text, so wrap numeric comparisons in TRY_CAST(col AS "
        "DOUBLE). Return only the SQL."
    )
    raw = _llm_chat(system, user)
    sql = _strip_sql(raw)
    if not sql.lower().startswith(("select", "with")):
        raise AskError("Could not repair the query. Try rephrasing your question.")
    return sql


def summarize(question: str, rows: list[dict[str, Any]], sql: str | None = None) -> str:
    """Natural-language answer composed by the model from the rows. Never raises."""
    row_count = len(rows)
    try:
        sample = rows[:30]
        user = (
            f"Question: {question}\n"
            f"SQL: {sql or '(not provided)'}\n"
            f"Row count: {row_count}\n"
            f"Result rows (JSON, up to 30 shown): {json.dumps(sample, default=str)}"
        )
        answer = _llm_chat(_ANSWER_SYSTEM, user).strip()
        if answer:
            return answer
    except AskError:
        pass
    # Deterministic fallback if the model is unavailable or returns nothing.
    if row_count == 0:
        return "No rows matched your question."
    return f"{row_count} row(s) returned."
