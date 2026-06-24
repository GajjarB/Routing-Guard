"""Deterministic rule compiler.

The LLM (or keyword fallback) only proposes a *structured spec* — never SQL.
This compiler turns a validated spec into safe, templated SQL. Every field is
checked against the live catalog, so a hallucinated column is rejected before
any SQL exists. Operators are allowlisted and values are coerced to numbers, so
nothing user- or model-controlled is concatenated raw into a query.

Spec shape (all strings unless noted):
    {
      "table": "routing" | "bom",
      "field": "<exact catalog column>",
      "operator": one of OPERATORS,
      "value": <number>,            # only for threshold operators
      "group_field": "<column>",    # only for "inconsistent_across"
      "severity": "critical" | "warning",
      "intent": "<short human text>"
    }
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Callable


class CompileError(ValueError):
    """Raised when a spec is invalid or references unknown fields."""


# Routing projection: material / routing group / operation / (no component).
_ROUTING_HEAD = (
    "Material_MAPL_MATNR AS material,\n"
    "      Group_PLPO_PLNNR AS routing_group,\n"
    "      Activity_PLPO_VORNR AS operation_number,\n"
    "      NULL AS bom_component"
)
# BOM projection: material / BOM number / (no operation) / component.
_BOM_HEAD = (
    "Material_MAST_MATNR AS material,\n"
    "      Bill_of_Material_STPO_STLNR AS routing_group,\n"
    "      NULL AS operation_number,\n"
    "      Component_STPO_IDNRK AS bom_component"
)
_TABLE_HEADS = {"routing": _ROUTING_HEAD, "bom": _BOM_HEAD}
# Columns each projection depends on; validated so a stripped export fails loudly.
_TABLE_REQUIRED = {
    "routing": ["Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR"],
    "bom": ["Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR", "Component_STPO_IDNRK"],
}

# operator -> (condition builder, default severity, needs_value)
_ConditionBuilder = Callable[[str, float | None], str]

OPERATORS: dict[str, tuple[_ConditionBuilder, str, bool]] = {
    "is_missing": (
        lambda f, v: f"{f} IS NULL OR TRIM(CAST({f} AS VARCHAR)) = ''",
        "critical",
        False,
    ),
    "is_zero": (
        lambda f, v: f"COALESCE(TRY_CAST({f} AS DOUBLE), 0) = 0",
        "warning",
        False,
    ),
    "is_negative": (
        lambda f, v: f"TRY_CAST({f} AS DOUBLE) < 0",
        "critical",
        False,
    ),
    "is_nonpositive": (
        lambda f, v: f"COALESCE(TRY_CAST({f} AS DOUBLE), 0) <= 0",
        "warning",
        False,
    ),
    "greater_than": (
        lambda f, v: f"TRY_CAST({f} AS DOUBLE) > {v}",
        "warning",
        True,
    ),
    "less_than": (
        lambda f, v: f"TRY_CAST({f} AS DOUBLE) < {v}",
        "warning",
        True,
    ),
}

# Special multi-field templates that ignore the generic projection.
SPECIAL_OPERATORS = {"final_inspection_no_workload", "inconsistent_across", "all_standard_times_zero_nonfinal"}

_FINAL_INSPECTION_FIELDS = [
    "Material_MAPL_MATNR",
    "Group_PLPO_PLNNR",
    "Activity_PLPO_VORNR",
    "Operation_short_text_PLPO_LTXA1",
    "Number_of_employees_PLPO_ANZMA",
    "Standard_Value_PLPO_VGW01",
    "Standard_Value_PLPO_VGW02",
    "Standard_Value_PLPO_VGW03",
]


def _slug(text: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", text.upper())
    return "_".join(words[:8]) or "CUSTOM_RULE"


def _digest(spec: dict[str, Any]) -> str:
    # Include the intent so two different ideas that happen to share a spec (or
    # the same first 8 slug words) never collide onto one rule id. Identical text
    # still maps to a stable id, so re-submitting updates that rule (version++).
    intent = str(spec.get("intent") or "").strip().lower()
    key = (
        f"{spec.get('table')}|{spec.get('field')}|{spec.get('operator')}|"
        f"{spec.get('value')}|{spec.get('group_field')}|{intent}"
    )
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:8].upper()


def _check_field(field: str, table: str, catalog: dict[str, list[str]]) -> None:
    columns = set(catalog.get(table, []))
    if field not in columns:
        raise CompileError(
            f"Field '{field}' does not exist in table '{table}'. "
            "The rule was rejected to prevent acting on a non-existent column."
        )


def _check_required(table: str, catalog: dict[str, list[str]]) -> None:
    columns = set(catalog.get(table, []))
    missing = [c for c in _TABLE_REQUIRED.get(table, []) if c not in columns]
    if missing:
        raise CompileError(f"Loaded '{table}' table is missing required columns: {missing}")


def _severity(spec: dict[str, Any], default: str) -> str:
    severity = str(spec.get("severity") or default).strip().lower()
    return severity if severity in {"critical", "warning"} else default


def compile_spec(spec: dict[str, Any], catalog: dict[str, list[str]]) -> dict[str, Any]:
    """Validate a spec against the catalog and emit a safe rule dict."""
    if not isinstance(spec, dict):
        raise CompileError("Spec must be an object.")

    table = str(spec.get("table", "")).strip().lower()
    if table not in _TABLE_HEADS:
        raise CompileError(f"Unknown table '{table}'. Expected one of {sorted(_TABLE_HEADS)}.")
    _check_required(table, catalog)

    operator = str(spec.get("operator", "")).strip()
    intent = str(spec.get("intent") or "business validation").strip()

    if operator == "final_inspection_no_workload":
        return _compile_final_inspection(spec, catalog, intent)
    if operator == "inconsistent_across":
        return _compile_inconsistent(spec, catalog, table, intent)
    if operator == "all_standard_times_zero_nonfinal":
        return _compile_all_std_times_zero_nonfinal(spec, catalog, intent)

    if operator not in OPERATORS:
        raise CompileError(
            f"Unknown operator '{operator}'. Expected one of "
            f"{sorted(set(OPERATORS) | SPECIAL_OPERATORS)}."
        )

    field = str(spec.get("field", "")).strip()
    if not field:
        raise CompileError("Spec is missing 'field'.")
    _check_field(field, table, catalog)

    builder, default_severity, needs_value = OPERATORS[operator]
    value: float | None = None
    if needs_value:
        try:
            value = float(spec.get("value"))
        except (TypeError, ValueError) as exc:
            raise CompileError(f"Operator '{operator}' requires a numeric 'value'.") from exc

    condition = builder(field, value)
    head = _TABLE_HEADS[table]
    sql = (
        f"SELECT\n      {head},\n"
        f"      CAST({field} AS VARCHAR) AS wrong_value,\n"
        f"      '{field}' AS source_field\n"
        f"    FROM {table}\n"
        f"    WHERE {condition}"
    )
    severity = _severity(spec, default_severity)
    return {
        "rule_id": f"NL_{_slug(intent)}_{_digest(spec)}",
        "name": f"NL {intent}"[:80],
        "description": f"Business-authored rule: {intent}",
        "severity": severity,
        "table": table,
        "sql": sql,
        "source_fields": [field],
        "business_impact": f"Rows where {field} fails the '{operator}' check can distort planning, costing, or material demand.",
        "expected_logic": f"{field} should not satisfy condition: {condition}.",
        "recommended_action": "Review the source SAP master data and correct it through governed SAP maintenance.",
        "example_issue": f"A {table} row has {field} matching the '{operator}' condition.",
    }


def _compile_final_inspection(spec: dict[str, Any], catalog: dict[str, list[str]], intent: str) -> dict[str, Any]:
    for field in _FINAL_INSPECTION_FIELDS:
        _check_field(field, "routing", catalog)
    sql = (
        "SELECT\n"
        "      Material_MAPL_MATNR AS material,\n"
        "      Group_PLPO_PLNNR AS routing_group,\n"
        "      Activity_PLPO_VORNR AS operation_number,\n"
        "      NULL AS bom_component,\n"
        "      CONCAT('Employees=', COALESCE(CAST(Number_of_employees_PLPO_ANZMA AS VARCHAR), 'NULL'),\n"
        "             ', VGW01=', COALESCE(CAST(Standard_Value_PLPO_VGW01 AS VARCHAR), 'NULL'),\n"
        "             ', VGW02=', COALESCE(CAST(Standard_Value_PLPO_VGW02 AS VARCHAR), 'NULL'),\n"
        "             ', VGW03=', COALESCE(CAST(Standard_Value_PLPO_VGW03 AS VARCHAR), 'NULL')) AS wrong_value,\n"
        "      'Number_of_employees_PLPO_ANZMA / Standard_Value_PLPO_VGW01-03' AS source_field\n"
        "    FROM routing\n"
        "    WHERE (\n"
        "        UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) LIKE '%ENDPRÜFUNG%'\n"
        "        OR UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) LIKE '%ENDPRUEFUNG%'\n"
        "        OR UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) LIKE '%FINAL INSPECTION%'\n"
        "      )\n"
        "      AND (\n"
        "        COALESCE(TRY_CAST(Number_of_employees_PLPO_ANZMA AS DOUBLE), 0) = 0\n"
        "        OR (\n"
        "          COALESCE(TRY_CAST(Standard_Value_PLPO_VGW01 AS DOUBLE), 0) = 0\n"
        "          AND COALESCE(TRY_CAST(Standard_Value_PLPO_VGW02 AS DOUBLE), 0) = 0\n"
        "          AND COALESCE(TRY_CAST(Standard_Value_PLPO_VGW03 AS DOUBLE), 0) = 0\n"
        "        )\n"
        "      )"
    )
    return {
        "rule_id": f"NL_{_slug(intent)}_{_digest(spec)}",
        "name": "NL final inspection workload check",
        "description": "Business-authored rule for final inspection operations with missing employee count or standard time.",
        "severity": _severity(spec, "critical"),
        "table": "routing",
        "sql": sql,
        "source_fields": _FINAL_INSPECTION_FIELDS,
        "business_impact": "Final inspection without labor or time can understate capacity, cost, and inspection effort.",
        "expected_logic": "Final inspection operations should have positive employees or standard time.",
        "recommended_action": "Review final inspection operation in routing maintenance and maintain employee count or standard values.",
        "example_issue": "ENDPRUEFUNG operation with ANZMA=0 and all standard values at 0.",
    }


def _compile_inconsistent(spec: dict[str, Any], catalog: dict[str, list[str]], table: str, intent: str) -> dict[str, Any]:
    field = str(spec.get("field", "")).strip()
    group_field = str(spec.get("group_field", "")).strip()
    if not field or not group_field:
        raise CompileError("Operator 'inconsistent_across' needs both 'field' and 'group_field'.")
    _check_field(field, table, catalog)
    _check_field(group_field, table, catalog)
    head = _TABLE_HEADS[table]
    sql = (
        "WITH normalized AS (\n"
        f"      SELECT {group_field} AS grp, ROUND(TRY_CAST({field} AS DOUBLE), 4) AS val\n"
        f"      FROM {table}\n"
        f"      WHERE {group_field} IS NOT NULL AND TRY_CAST({field} AS DOUBLE) IS NOT NULL\n"
        "    ),\n"
        "    bad AS (\n"
        "      SELECT grp FROM normalized GROUP BY grp HAVING COUNT(DISTINCT val) > 1\n"
        "    )\n"
        f"    SELECT\n      {head},\n"
        f"      CAST({field} AS VARCHAR) AS wrong_value,\n"
        f"      '{field}' AS source_field\n"
        f"    FROM {table}\n"
        f"    WHERE {group_field} IN (SELECT grp FROM bad)"
    )
    return {
        "rule_id": f"NL_{_slug(intent)}_{_digest(spec)}",
        "name": f"NL {intent}"[:80],
        "description": f"Business-authored rule: {intent}",
        "severity": _severity(spec, "warning"),
        "table": table,
        "sql": sql,
        "source_fields": [field, group_field],
        "business_impact": f"Same {group_field} carrying different {field} values makes planning unreliable.",
        "expected_logic": f"All rows sharing a {group_field} should agree on {field}.",
        "recommended_action": "Reconcile the inconsistent values through governed SAP maintenance.",
        "example_issue": f"One {group_field} appears with two different {field} values.",
    }


_STD_TIMES_ZERO_FIELDS = [
    "Material_MAPL_MATNR",
    "Group_PLPO_PLNNR",
    "Activity_PLPO_VORNR",
    "Operation_short_text_PLPO_LTXA1",
    "Standard_Value_PLPO_VGW01",
    "Standard_Value_PLPO_VGW02",
    "Standard_Value_PLPO_VGW03",
]


def _compile_all_std_times_zero_nonfinal(spec: dict[str, Any], catalog: dict[str, list[str]], intent: str) -> dict[str, Any]:
    for field in _STD_TIMES_ZERO_FIELDS:
        _check_field(field, "routing", catalog)
    sql = (
        "SELECT\n"
        "      Material_MAPL_MATNR AS material,\n"
        "      Group_PLPO_PLNNR AS routing_group,\n"
        "      Activity_PLPO_VORNR AS operation_number,\n"
        "      NULL AS bom_component,\n"
        "      CONCAT('VGW01=', COALESCE(CAST(Standard_Value_PLPO_VGW01 AS VARCHAR), 'NULL'),\n"
        "             ', VGW02=', COALESCE(CAST(Standard_Value_PLPO_VGW02 AS VARCHAR), 'NULL'),\n"
        "             ', VGW03=', COALESCE(CAST(Standard_Value_PLPO_VGW03 AS VARCHAR), 'NULL')) AS wrong_value,\n"
        "      'Standard_Value_PLPO_VGW01 / VGW02 / VGW03' AS source_field\n"
        "    FROM routing\n"
        "    WHERE UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) NOT LIKE '%ENDPRÜFUNG%'\n"
        "      AND UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) NOT LIKE '%ENDPRUEFUNG%'\n"
        "      AND UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) NOT LIKE '%FINAL INSPECTION%'\n"
        "      AND COALESCE(TRY_CAST(Standard_Value_PLPO_VGW01 AS DOUBLE), 0) = 0\n"
        "      AND COALESCE(TRY_CAST(Standard_Value_PLPO_VGW02 AS DOUBLE), 0) = 0\n"
        "      AND COALESCE(TRY_CAST(Standard_Value_PLPO_VGW03 AS DOUBLE), 0) = 0"
    )
    return {
        "rule_id": f"NL_{_slug(intent)}_{_digest(spec)}",
        "name": "NL all standard times zero (non-final inspection)",
        "description": "Business-authored rule: routing operations with all standard times zero, excluding final inspection.",
        "severity": _severity(spec, "warning"),
        "table": "routing",
        "sql": sql,
        "source_fields": _STD_TIMES_ZERO_FIELDS,
        "business_impact": "Operations with zero standard times are invisible to costing and capacity planning.",
        "expected_logic": "Non-final-inspection routing operations should have at least one positive standard value.",
        "recommended_action": "Review routing operations in SAP and maintain standard values for costing.",
        "example_issue": "A routing operation has VGW01=0, VGW02=0, VGW03=0 and is not a final inspection.",
    }
