"""Natural-language -> structured rule spec.

Primary path: an **OpenRouter** model (free tier, e.g. ``nex-agi/nex-n2-pro:free``)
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


def _llm_spec(text: str) -> dict[str, Any] | None:
    if llm_disabled():
        return None
    try:
        field_list = "\n".join(f"- {h['field']} ({h['table']}): {h['means']}" for h in FIELD_HINTS)
        content = chat(
            _SYSTEM_PROMPT + "\n\nField list:\n" + field_list,
            text,
            as_json=True,
        )
        spec = json.loads(content)
        return spec if isinstance(spec, dict) else None
    except (LLMError, json.JSONDecodeError, ValueError):
        # Any failure falls back to the deterministic keyword path.
        return None


def _keyword_spec(lowered: str) -> dict[str, Any] | None:
    final_inspection = _has(lowered, "final inspection", "endprüfung", "endpruefung", "endprufung")
    employee = _has(lowered, "employee", "worker", "labor", "labour", "anzma")
    time = _has(lowered, "time", "machine time", "standard value", "vgw")
    work_center = _has(lowered, "work center", "work centre", "arbpl", "arbid")
    base_quantity = _has(lowered, "base quantity", "bmsch")
    component_quantity = _has(lowered, "component quantity", "bom quantity", "stpo_menge", "menge")
    scrap = _has(lowered, "scrap", "ausch", "avoau")
    unit = _has(lowered, "unit", "uom", "meins")
    zero_or_missing = _has(lowered, "zero", "0", "missing", "blank", "empty", "null")
    negative = _has(lowered, "negative", "below zero", "< 0")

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
