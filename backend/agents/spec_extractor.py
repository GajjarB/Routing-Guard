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
    {"table": "routing", "field": "Standard_Value_PLPO_VGW01", "means": "standard value 1 — machine or labor time (use for high-value or zero checks)"},
    {"table": "routing", "field": "Standard_Value_PLPO_VGW02", "means": "standard value 2 — run time"},
    {"table": "routing", "field": "Standard_Value_PLPO_VGW03", "means": "standard value 3 — teardown time"},
    {"table": "routing", "field": "Operation_short_text_PLPO_LTXA1", "means": "operation text (e.g. ENDPRUEFUNG / final inspection) — use is_missing to check blank"},
    {"table": "bom", "field": "Component_Quantity_STPO_MENGE", "means": "BOM component quantity (use is_zero, is_negative, or greater_than)"},
    {"table": "bom", "field": "Component_UoM_STPO_MEINS", "means": "BOM component unit of measure"},
    {"table": "bom", "field": "Component_Scrap__STPO_AUSCH", "means": "BOM component scrap percentage (AUSCH) — use greater_than or is_negative"},
    {"table": "bom", "field": "Operation_Scrap_in__STPO_AVOAU", "means": "BOM operation scrap percentage (AVOAU) — additional loss during operation"},
    {"table": "bom", "field": "Component_STPO_IDNRK", "means": "BOM component material number — use is_missing to find blank entries"},
]

_SYSTEM_PROMPT = (
    "You convert a business user's plain-English data-validation idea into a "
    "STRICT JSON spec. You never write SQL. Output ONLY a JSON object with keys: "
    "table (routing|bom), field (exact column name from the field list), "
    "operator (one of: is_missing, is_zero, is_negative, is_nonpositive, "
    "greater_than, less_than, final_inspection_no_workload, inconsistent_across, "
    "all_standard_times_zero_nonfinal), "
    "value (number, only for greater_than/less_than), group_field (column, only "
    "for inconsistent_across), severity (critical|warning), intent (short text). "
    "For final inspection / ENDPRUEFUNG with no workers or time, use operator "
    "final_inspection_no_workload on table routing. "
    "For non-final-inspection operations with all three standard values (VGW01/02/03) "
    "equal to zero, use operator all_standard_times_zero_nonfinal on table routing (no field needed). "
    "Choose field strictly from the provided field list."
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


def _keyword_spec(lowered: str) -> dict[str, Any] | None:  # noqa: C901
    final_inspection = _has(lowered, "final inspection", "endprüfung", "endpruefung", "endprufung")
    employee = _has(lowered, "employee", "worker", "labor", "labour", "anzma")
    time = _has(lowered, "time", "machine time", "standard value", "vgw")
    work_center = _has(lowered, "work center", "work centre", "arbpl", "arbid")
    base_quantity = _has(lowered, "base quantity", "bmsch")
    component_quantity = _has(lowered, "component quantity", "bom quantity", "stpo_menge", "menge")
    # Separate component scrap (AUSCH) from operation scrap (AVOAU) so they route to the right field.
    op_scrap = _has(lowered, "operation scrap", "avoau", "op scrap", "operational scrap")
    comp_scrap = _has(lowered, "scrap", "ausch") and not op_scrap
    scrap = op_scrap or comp_scrap  # generic "scrap" catch-all for legacy paths
    unit = _has(lowered, "unit", "uom", "meins")
    component_number = _has(lowered, "component number", "component material number", "idnrk", "component id")
    op_text = _has(lowered, "operation text", "operation short text", "ltxa1", "operation description")
    zero_or_missing = _mentions_zero(lowered)
    negative = _has(lowered, "negative", "below zero", "less than zero", "< 0")
    inconsistent = _has(lowered, "inconsistent", "inconsistency", "differ", "different across", "varies", "vary", "mismatch", "not consistent")

    # Generic threshold helpers
    _gt = lambda *terms: _has(lowered, *terms)
    gt_100 = _gt("greater than 100", "above 100", "more than 100", "exceeds 100", "> 100")
    gt_50  = _gt("greater than 50",  "above 50",  "more than 50",  "exceeds 50",  "> 50",  "percent is greater")
    gt_25  = _gt("greater than 25",  "above 25",  "more than 25",  "exceeds 25",  "> 25")
    gt_10  = _gt("greater than 10",  "above 10",  "more than 10",  "exceeds 10",  "> 10")
    gt_10000 = _gt("greater than 10000", "above 10000", "more than 10000", "exceeds 10000", "> 10000")
    gt_1000  = _gt("greater than 1000",  "above 1000",  "more than 1000",  "exceeds 1000",  "> 1000")

    # ── Inconsistency across a grouping field ─────────────────────────────────
    if inconsistent:
        if employee and work_center:
            return {"table": "routing", "field": "Number_of_employees_PLPO_ANZMA", "group_field": "Object_ID_PLPO_ARBID", "operator": "inconsistent_across", "severity": "warning"}
        if base_quantity:
            return {"table": "routing", "field": "Base_Quantity_PLPO_BMSCH", "group_field": "Group_PLPO_PLNNR", "operator": "inconsistent_across", "severity": "warning"}

    # ── Routing checks ────────────────────────────────────────────────────────
    # Must be defined before the final_inspection guard below that references it.
    non_final = _has(lowered, "not a final", "not final", "non-final", "non final", "excluding final", "is not a final")

    # Only route to final_inspection_no_workload when the text is ABOUT a final inspection
    # operation — not when it says "excluding final inspection" (non_final=True in that case).
    if final_inspection and not non_final and (employee or time):
        return {"table": "routing", "operator": "final_inspection_no_workload", "severity": "critical"}

    vgw_all_zero = _has(lowered, "all three standard", "all standard value", "vgw01", "vgw02", "vgw03",
                        "standard times zero", "standard values zero")
    if vgw_all_zero and (zero_or_missing or non_final):
        return {"table": "routing", "operator": "all_standard_times_zero_nonfinal", "severity": "warning"}

    # Standard value VGW01 threshold — only when a single VGW field is mentioned
    vgw_single = _has(lowered, "vgw01", "standard value 1", "standard value vgw01", "machine time") and not vgw_all_zero
    if time and (gt_100 or gt_50) and not scrap and not employee:
        val = 100.0 if gt_100 else 50.0
        return {"table": "routing", "field": "Standard_Value_PLPO_VGW01", "operator": "greater_than", "value": val, "severity": "warning"}
    if vgw_single and (gt_100 or gt_50):
        val = 100.0 if gt_100 else 50.0
        return {"table": "routing", "field": "Standard_Value_PLPO_VGW01", "operator": "greater_than", "value": val, "severity": "warning"}

    if work_center and zero_or_missing:
        return {"table": "routing", "field": "Object_ID_PLPO_ARBID", "operator": "is_missing", "severity": "critical"}
    if base_quantity and zero_or_missing:
        return {"table": "routing", "field": "Base_Quantity_PLPO_BMSCH", "operator": "is_nonpositive", "severity": "warning"}

    # Operation text missing
    if op_text and zero_or_missing:
        return {"table": "routing", "field": "Operation_short_text_PLPO_LTXA1", "operator": "is_missing", "severity": "warning"}

    # Employee count checks — most specific first
    if employee and negative:
        return {"table": "routing", "field": "Number_of_employees_PLPO_ANZMA", "operator": "is_negative", "severity": "critical"}
    if employee and gt_10:
        return {"table": "routing", "field": "Number_of_employees_PLPO_ANZMA", "operator": "greater_than", "value": 10.0, "severity": "warning"}
    if employee and zero_or_missing:
        return {"table": "routing", "field": "Number_of_employees_PLPO_ANZMA", "operator": "is_nonpositive", "severity": "warning"}

    # ── BOM checks ────────────────────────────────────────────────────────────
    # Component quantity — threshold checks before zero/negative
    if component_quantity and negative:
        return {"table": "bom", "field": "Component_Quantity_STPO_MENGE", "operator": "is_negative", "severity": "critical"}
    if component_quantity and zero_or_missing:
        return {"table": "bom", "field": "Component_Quantity_STPO_MENGE", "operator": "is_zero", "severity": "critical"}
    if component_quantity and gt_10000:
        return {"table": "bom", "field": "Component_Quantity_STPO_MENGE", "operator": "greater_than", "value": 10000.0, "severity": "warning"}
    if component_quantity and gt_1000:
        return {"table": "bom", "field": "Component_Quantity_STPO_MENGE", "operator": "greater_than", "value": 1000.0, "severity": "warning"}

    # Operation scrap (AVOAU) — must come before generic scrap checks
    if op_scrap:
        if negative:
            return {"table": "bom", "field": "Operation_Scrap_in__STPO_AVOAU", "operator": "is_negative", "severity": "critical"}
        if gt_50:
            return {"table": "bom", "field": "Operation_Scrap_in__STPO_AVOAU", "operator": "greater_than", "value": 50.0, "severity": "warning"}
        if gt_25:
            return {"table": "bom", "field": "Operation_Scrap_in__STPO_AVOAU", "operator": "greater_than", "value": 25.0, "severity": "warning"}
        if zero_or_missing:
            return {"table": "bom", "field": "Operation_Scrap_in__STPO_AVOAU", "operator": "is_zero", "severity": "warning"}

    # Component scrap (AUSCH) — threshold checks ordered most-specific first
    if comp_scrap or (scrap and not op_scrap):
        if negative:
            return {"table": "bom", "field": "Component_Scrap__STPO_AUSCH", "operator": "is_negative", "severity": "critical"}
        if gt_50:
            return {"table": "bom", "field": "Component_Scrap__STPO_AUSCH", "operator": "greater_than", "value": 50.0, "severity": "warning"}
        if gt_25:
            return {"table": "bom", "field": "Component_Scrap__STPO_AUSCH", "operator": "greater_than", "value": 25.0, "severity": "warning"}
        if zero_or_missing:
            return {"table": "bom", "field": "Component_Scrap__STPO_AUSCH", "operator": "is_zero", "severity": "warning"}

    if unit and zero_or_missing:
        return {"table": "bom", "field": "Component_UoM_STPO_MEINS", "operator": "is_missing", "severity": "critical"}

    # Component number (IDNRK) missing
    if component_number and zero_or_missing:
        return {"table": "bom", "field": "Component_STPO_IDNRK", "operator": "is_missing", "severity": "critical"}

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
