"""Natural-language -> structured rule spec.

Primary path: an **OpenRouter** model (free tier, e.g. ``nvidia/nemotron-3-ultra-550b-a55b:free``)
proposes a structured spec. The model never writes SQL — it only fills a small
JSON spec, which the deterministic compiler validates against the live catalog.
A hallucinated column is rejected before any SQL exists.

Fallback path: if OpenRouter is not configured / unreachable / returns junk, a
keyword extractor produces the spec instead, so the app is always executable
with zero external dependencies.

Hard guards (vague / unsafe / unsupported) run BEFORE the model, so behaviour
is deterministic regardless of whether the LLM is present.
"""

from __future__ import annotations

import json
import re
from typing import Any

from backend.agents.llm import LLMError, chat, get_model, llm_disabled, set_model, status
from backend.agents.rule_compiler import CompileError, compile_spec

MUTATION_WORDS = {
    "insert", "update", "delete", "drop", "alter", "create",
    "truncate", "merge", "modify", "write back",
}


def llm_status() -> dict[str, Any]:
    """Report whether the OpenRouter model is configured (for the UI)."""
    return status()


# Curated, business-relevant SAP fields the model may choose from. Keeps the
# prompt small and grounds the model; the compiler still validates against the
# real catalog, so this list is a hint, not the trust boundary.
FIELD_HINTS: list[dict[str, str]] = [
    {"table": "routing", "field": "Number_of_employees_PLPO_ANZMA", "means": "employee / worker count on a routing operation"},
    {"table": "routing", "field": "Object_ID_PLPO_ARBID", "means": "work center / object id of a routing operation"},
    {"table": "routing", "field": "Base_Quantity_PLPO_BMSCH", "means": "routing base quantity"},
    {"table": "routing", "field": "Standard_Value_PLPO_VGW01", "means": "standard value / machine or labor time"},
    {"table": "routing", "field": "Operation_short_text_PLPO_LTXA1", "means": "operation text (e.g. ENDPRUEFUNG / final inspection)"},
    {"table": "bom", "field": "Component_Quantity_STPO_MENGE", "means": "BOM component quantity"},
    {"table": "bom", "field": "Component_UoM_STPO_MEINS", "means": "BOM component unit of measure"},
    {"table": "bom", "field": "Component_Scrap__STPO_AUSCH", "means": "BOM component scrap percentage"},
]

_SYSTEM_PROMPT = (
    "You convert a business user's plain-English data-validation idea into a "
    "STRICT JSON spec. You never write SQL. Output ONLY a JSON object with keys: "
    "table (routing|bom), field (exact column name from the field list), "
    "operator (one of: is_missing, is_zero, is_negative, is_nonpositive, "
    "greater_than, less_than, final_inspection_no_workload, inconsistent_across), "
    "value (number, only for greater_than/less_than), group_field (column, only "
    "for inconsistent_across), severity (critical|warning), intent (short text). "
    "For final inspection / ENDPRUEFUNG with no workers or time, use operator "
    "final_inspection_no_workload on table routing. Choose field strictly from "
    "the provided field list."
)


class VagueRuleError(ValueError):
    """Text is too vague / unsafe / unsupported to build a rule."""


def _guard(text: str) -> str:
    cleaned = text.strip()
    lowered = cleaned.lower()
    if len(cleaned) < 12:
        raise VagueRuleError(
            "This rule is too vague. Mention routing, BOM, work center, "
            "employee count, time, unit, or scrap."
        )
    if any(word in lowered for word in MUTATION_WORDS):
        raise VagueRuleError("This rule is unsafe because it appears to modify data.")
    if "setup time" in lowered and not _has(lowered, "final inspection", "endprüfung", "endpruefung", "endprufung"):
        raise VagueRuleError(
            "I could not find a matching SAP field for setup time. Mention final "
            "inspection time or a known standard value field."
        )
    return lowered


def _has(text: str, *terms: str) -> bool:
    return any(term in text for term in terms)


def _extract_json_object(content: str) -> dict[str, Any] | None:
    """Parse a JSON object from a model reply, tolerating fences/prose.

    Many free models ignore ``response_format`` and wrap the object in prose or
    ```json fences. Try a direct parse first, then the first {...} block.
    """
    cleaned = (content or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)\s*```", cleaned, re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if match:
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def _llm_spec(text: str) -> dict[str, Any] | None:
    if llm_disabled():
        return None
    field_list = "\n".join(f"- {h['field']} ({h['table']}): {h['means']}" for h in FIELD_HINTS)
    system = _SYSTEM_PROMPT + "\n\nField list:\n" + field_list
    # Prefer JSON mode, but fall back to a plain call for models that reject
    # response_format (otherwise the whole LLM path silently never runs).
    for as_json in (True, False):
        try:
            content = chat(system, text, as_json=as_json)
        except LLMError:
            return None
        spec = _extract_json_object(content)
        if spec is not None:
            return spec
    return None


def _mentions_zero(lowered: str) -> bool:
    """True only for an explicit empty/zero concept.

    Avoids the old bug where a bare ``"0"`` substring matched any number
    ("100 employees", "2020") and misclassified the rule. The digit 0 only
    counts as a standalone token.
    """
    if _has(lowered, "zero", "missing", "blank", "empty", "null", "not maintained", "no value"):
        return True
    return re.search(r"(?<![\d.])0(?![\d.])", lowered) is not None


def _keyword_spec(lowered: str) -> dict[str, Any] | None:
    final_inspection = _has(lowered, "final inspection", "endprüfung", "endpruefung", "endprufung")
    employee = _has(lowered, "employee", "worker", "labor", "labour", "anzma")
    time = _has(lowered, "time", "machine time", "standard value", "vgw")
    work_center = _has(lowered, "work center", "work centre", "arbpl", "arbid")
    base_quantity = _has(lowered, "base quantity", "bmsch")
    component_quantity = _has(lowered, "component quantity", "bom quantity", "stpo_menge", "menge")
    scrap = _has(lowered, "scrap", "ausch", "avoau")
    unit = _has(lowered, "unit", "uom", "meins")
    zero_or_missing = _mentions_zero(lowered)
    negative = _has(lowered, "negative", "below zero", "less than zero", "< 0")
    inconsistent = _has(lowered, "inconsistent", "inconsistency", "differ", "different across", "varies", "vary", "mismatch", "not consistent")

    # Inconsistency across a grouping field (operator inconsistent_across).
    if inconsistent:
        if employee and work_center:
            return {"table": "routing", "field": "Number_of_employees_PLPO_ANZMA", "group_field": "Object_ID_PLPO_ARBID", "operator": "inconsistent_across", "severity": "warning"}
        if base_quantity:
            return {"table": "routing", "field": "Base_Quantity_PLPO_BMSCH", "group_field": "Group_PLPO_PLNNR", "operator": "inconsistent_across", "severity": "warning"}

    if final_inspection and (employee or time):
        return {"table": "routing", "operator": "final_inspection_no_workload", "severity": "critical"}
    if work_center and zero_or_missing:
        return {"table": "routing", "field": "Object_ID_PLPO_ARBID", "operator": "is_missing", "severity": "critical"}
    if base_quantity and zero_or_missing:
        return {"table": "routing", "field": "Base_Quantity_PLPO_BMSCH", "operator": "is_nonpositive", "severity": "warning"}
    if component_quantity and negative:
        return {"table": "bom", "field": "Component_Quantity_STPO_MENGE", "operator": "is_negative", "severity": "critical"}
    if component_quantity and zero_or_missing:
        return {"table": "bom", "field": "Component_Quantity_STPO_MENGE", "operator": "is_zero", "severity": "critical"}
    if scrap and zero_or_missing:
        return {"table": "bom", "field": "Component_Scrap__STPO_AUSCH", "operator": "is_zero", "severity": "warning"}
    if unit and zero_or_missing:
        return {"table": "bom", "field": "Component_UoM_STPO_MEINS", "operator": "is_missing", "severity": "critical"}
    if employee and (zero_or_missing or negative):
        return {"table": "routing", "field": "Number_of_employees_PLPO_ANZMA", "operator": "is_nonpositive", "severity": "warning"}
    return None


def build_rule(rule_text: str, catalog: dict[str, list[str]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Turn plain English into a compiled, catalog-validated rule.

    Returns ``(rule_dict, meta)`` where ``meta`` records which path was used.
    Raises ``VagueRuleError`` if neither path can build a safe rule.
    """
    lowered = _guard(rule_text)
    intent = rule_text.strip()

    # 1) Try the OpenRouter LLM. Override intent so rule ids stay stable + readable.
    spec = _llm_spec(rule_text)
    if spec is not None:
        spec["intent"] = intent
        try:
            return compile_spec(spec, catalog), {"source": "openrouter", "model": get_model(), "spec": spec}
        except CompileError:
            pass  # bad/hallucinated spec -> fall through to keywords

    # 2) Deterministic keyword fallback.
    spec = _keyword_spec(lowered)
    if spec is not None:
        spec["intent"] = intent
        try:
            return compile_spec(spec, catalog), {"source": "keyword", "spec": spec}
        except CompileError as exc:
            raise VagueRuleError(str(exc)) from exc

    raise VagueRuleError(
        "This rule is too vague. Mention routing, BOM, work center, employee "
        "count, time, unit, or scrap."
    )
