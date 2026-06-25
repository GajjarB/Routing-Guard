from __future__ import annotations

from typing import Any


def _columns(parsed_schema: dict[str, list[dict[str, Any]]], table: str) -> set[str]:
    return {row["column_name"] for row in parsed_schema.get(table, [])}


def _has(cols: set[str], *names: str) -> bool:
    return all(name in cols for name in names)


def generate_rules(parsed_schema: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    routing_cols = _columns(parsed_schema, "routing")
    bom_cols = _columns(parsed_schema, "bom")
    rules: list[dict[str, Any]] = []

    if _has(routing_cols, "Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR", "Number_of_employees_PLPO_ANZMA"):
        rules.append(
            {
                "rule_id": "AGENT_ROUTING_EMPLOYEE_COUNT_MISSING",
                "name": "Agent routing employee count missing",
                "description": "Detect routing operations where employee count is blank, zero, or negative.",
                "severity": "warning",
                "table": "routing",
                "sql": """
                    SELECT
                      Material_MAPL_MATNR AS material,
                      Group_PLPO_PLNNR AS routing_group,
                      Activity_PLPO_VORNR AS operation_number,
                      NULL AS bom_component,
                      CAST(Number_of_employees_PLPO_ANZMA AS VARCHAR) AS wrong_value,
                      'Number_of_employees_PLPO_ANZMA' AS source_field
                    FROM routing
                    WHERE COALESCE(TRY_CAST(Number_of_employees_PLPO_ANZMA AS DOUBLE), 0) <= 0
                """,
                "source_fields": ["Number_of_employees_PLPO_ANZMA"],
                "business_impact": "Missing labor count can distort capacity, labor costing, and scheduling.",
                "expected_logic": "Routing operations should carry a positive employee count when labor is required.",
                "recommended_action": "Review operation labor setup in CA03/CA02 and maintain a positive ANZMA value where applicable.",
            }
        )

    if _has(routing_cols, "Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR", "Object_ID_PLPO_ARBID"):
        rules.append(
            {
                "rule_id": "AGENT_ROUTING_WORK_CENTER_MISSING",
                "name": "Agent routing work center missing",
                "description": "Detect routing operations without a work center/object ID.",
                "severity": "critical",
                "table": "routing",
                "sql": """
                    SELECT
                      Material_MAPL_MATNR AS material,
                      Group_PLPO_PLNNR AS routing_group,
                      Activity_PLPO_VORNR AS operation_number,
                      NULL AS bom_component,
                      CAST(Object_ID_PLPO_ARBID AS VARCHAR) AS wrong_value,
                      'Object_ID_PLPO_ARBID' AS source_field
                    FROM routing
                    WHERE Object_ID_PLPO_ARBID IS NULL OR TRIM(CAST(Object_ID_PLPO_ARBID AS VARCHAR)) = ''
                """,
                "source_fields": ["Object_ID_PLPO_ARBID"],
                "business_impact": "Missing work center breaks routing ownership, capacity planning, and traceability.",
                "expected_logic": "Every production operation should be assigned to a valid work center/object ID.",
                "recommended_action": "Assign or correct the work center on the routing operation.",
            }
        )

    if _has(routing_cols, "Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR", "Base_Quantity_PLPO_BMSCH"):
        rules.append(
            {
                "rule_id": "AGENT_ROUTING_BASE_QTY_NONPOSITIVE",
                "name": "Agent routing base quantity nonpositive",
                "description": "Detect routing operations with blank, zero, or negative base quantity.",
                "severity": "warning",
                "table": "routing",
                "sql": """
                    SELECT
                      Material_MAPL_MATNR AS material,
                      Group_PLPO_PLNNR AS routing_group,
                      Activity_PLPO_VORNR AS operation_number,
                      NULL AS bom_component,
                      CAST(Base_Quantity_PLPO_BMSCH AS VARCHAR) AS wrong_value,
                      'Base_Quantity_PLPO_BMSCH' AS source_field
                    FROM routing
                    WHERE COALESCE(TRY_CAST(Base_Quantity_PLPO_BMSCH AS DOUBLE), 0) <= 0
                """,
                "source_fields": ["Base_Quantity_PLPO_BMSCH"],
                "business_impact": "Invalid base quantities can scale setup and processing times incorrectly.",
                "expected_logic": "Routing base quantity should be positive.",
                "recommended_action": "Review PLPO base quantity and align it with routing header/material quantity assumptions.",
            }
        )

    if _has(bom_cols, "Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR", "Component_STPO_IDNRK", "Component_Quantity_STPO_MENGE"):
        rules.append(
            {
                "rule_id": "AGENT_BOM_COMPONENT_QTY_MISSING_OR_ZERO",
                "name": "Agent BOM component quantity missing or zero",
                "description": "Detect BOM items with blank or zero component quantity.",
                "severity": "critical",
                "table": "bom",
                "sql": """
                    SELECT
                      Material_MAST_MATNR AS material,
                      Bill_of_Material_STPO_STLNR AS routing_group,
                      NULL AS operation_number,
                      Component_STPO_IDNRK AS bom_component,
                      CAST(Component_Quantity_STPO_MENGE AS VARCHAR) AS wrong_value,
                      'Component_Quantity_STPO_MENGE' AS source_field
                    FROM bom
                    WHERE COALESCE(TRY_CAST(Component_Quantity_STPO_MENGE AS DOUBLE), 0) = 0
                """,
                "source_fields": ["Component_Quantity_STPO_MENGE"],
                "business_impact": "Zero component quantity can omit required material from production demand.",
                "expected_logic": "BOM component quantity should be a non-zero requirement.",
                "recommended_action": "Review CS03/CS02 quantity for the component and maintain required usage.",
            }
        )

    if _has(bom_cols, "Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR", "Component_STPO_IDNRK", "Component_UoM_STPO_MEINS"):
        rules.append(
            {
                "rule_id": "AGENT_BOM_COMPONENT_UOM_MISSING",
                "name": "Agent BOM component UoM missing",
                "description": "Detect BOM components without a unit of measure.",
                "severity": "critical",
                "table": "bom",
                "sql": """
                    SELECT
                      Material_MAST_MATNR AS material,
                      Bill_of_Material_STPO_STLNR AS routing_group,
                      NULL AS operation_number,
                      Component_STPO_IDNRK AS bom_component,
                      CAST(Component_UoM_STPO_MEINS AS VARCHAR) AS wrong_value,
                      'Component_UoM_STPO_MEINS' AS source_field
                    FROM bom
                    WHERE Component_UoM_STPO_MEINS IS NULL OR TRIM(CAST(Component_UoM_STPO_MEINS AS VARCHAR)) = ''
                """,
                "source_fields": ["Component_UoM_STPO_MEINS"],
                "business_impact": "Missing UoM makes component consumption ambiguous.",
                "expected_logic": "Every component quantity should have a unit of measure.",
                "recommended_action": "Maintain a valid component UoM in the BOM item.",
            }
        )

    if _has(bom_cols, "Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR", "Component_STPO_IDNRK", "Component_Scrap__STPO_AUSCH"):
        rules.append(
            {
                "rule_id": "AGENT_BOM_COMPONENT_SCRAP_ZERO",
                "name": "Agent BOM component scrap zero",
                "description": "Detect BOM components with blank or zero component scrap.",
                "severity": "warning",
                "table": "bom",
                "sql": """
                    SELECT
                      Material_MAST_MATNR AS material,
                      Bill_of_Material_STPO_STLNR AS routing_group,
                      NULL AS operation_number,
                      Component_STPO_IDNRK AS bom_component,
                      CAST(Component_Scrap__STPO_AUSCH AS VARCHAR) AS wrong_value,
                      'Component_Scrap__STPO_AUSCH' AS source_field
                    FROM bom
                    WHERE COALESCE(TRY_CAST(Component_Scrap__STPO_AUSCH AS DOUBLE), 0) = 0
                """,
                "source_fields": ["Component_Scrap__STPO_AUSCH"],
                "business_impact": "Missing scrap can understate expected component loss.",
                "expected_logic": "Components with expected production loss should carry maintained scrap.",
                "recommended_action": "Confirm whether zero scrap is intentional; maintain AUSCH when loss is expected.",
            }
        )

    return rules
