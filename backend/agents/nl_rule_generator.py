from __future__ import annotations

import hashlib
import re
from typing import Any


MUTATION_WORDS = {"insert", "update", "delete", "drop", "alter", "create", "truncate", "merge", "modify", "write back"}


def _slug(text: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", text.upper())
    return "_".join(words[:8]) or "CUSTOM_RULE"


def _has_any(text: str, terms: list[str]) -> bool:
    return any(term in text for term in terms)


def generate_rule_from_text(rule_text: str, parsed_schema: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    text = rule_text.strip()
    lowered = text.lower()
    if len(text) < 12:
        raise ValueError("This rule is too vague. Mention routing, BOM, work center, employee count, time, unit, or scrap.")
    if any(word in lowered for word in MUTATION_WORDS):
        raise ValueError("This rule is unsafe because it appears to modify data.")

    routing_cols = {row["column_name"] for row in parsed_schema.get("routing", [])}
    bom_cols = {row["column_name"] for row in parsed_schema.get("bom", [])}
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8].upper()

    final_inspection = _has_any(lowered, ["final inspection", "endprüfung", "endpruefung", "endprufung"])
    employee = _has_any(lowered, ["employee", "worker", "labor", "labour", "anzma"])
    time = _has_any(lowered, ["time", "machine time", "setup time", "standard value", "vgw"])
    work_center = _has_any(lowered, ["work center", "work centre", "arbpl", "arbid"])
    base_quantity = _has_any(lowered, ["base quantity", "bmsch"])
    component_quantity = _has_any(lowered, ["component quantity", "bom quantity", "stpo_menge", "menge"])
    scrap = _has_any(lowered, ["scrap", "ausch", "avoau"])
    unit = _has_any(lowered, ["unit", "uom", "meins"])
    zero_or_missing = _has_any(lowered, ["zero", "0", "missing", "blank", "empty", "null"])
    negative = _has_any(lowered, ["negative", "below zero", "< 0"])

    if "setup time" in lowered and not final_inspection:
        raise ValueError("I could not find a matching SAP field for setup time. Mention final inspection time or a known standard value field.")

    if final_inspection and (employee or time):
        required = [
            "Material_MAPL_MATNR",
            "Group_PLPO_PLNNR",
            "Activity_PLPO_VORNR",
            "Operation_short_text_PLPO_LTXA1",
            "Number_of_employees_PLPO_ANZMA",
            "Standard_Value_PLPO_VGW01",
            "Standard_Value_PLPO_VGW02",
            "Standard_Value_PLPO_VGW03",
        ]
        _require(required, routing_cols)
        return {
            "rule_id": f"NL_{_slug(text)}_{digest}",
            "name": "NL final inspection workload check",
            "description": "Business-authored rule for final inspection operations with missing employee count or standard time.",
            "severity": "critical",
            "table": "routing",
            "sql": """
                SELECT
                  Material_MAPL_MATNR AS material,
                  Group_PLPO_PLNNR AS routing_group,
                  Activity_PLPO_VORNR AS operation_number,
                  NULL AS bom_component,
                  CONCAT('Employees=', COALESCE(CAST(Number_of_employees_PLPO_ANZMA AS VARCHAR), 'NULL'),
                         ', VGW01=', COALESCE(CAST(Standard_Value_PLPO_VGW01 AS VARCHAR), 'NULL'),
                         ', VGW02=', COALESCE(CAST(Standard_Value_PLPO_VGW02 AS VARCHAR), 'NULL'),
                         ', VGW03=', COALESCE(CAST(Standard_Value_PLPO_VGW03 AS VARCHAR), 'NULL')) AS wrong_value,
                  'Number_of_employees_PLPO_ANZMA / Standard_Value_PLPO_VGW01 / Standard_Value_PLPO_VGW02 / Standard_Value_PLPO_VGW03' AS source_field
                FROM routing
                WHERE (
                    UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) LIKE '%ENDPRÜFUNG%'
                    OR UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) LIKE '%ENDPRUEFUNG%'
                    OR UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) LIKE '%FINAL INSPECTION%'
                  )
                  AND (
                    COALESCE(TRY_CAST(Number_of_employees_PLPO_ANZMA AS DOUBLE), 0) = 0
                    OR (
                      COALESCE(TRY_CAST(Standard_Value_PLPO_VGW01 AS DOUBLE), 0) = 0
                      AND COALESCE(TRY_CAST(Standard_Value_PLPO_VGW02 AS DOUBLE), 0) = 0
                      AND COALESCE(TRY_CAST(Standard_Value_PLPO_VGW03 AS DOUBLE), 0) = 0
                    )
                  )
            """,
            "source_fields": required,
            "business_impact": "Final inspection without labor or time can understate capacity, cost, and inspection effort.",
            "expected_logic": "Final inspection operations should have positive employees or standard time.",
            "recommended_action": "Review final inspection operation in routing maintenance and maintain employee count or standard values.",
        }

    if work_center and zero_or_missing:
        required = ["Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR", "Object_ID_PLPO_ARBID"]
        _require(required, routing_cols)
        return _simple_rule(
            text,
            digest,
            "routing",
            "NL work center missing",
            "critical",
            "Object_ID_PLPO_ARBID",
            "Object_ID_PLPO_ARBID IS NULL OR TRIM(CAST(Object_ID_PLPO_ARBID AS VARCHAR)) = ''",
            "Routing operations should have assigned work centers.",
            "Missing work center can break capacity planning and shop-floor ownership.",
            "Assign a valid work center/object ID to the routing operation.",
        )

    if base_quantity and zero_or_missing:
        required = ["Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR", "Base_Quantity_PLPO_BMSCH"]
        _require(required, routing_cols)
        return _simple_rule(
            text,
            digest,
            "routing",
            "NL routing base quantity nonpositive",
            "warning",
            "Base_Quantity_PLPO_BMSCH",
            "COALESCE(TRY_CAST(Base_Quantity_PLPO_BMSCH AS DOUBLE), 0) <= 0",
            "Routing base quantity should be positive.",
            "Invalid base quantity can mis-scale operation times and costs.",
            "Review PLPO base quantity and correct in routing maintenance.",
        )

    if component_quantity and (negative or zero_or_missing):
        required = ["Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR", "Component_STPO_IDNRK", "Component_Quantity_STPO_MENGE"]
        _require(required, bom_cols)
        condition = "TRY_CAST(Component_Quantity_STPO_MENGE AS DOUBLE) < 0" if negative else "COALESCE(TRY_CAST(Component_Quantity_STPO_MENGE AS DOUBLE), 0) = 0"
        return _bom_rule(
            text,
            digest,
            "NL BOM component quantity check",
            "critical",
            "Component_Quantity_STPO_MENGE",
            condition,
            "BOM component quantity should match material requirement and must not be invalid.",
            "Invalid component quantity can omit, invert, or distort material demand.",
            "Review CS03/CS02 component quantity and maintain correct usage.",
        )

    if scrap and zero_or_missing:
        required = ["Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR", "Component_STPO_IDNRK", "Component_Scrap__STPO_AUSCH"]
        _require(required, bom_cols)
        return _bom_rule(
            text,
            digest,
            "NL BOM scrap missing",
            "warning",
            "Component_Scrap__STPO_AUSCH",
            "COALESCE(TRY_CAST(Component_Scrap__STPO_AUSCH AS DOUBLE), 0) = 0",
            "Components with expected production loss should carry scrap.",
            "Missing scrap can understate material demand.",
            "Confirm whether zero scrap is intentional; maintain scrap where expected.",
        )

    if unit and zero_or_missing:
        required = ["Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR", "Component_STPO_IDNRK", "Component_UoM_STPO_MEINS"]
        _require(required, bom_cols)
        return _bom_rule(
            text,
            digest,
            "NL BOM component unit missing",
            "critical",
            "Component_UoM_STPO_MEINS",
            "Component_UoM_STPO_MEINS IS NULL OR TRIM(CAST(Component_UoM_STPO_MEINS AS VARCHAR)) = ''",
            "BOM component quantity should have a unit of measure.",
            "Missing UoM makes component consumption ambiguous.",
            "Maintain a valid component unit of measure.",
        )

    raise ValueError("This rule is too vague. Mention routing, BOM, work center, employee count, time, unit, or scrap.")


def _require(required: list[str], available: set[str]) -> None:
    missing = [name for name in required if name not in available]
    if missing:
        raise ValueError(f"Required fields are missing from loaded schema: {missing}")


def _simple_rule(
    text: str,
    digest: str,
    table: str,
    name: str,
    severity: str,
    source_field: str,
    condition: str,
    expected_logic: str,
    business_impact: str,
    recommended_action: str,
) -> dict[str, Any]:
    return {
        "rule_id": f"NL_{_slug(text)}_{digest}",
        "name": name,
        "description": f"Business-authored rule: {text}",
        "severity": severity,
        "table": table,
        "sql": f"""
            SELECT
              Material_MAPL_MATNR AS material,
              Group_PLPO_PLNNR AS routing_group,
              Activity_PLPO_VORNR AS operation_number,
              NULL AS bom_component,
              CAST({source_field} AS VARCHAR) AS wrong_value,
              '{source_field}' AS source_field
            FROM routing
            WHERE {condition}
        """,
        "source_fields": [source_field],
        "business_impact": business_impact,
        "expected_logic": expected_logic,
        "recommended_action": recommended_action,
    }


def _bom_rule(
    text: str,
    digest: str,
    name: str,
    severity: str,
    source_field: str,
    condition: str,
    expected_logic: str,
    business_impact: str,
    recommended_action: str,
) -> dict[str, Any]:
    return {
        "rule_id": f"NL_{_slug(text)}_{digest}",
        "name": name,
        "description": f"Business-authored rule: {text}",
        "severity": severity,
        "table": "bom",
        "sql": f"""
            SELECT
              Material_MAST_MATNR AS material,
              Bill_of_Material_STPO_STLNR AS routing_group,
              NULL AS operation_number,
              Component_STPO_IDNRK AS bom_component,
              CAST({source_field} AS VARCHAR) AS wrong_value,
              '{source_field}' AS source_field
            FROM bom
            WHERE {condition}
        """,
        "source_fields": [source_field],
        "business_impact": business_impact,
        "expected_logic": expected_logic,
        "recommended_action": recommended_action,
    }
