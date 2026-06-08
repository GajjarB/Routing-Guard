from __future__ import annotations

import logging
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import sqlglot
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlglot import exp

from backend.agents.nl_rule_generator import generate_rule_from_text
from backend.agents.rule_generator import generate_rules
from backend.agents.rule_quality import check_rules

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
DB_PATH = ROOT / "validation.duckdb"
REPORT_PATH = ROOT / "example_report.json"
TABLES = {"routing", "bom"}
SAP_TABLE_AREAS = {
    "MAPL": "Routing assignment",
    "PLKO": "Routing header",
    "PLAS": "Routing sequence",
    "PLPO": "Routing operation",
    "CRHD": "Work center",
    "PLMK": "Inspection characteristic",
    "MAST": "BOM assignment",
    "STKO": "BOM header",
    "STAS": "BOM selection",
    "STPO": "BOM item",
}
BLOCKED_SQL = {"Insert", "Update", "Delete", "Drop", "Alter", "Create", "Truncate", "Merge"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("wieland-agent")

app = FastAPI(title="Wieland Data Validation Agent", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class Rule(BaseModel):
    id: str
    name: str
    severity: str
    active: bool = True
    table: str
    explanation: str
    sql: str
    columns: list[str]
    generated: bool = False
    version: int = 1
    created_by: str = "system_agent"
    source_fields: list[str] = Field(default_factory=list)
    business_impact: str = ""
    expected_logic: str = ""
    recommended_action: str = ""


class NaturalLanguageRuleRequest(BaseModel):
    rule_text: str


last_report: dict[str, Any] = {
    "generated_at": None,
    "summary": {"total": 0, "critical": 0, "warning": 0},
    "issues": [],
    "groups": {},
}


RULES = [
    Rule(
        id="ENDPRUEFUNG_ZERO_WORKLOAD",
        name="ENDPRUEFUNG zero workload",
        severity="critical",
        table="routing",
        explanation="Final inspection operations need labor or standard time. Zero or blank values can understate capacity and costing.",
        columns=[
            "Material_MAPL_MATNR",
            "Group_PLPO_PLNNR",
            "Activity_PLPO_VORNR",
            "Operation_short_text_PLPO_LTXA1",
            "Number_of_employees_PLPO_ANZMA",
            "Standard_Value_PLPO_VGW01",
            "Standard_Value_PLPO_VGW02",
            "Standard_Value_PLPO_VGW03",
        ],
        sql="""
            SELECT
              Material_MAPL_MATNR AS material,
              Group_PLPO_PLNNR AS routing_or_bom,
              Activity_PLPO_VORNR AS operation_or_component,
              Operation_short_text_PLPO_LTXA1 AS context_text,
              'Number_of_employees_PLPO_ANZMA / Standard_Value_PLPO_VGW01-03' AS source_field,
              CONCAT('Employees=', COALESCE(CAST(Number_of_employees_PLPO_ANZMA AS VARCHAR), 'NULL'),
                     ', VGW01=', COALESCE(CAST(Standard_Value_PLPO_VGW01 AS VARCHAR), 'NULL'),
                     ', VGW02=', COALESCE(CAST(Standard_Value_PLPO_VGW02 AS VARCHAR), 'NULL'),
                     ', VGW03=', COALESCE(CAST(Standard_Value_PLPO_VGW03 AS VARCHAR), 'NULL')) AS wrong_value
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
    ),
    Rule(
        id="EMPLOYEE_COUNT_INCONSISTENCY",
        name="Employee count inconsistency",
        severity="warning",
        table="routing",
        explanation="Same work center/object ID has different employee counts across routing versions or groups.",
        columns=[
            "Object_ID_PLPO_ARBID",
            "Number_of_employees_PLPO_ANZMA",
            "Routing_Version_PLPO_VERSN",
            "Group_PLPO_PLNNR",
            "Activity_PLPO_VORNR",
        ],
        sql="""
            WITH normalized AS (
              SELECT
                Object_ID_PLPO_ARBID,
                ROUND(TRY_CAST(Number_of_employees_PLPO_ANZMA AS DOUBLE), 2) AS employee_count
              FROM routing
              WHERE Object_ID_PLPO_ARBID IS NOT NULL
                AND TRY_CAST(Number_of_employees_PLPO_ANZMA AS DOUBLE) IS NOT NULL
            ),
            bad AS (
              SELECT Object_ID_PLPO_ARBID
              FROM normalized
              GROUP BY Object_ID_PLPO_ARBID
              HAVING COUNT(DISTINCT employee_count) > 1
            )
            SELECT
              Material_MAPL_MATNR AS material,
              Group_PLPO_PLNNR AS routing_or_bom,
              Activity_PLPO_VORNR AS operation_or_component,
              Object_ID_PLPO_ARBID AS context_text,
              'Number_of_employees_PLPO_ANZMA' AS source_field,
              CAST(Number_of_employees_PLPO_ANZMA AS VARCHAR) AS wrong_value
            FROM routing
            WHERE Object_ID_PLPO_ARBID IN (SELECT Object_ID_PLPO_ARBID FROM bad)
        """,
    ),
    Rule(
        id="BASE_QUANTITY_INCONSISTENCY",
        name="Base quantity inconsistency",
        severity="warning",
        table="routing",
        explanation="Same material/routing group mixes base quantities such as 1 and 1000, often causing wrong activity scaling.",
        columns=["Material_MAPL_MATNR", "Base_Quantity_PLPO_BMSCH", "Base_Quantity_PLKO_BMSCH", "Group_PLPO_PLNNR"],
        sql="""
            WITH q AS (
              SELECT
                Material_MAPL_MATNR,
                Group_PLPO_PLNNR,
                COALESCE(TRY_CAST(Base_Quantity_PLPO_BMSCH AS DOUBLE), TRY_CAST(Base_Quantity_PLKO_BMSCH AS DOUBLE)) AS base_qty
              FROM routing
              WHERE Material_MAPL_MATNR IS NOT NULL AND Group_PLPO_PLNNR IS NOT NULL
            ),
            bad AS (
              SELECT Material_MAPL_MATNR, Group_PLPO_PLNNR
              FROM q
              WHERE base_qty IS NOT NULL
              GROUP BY Material_MAPL_MATNR, Group_PLPO_PLNNR
              HAVING MIN(base_qty) <= 1 AND MAX(base_qty) >= 1000
            )
            SELECT
              r.Material_MAPL_MATNR AS material,
              r.Group_PLPO_PLNNR AS routing_or_bom,
              r.Activity_PLPO_VORNR AS operation_or_component,
              'Routing base quantity' AS context_text,
              'Base_Quantity_PLPO_BMSCH / Base_Quantity_PLKO_BMSCH' AS source_field,
              CONCAT('PLPO=', COALESCE(CAST(r.Base_Quantity_PLPO_BMSCH AS VARCHAR), 'NULL'),
                     ', PLKO=', COALESCE(CAST(r.Base_Quantity_PLKO_BMSCH AS VARCHAR), 'NULL')) AS wrong_value
            FROM routing r
            JOIN bad b USING (Material_MAPL_MATNR, Group_PLPO_PLNNR)
        """,
    ),
    Rule(
        id="BOM_NEGATIVE_COMPONENT_QTY",
        name="BOM negative component quantity",
        severity="critical",
        table="bom",
        explanation="Negative component quantities can invert material requirements.",
        columns=["Material_MAST_MATNR", "Component_STPO_IDNRK", "Component_Quantity_STPO_MENGE", "Component_UoM_STPO_MEINS"],
        sql="""
            SELECT
              Material_MAST_MATNR AS material,
              Bill_of_Material_STPO_STLNR AS routing_or_bom,
              Component_STPO_IDNRK AS operation_or_component,
              Component_UoM_STPO_MEINS AS context_text,
              'Component_Quantity_STPO_MENGE' AS source_field,
              CAST(Component_Quantity_STPO_MENGE AS VARCHAR) AS wrong_value
            FROM bom
            WHERE TRY_CAST(Component_Quantity_STPO_MENGE AS DOUBLE) < 0
        """,
    ),
    Rule(
        id="BOM_MISSING_SCRAP",
        name="BOM missing scrap",
        severity="warning",
        table="bom",
        explanation="Blank or zero scrap values may miss expected component loss in production.",
        columns=["Component_Scrap__STPO_AUSCH", "Operation_Scrap_in__STPO_AVOAU", "Component_STPO_IDNRK"],
        sql="""
            SELECT
              Material_MAST_MATNR AS material,
              Bill_of_Material_STPO_STLNR AS routing_or_bom,
              Component_STPO_IDNRK AS operation_or_component,
              'BOM component scrap' AS context_text,
              'Component_Scrap__STPO_AUSCH / Operation_Scrap_in__STPO_AVOAU' AS source_field,
              CONCAT('Component scrap=', COALESCE(CAST(Component_Scrap__STPO_AUSCH AS VARCHAR), 'NULL'),
                     ', Operation scrap=', COALESCE(CAST(Operation_Scrap_in__STPO_AVOAU AS VARCHAR), 'NULL')) AS wrong_value
            FROM bom
            WHERE COALESCE(TRY_CAST(Component_Scrap__STPO_AUSCH AS DOUBLE), 0) = 0
              AND COALESCE(TRY_CAST(Operation_Scrap_in__STPO_AVOAU AS DOUBLE), 0) = 0
        """,
    ),
]


def con() -> duckdb.DuckDBPyConnection:
    return duckdb.connect(str(DB_PATH))


def normalize_col(col: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", str(col).strip())


def parse_column(column_name: str) -> dict[str, str]:
    parts = column_name.rsplit("_", 2)
    if len(parts) == 3 and parts[1].isupper():
        description, sap_table, sap_field = parts
    else:
        description, sap_table, sap_field = column_name, "UNKNOWN", "UNKNOWN"
    return {
        "column_name": column_name,
        "description": description.replace("_", " ").strip(),
        "sap_table": sap_table,
        "sap_field": sap_field,
        "inferred_area": SAP_TABLE_AREAS.get(sap_table, "Other"),
    }


def existing_columns(table: str) -> set[str]:
    with con() as db:
        try:
            rows = db.execute(f"DESCRIBE {table}").fetchall()
        except duckdb.CatalogException:
            return set()
    return {r[0] for r in rows}


def all_known_columns() -> set[str]:
    cols: set[str] = set()
    for table in TABLES:
        cols.update(existing_columns(table))
    return cols


def parsed_schema() -> dict[str, Any]:
    out = {}
    for table in TABLES:
        cols = sorted(existing_columns(table))
        out[table] = [parse_column(c) for c in cols]
    return out


def generated_rule_to_rule(raw: dict[str, Any]) -> Rule:
    source_fields = raw.get("source_fields", [])
    return Rule(
        id=raw["rule_id"],
        name=raw["name"],
        severity=raw["severity"],
        active=True,
        table=raw["table"],
        explanation=raw["description"],
        sql=raw["sql"],
        columns=source_fields,
        generated=True,
        source_fields=source_fields,
        business_impact=raw.get("business_impact", ""),
        expected_logic=raw.get("expected_logic", ""),
        recommended_action=raw.get("recommended_action", ""),
    )


def nl_rule_to_rule(row: dict[str, Any]) -> Rule:
    source_fields = json.loads(row.get("source_fields") or "[]")
    return Rule(
        id=row["rule_id"],
        name=row["rule_name"],
        severity=row.get("severity") or "warning",
        active=row.get("status") == "active",
        table=row["table_name"],
        explanation=row["explanation"],
        sql=row["sql"],
        columns=source_fields,
        generated=True,
        version=int(row.get("version") or 1),
        created_by="nl_rule_agent",
        source_fields=source_fields,
        business_impact=row.get("business_impact") or row["explanation"],
        expected_logic=row.get("expected_logic") or "",
        recommended_action=row.get("recommended_action") or "Review source SAP master data through governed SAP maintenance.",
    )


def load_nl_rules() -> list[Rule]:
    ensure_governance_table()
    with con() as db:
        cursor = db.execute(
            """
            SELECT rule_id, rule_name, severity, status, table_name, explanation, sql, source_fields,
                   version, business_impact, expected_logic, recommended_action
            FROM governance
            WHERE created_by = 'nl_rule_agent'
            """
        )
        names = [desc[0] for desc in cursor.description]
        rows = [dict(zip(names, values)) for values in cursor.fetchall()]
    return [nl_rule_to_rule(row) for row in rows]


def get_all_rules() -> list[Rule]:
    generated = [generated_rule_to_rule(rule) for rule in generate_rules(parsed_schema())]
    return RULES + generated + load_nl_rules()


def governance_columns() -> str:
    return """
        rule_id VARCHAR,
        rule_name VARCHAR,
        created_by VARCHAR,
        created_at TIMESTAMP,
        version INTEGER,
        sql VARCHAR,
        explanation VARCHAR,
        source_fields VARCHAR,
        status VARCHAR,
        generated BOOLEAN,
        last_run_at TIMESTAMP,
        last_issue_count INTEGER,
        table_name VARCHAR,
        severity VARCHAR,
        business_impact VARCHAR,
        expected_logic VARCHAR,
        recommended_action VARCHAR
    """


def ensure_governance_table() -> None:
    with con() as db:
        db.execute(f"CREATE TABLE IF NOT EXISTS governance ({governance_columns()})")
        existing = {row[0] for row in db.execute("DESCRIBE governance").fetchall()}
        migrations = {
            "table_name": "VARCHAR",
            "severity": "VARCHAR",
            "business_impact": "VARCHAR",
            "expected_logic": "VARCHAR",
            "recommended_action": "VARCHAR",
        }
        for name, dtype in migrations.items():
            if name not in existing:
                db.execute(f"ALTER TABLE governance ADD COLUMN {name} {dtype}")


def sync_governance(rules: list[Rule] | None = None) -> None:
    ensure_governance_table()
    rules = rules or get_all_rules()
    now = datetime.now(timezone.utc)
    with con() as db:
        for rule in rules:
            existing = db.execute("SELECT created_at, last_run_at, last_issue_count FROM governance WHERE rule_id = ?", [rule.id]).fetchone()
            created_at = existing[0] if existing else now
            last_run_at = existing[1] if existing else None
            last_issue_count = existing[2] if existing and existing[2] is not None else 0
            db.execute("DELETE FROM governance WHERE rule_id = ?", [rule.id])
            db.execute(
                """
                INSERT INTO governance (
                    rule_id, rule_name, created_by, created_at, version, sql, explanation,
                    source_fields, status, generated, last_run_at, last_issue_count,
                    table_name, severity, business_impact, expected_logic, recommended_action
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    rule.id,
                    rule.name,
                    rule.created_by,
                    created_at,
                    rule.version,
                    rule.sql,
                    rule.explanation,
                    json.dumps(rule.source_fields or rule.columns),
                    "active" if rule.active else "inactive",
                    rule.generated,
                    last_run_at,
                    last_issue_count,
                    rule.table,
                    rule.severity,
                    rule.business_impact or rule.explanation,
                    rule.expected_logic,
                    rule.recommended_action,
                ],
            )


def save_rule_to_governance(rule: Rule) -> None:
    ensure_governance_table()
    with con() as db:
        db.execute("DELETE FROM governance WHERE rule_id = ?", [rule.id])
        db.execute(
            """
            INSERT INTO governance (
                rule_id, rule_name, created_by, created_at, version, sql, explanation,
                source_fields, status, generated, last_run_at, last_issue_count,
                table_name, severity, business_impact, expected_logic, recommended_action
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                rule.id,
                rule.name,
                rule.created_by,
                datetime.now(timezone.utc),
                rule.version,
                rule.sql,
                rule.explanation,
                json.dumps(rule.source_fields or rule.columns),
                "active" if rule.active else "inactive",
                rule.generated,
                None,
                0,
                rule.table,
                rule.severity,
                rule.business_impact or rule.explanation,
                rule.expected_logic,
                rule.recommended_action,
            ],
        )


def update_governance_run(rule: Rule, issue_count: int) -> None:
    ensure_governance_table()
    with con() as db:
        db.execute(
            "UPDATE governance SET last_run_at = ?, last_issue_count = ? WHERE rule_id = ?",
            [datetime.now(timezone.utc), issue_count, rule.id],
        )


def validate_sql(sql: str, table: str, rule_columns: list[str]) -> str:
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.ParseError as exc:
        raise HTTPException(status_code=400, detail=f"SQL parse failed: {exc}") from exc
    if not isinstance(tree, exp.Select) and tree.find(exp.Select) is None:
        raise HTTPException(status_code=400, detail="Only SELECT queries are allowed")
    blocked_classes = tuple(cls for name in BLOCKED_SQL if (cls := getattr(exp, name, None)))
    if blocked_classes and tree.find(*blocked_classes):
        raise HTTPException(status_code=400, detail="Mutation or DDL SQL is blocked")
    cte_names = {cte.alias for cte in tree.find_all(exp.CTE) if cte.alias}
    referenced_tables = {t.name for t in tree.find_all(exp.Table)}
    unknown_tables = referenced_tables - TABLES - cte_names
    if unknown_tables:
        raise HTTPException(status_code=400, detail=f"Unknown tables: {sorted(unknown_tables)}")
    if table not in referenced_tables:
        raise HTTPException(status_code=400, detail=f"Rule must read from {table}")
    table_cols = existing_columns(table)
    missing = [c for c in rule_columns if c not in table_cols]
    if missing:
        raise HTTPException(status_code=400, detail=f"Missing required columns for {table}: {missing}")
    unknown_cols = []
    known_cols = all_known_columns()
    aliases = {a.alias for a in tree.find_all(exp.Alias) if a.alias}
    for col in tree.find_all(exp.Column):
        name = col.name
        if name not in known_cols and name not in aliases:
            unknown_cols.append(name)
    if unknown_cols:
        raise HTTPException(status_code=400, detail=f"Unknown columns: {sorted(set(unknown_cols))}")
    if not tree.args.get("limit"):
        sql = f"SELECT * FROM ({sql}) AS safe_preview LIMIT 500"
    return sql


def load_excel(path: Path, table: str) -> dict[str, Any]:
    df = pd.read_excel(path, sheet_name=0)
    df.columns = [normalize_col(c) for c in df.columns]
    with con() as db:
        db.execute(f"DROP TABLE IF EXISTS {table}")
        db.register("incoming_df", df)
        db.execute(f"CREATE TABLE {table} AS SELECT * FROM incoming_df")
    log.info("loaded table=%s rows=%s columns=%s path=%s", table, len(df), len(df.columns), path)
    return {"table": table, "rows": len(df), "columns": len(df.columns), "file": path.name}


def auto_load_data() -> None:
    DATA_DIR.mkdir(exist_ok=True)
    routing = DATA_DIR / "Michael_Ruhland_CA03.xlsx"
    bom = DATA_DIR / "Michael_Ruhland_CS03.xlsx"
    if routing.exists() and not existing_columns("routing"):
        load_excel(routing, "routing")
    if bom.exists() and not existing_columns("bom"):
        load_excel(bom, "bom")


def run_rule(rule: Rule) -> dict[str, Any]:
    safe_sql = validate_sql(rule.sql, rule.table, rule.columns)
    with con() as db:
        cursor = db.execute(safe_sql)
        names = [desc[0] for desc in cursor.description]
        rows = []
        for values in cursor.fetchall():
            row = {}
            for name, value in zip(names, values):
                row[name] = "" if value is None else value
            rows.append(row)
    issues = []
    for row in rows:
        source = str(row.get("source_field", ""))
        sap_table = "UNKNOWN"
        sap_field = "UNKNOWN"
        for token in re.split(r"\s*/\s*|\s+", source):
            parsed = parse_column(token)
            if parsed["sap_table"] != "UNKNOWN":
                sap_table, sap_field = parsed["sap_table"], parsed["sap_field"]
                break
        issues.append(
            {
                "rule_id": rule.id,
                "rule_name": rule.name,
                "severity": rule.severity,
                "material": row.get("material", ""),
                "material_number": row.get("material", ""),
                "routing_or_bom": row.get("routing_or_bom", row.get("routing_group", "")),
                "routing_group": row.get("routing_group", row.get("routing_or_bom", "")),
                "operation_or_component": row.get("operation_or_component", row.get("operation_number", row.get("bom_component", ""))),
                "operation_number": row.get("operation_number", row.get("operation_or_component", "")),
                "bom_component": row.get("bom_component", row.get("operation_or_component", "")),
                "wrong_value": row.get("wrong_value", ""),
                "expected_logic": rule.expected_logic or "Value should satisfy rule SQL filter and SAP business expectation.",
                "source_sap_table": sap_table,
                "source_sap_field": sap_field,
                "business_explanation": rule.business_impact or rule.explanation,
                "recommended_action": rule.recommended_action or "Review source SAP master data and correct through governed SAP maintenance.",
                "context_text": row.get("context_text", ""),
                "raw": row,
            }
        )
    update_governance_run(rule, len(issues))
    return {"rule": rule.model_dump(), "count": len(issues), "issues": issues}


def preview_rule(rule: Rule, limit: int = 10) -> list[dict[str, Any]]:
    validate_sql(rule.sql, rule.table, rule.columns)
    preview_sql = f"SELECT * FROM ({rule.sql}) AS nl_preview LIMIT {limit}"
    with con() as db:
        cursor = db.execute(preview_sql)
        names = [desc[0] for desc in cursor.description]
        return [dict(zip(names, ["" if value is None else value for value in values])) for values in cursor.fetchall()]


def build_report(results: list[dict[str, Any]]) -> dict[str, Any]:
    issues = [issue for result in results for issue in result["issues"]]
    groups: dict[str, list[dict[str, Any]]] = {}
    for issue in issues:
        groups.setdefault(issue["rule_id"], []).append(issue)
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "total": len(issues),
            "critical": sum(1 for i in issues if i["severity"] == "critical"),
            "warning": sum(1 for i in issues if i["severity"] == "warning"),
        },
        "issues": issues,
        "groups": groups,
    }
    REPORT_PATH.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    return report


@app.on_event("startup")
def startup() -> None:
    auto_load_data()
    sync_governance()


@app.post("/upload")
async def upload(routing: UploadFile | None = File(None), bom: UploadFile | None = File(None)) -> dict[str, Any]:
    DATA_DIR.mkdir(exist_ok=True)
    loaded = []
    for upload_file, table in [(routing, "routing"), (bom, "bom")]:
        if not upload_file:
            continue
        suffix = Path(upload_file.filename or "").suffix.lower()
        if suffix not in {".xlsx", ".xls"}:
            raise HTTPException(status_code=400, detail=f"{table} must be Excel")
        dest = DATA_DIR / f"{table}{suffix}"
        dest.write_bytes(await upload_file.read())
        loaded.append(load_excel(dest, table))
    if not loaded:
        for path, table in [(DATA_DIR / "Michael_Ruhland_CA03.xlsx", "routing"), (DATA_DIR / "Michael_Ruhland_CS03.xlsx", "bom")]:
            if path.exists():
                loaded.append(load_excel(path, table))
    return {"loaded": loaded}


@app.get("/schema")
def schema() -> dict[str, Any]:
    return parsed_schema()


@app.get("/rules")
def rules() -> list[dict[str, Any]]:
    return [r.model_dump() for r in get_all_rules()]


@app.post("/generate-rule-from-text")
def generate_rule_from_text_endpoint(request: NaturalLanguageRuleRequest) -> dict[str, Any]:
    try:
        raw = generate_rule_from_text(request.rule_text, parsed_schema())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rule = Rule(
        id=raw["rule_id"],
        name=raw["name"],
        severity=raw["severity"],
        active=True,
        table=raw["table"],
        explanation=raw["description"],
        sql=raw["sql"],
        columns=raw["source_fields"],
        generated=True,
        version=1,
        created_by="nl_rule_agent",
        source_fields=raw["source_fields"],
        business_impact=raw["business_impact"],
        expected_logic=raw["expected_logic"],
        recommended_action=raw["recommended_action"],
    )

    validate_sql(rule.sql, rule.table, rule.columns)
    quality = check_rules([rule.model_dump()], all_known_columns())
    blocking = [
        warning
        for warning in quality["warnings"]
        if warning["type"] in {"duplicate_rule_id", "duplicate_sql", "missing_source_fields", "missing_business_explanation", "invalid_sql", "unknown_columns", "weak_filter"}
    ]
    if blocking:
        raise HTTPException(status_code=400, detail={"message": "Generated rule failed quality checks.", "quality_warnings": blocking})

    save_rule_to_governance(rule)
    preview_rows = preview_rule(rule, 10)
    sync_governance(get_all_rules())
    return {
        "rule_id": rule.id,
        "name": rule.name,
        "description": rule.explanation,
        "sql": rule.sql,
        "severity": rule.severity,
        "source_fields": rule.source_fields,
        "business_impact": rule.business_impact,
        "quality_warnings": quality["warnings"],
        "preview_rows": preview_rows,
        "saved": True,
    }


@app.post("/run-rule/{rule_id}")
def run_one(rule_id: str) -> dict[str, Any]:
    sync_governance()
    rule = next((r for r in get_all_rules() if r.id == rule_id), None)
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    return run_rule(rule)


@app.post("/run-all")
def run_all() -> dict[str, Any]:
    sync_governance()
    active = [r for r in get_all_rules() if r.active]
    results = [run_rule(rule) for rule in active]
    global last_report
    last_report = build_report(results)
    return last_report


@app.get("/governance")
def governance() -> dict[str, Any]:
    rules = get_all_rules()
    sync_governance(rules)
    quality = check_rules([rule.model_dump() for rule in rules], all_known_columns())
    with con() as db:
        cursor = db.execute("SELECT * FROM governance ORDER BY generated, rule_id")
        names = [desc[0] for desc in cursor.description]
        rows = []
        for values in cursor.fetchall():
            row = {}
            for name, value in zip(names, values):
                if isinstance(value, datetime):
                    row[name] = value.isoformat()
                elif value is None:
                    row[name] = ""
                else:
                    row[name] = value
            rows.append(row)
    for row in rows:
        row["source_fields"] = json.loads(row["source_fields"] or "[]")
        row["quality_warnings"] = [w for w in quality["warnings"] if row["rule_id"] in w.get("rule_ids", [])]
    return {"rules": rows, "quality": quality}


@app.post("/simulate-scheduled-run")
def simulate_scheduled_run() -> dict[str, Any]:
    report_data = run_all()
    return {
        "scheduled_time": "Monday 08:00",
        "total_rules_executed": len([r for r in get_all_rules() if r.active]),
        "total_issues": report_data["summary"]["total"],
        "critical_count": report_data["summary"]["critical"],
        "warning_count": report_data["summary"]["warning"],
        "generated_report": report_data,
    }


@app.get("/report")
def report() -> dict[str, Any]:
    if REPORT_PATH.exists():
        return json.loads(REPORT_PATH.read_text(encoding="utf-8"))
    return last_report
