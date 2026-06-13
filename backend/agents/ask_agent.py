"""Ask Anything — natural-language Q&A over routing/BOM data.

Read-only. The local Ollama model writes a DuckDB SELECT grounded on the real
catalog; the caller (main) runs it through the strong SELECT-only gate and the
DataSource. A second, optional model call phrases a one-line answer from the
rows — if it fails, a plain row-count summary is used instead, so results are
never blocked.

No keyword fallback here: open-ended Q&A genuinely needs the LLM, so when Ollama
is unavailable the agent raises a clear, actionable error.
"""

from __future__ import annotations

import json
import re
from typing import Any

from backend.agents.spec_extractor import (
    OLLAMA_HOST,
    OLLAMA_MODEL,
    OLLAMA_TIMEOUT,
    MUTATION_WORDS,
    _ollama_disabled,
)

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

_SQL_SYSTEM = (
    "You are a careful analytics assistant for SAP routing/BOM data in DuckDB. "
    "Given a business question, output ONE read-only DuckDB SQL query and nothing "
    "else. Rules: SELECT only; never INSERT/UPDATE/DELETE/DROP/ALTER/CREATE; use "
    "only the tables and columns listed; always include a LIMIT (max 200); use "
    "TRY_CAST when comparing text columns as numbers. Return only the SQL, no "
    "explanation, no markdown fences.\n\n" + _SCHEMA_HINT
)

_ANSWER_SYSTEM = (
    "You summarize SQL query results for a business user in ONE short, factual "
    "sentence. Be precise and do not invent numbers beyond the rows given."
)


class AskError(RuntimeError):
    """Raised when the Q&A agent cannot serve a question (e.g. Ollama down)."""


def _strip_sql(text: str) -> str:
    cleaned = text.strip()
    # Remove ```sql ... ``` or ``` ... ``` fences if the model added them.
    fence = re.match(r"^```(?:sql)?\s*(.*?)\s*```$", cleaned, re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    # Keep only the first statement.
    cleaned = cleaned.split(";")[0].strip()
    return cleaned


def _ollama_chat(system: str, user: str, *, as_json: bool = False) -> str:
    if _ollama_disabled():
        raise AskError(
            "Ask Anything needs the local Ollama model. It is currently disabled "
            "(OLLAMA_DISABLED). Unset it and start Ollama with `ollama serve`."
        )
    try:
        import httpx

        payload: dict[str, Any] = {
            "model": OLLAMA_MODEL,
            "stream": False,
            "options": {"temperature": 0},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if as_json:
            payload["format"] = "json"
        response = httpx.post(f"{OLLAMA_HOST}/api/chat", json=payload, timeout=OLLAMA_TIMEOUT)
        response.raise_for_status()
        return response.json().get("message", {}).get("content", "") or ""
    except AskError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AskError(
            "Local Ollama model is not reachable. Install it from https://ollama.com, "
            f"run `ollama pull {OLLAMA_MODEL}` and `ollama serve`, then try again."
        ) from exc


def guard_question(question: str) -> str:
    cleaned = question.strip()
    if len(cleaned) < 5:
        raise AskError("Please ask a fuller question about routing or BOM data.")
    lowered = cleaned.lower()
    if any(word in lowered for word in MUTATION_WORDS):
        raise AskError("This assistant is read-only and cannot change data.")
    return cleaned


def generate_sql(question: str, catalog: dict[str, list[str]] | None = None) -> str:
    """Turn a question into a single read-only SQL string (unvalidated)."""
    cleaned = guard_question(question)
    raw = _ollama_chat(_SQL_SYSTEM, cleaned)
    sql = _strip_sql(raw)
    if not sql.lower().startswith(("select", "with")):
        raise AskError("The model did not produce a SELECT query. Try rephrasing.")
    return sql


def summarize(question: str, rows: list[dict[str, Any]]) -> str:
    """One-line natural-language answer from rows. Never raises."""
    row_count = len(rows)
    if row_count == 0:
        return "No rows matched your question."
    try:
        sample = rows[:20]
        user = f"Question: {question}\nResult rows (JSON): {json.dumps(sample, default=str)}"
        answer = _ollama_chat(_ANSWER_SYSTEM, user).strip()
        return answer or f"{row_count} row(s) returned."
    except AskError:
        return f"{row_count} row(s) returned."
