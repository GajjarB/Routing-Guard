from __future__ import annotations

import asyncio
import collections
import itertools
import logging
import csv
import io
import json
import os
import re
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

import duckdb
import pandas as pd
import sqlglot
from dotenv import load_dotenv

# Load .env before any backend module reads os.environ. override=True ensures
# the .env file always wins over stale shell exports (e.g. a previously exported
# OPENROUTER_MODEL that no longer matches what the file says).
load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=True)
from time import monotonic

import uuid
from fastapi import BackgroundTasks, Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlglot import exp

from backend.agents.ask_agent import (
    AskError,
    generate_sql,
    repair_sql,
    select_relevant_columns,
    summarize,
    summarize_stream,
)
from backend.agents.llm import get_model, set_model
from backend.agents.llm import status as llm_status
from backend.agents.rule_generator import generate_rules
from backend.agents.rule_quality import check_rules
from backend.agents.rule_quality import _norm_sql as norm_sql
from backend.agents.spec_extractor import VagueRuleError, build_rule
from backend.datasource import DatabricksRestDataSource, DataSourceError, DuckDBDataSource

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
log = logging.getLogger("routing-guard")
DB_LOCK = RLock()

# --- Governance config (all overridable via env) ---------------------------
from threading import Lock

NL_AGENT = "nl_rule_agent"  # internal lineage tag for business-authored rules
# New business rules start as drafts and must be approved before they run, so a
# single submission cannot silently enter the scheduled validation set.
RULE_AUTO_ACTIVATE = os.environ.get("RULE_AUTO_ACTIVATE", "false").strip().lower() in {"1", "true", "yes"}
# Hard ceiling on stored business rules to bound governance growth / abuse.
MAX_NL_RULES = int(os.environ.get("MAX_NL_RULES", "200"))
# Per-IP rule-creation rate limit (creations per rolling minute).
RULE_RATE_LIMIT_PER_MIN = int(os.environ.get("RULE_RATE_LIMIT_PER_MIN", "20"))
_RATE_LIMIT_LOCK = Lock()
_RATE_BUCKET: dict[str, list[float]] = {}
_RUN_JOBS: dict[str, dict[str, Any]] = {}


def require_auth(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
    """Optional shared-secret gate on state-changing endpoints.

    When ``APP_API_KEY`` is unset (default / demo) every request is allowed. Set
    it in the environment to require an ``X-API-Key`` header. Read at call time so
    tests and .env can toggle it without a restart.
    """
    expected = os.environ.get("APP_API_KEY", "").strip()
    if expected and (x_api_key or "").strip() != expected:
        raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key.")


def rate_limit(request: Request) -> None:
    """In-process per-IP token bucket. No external dependency."""
    client_ip = request.client.host if request.client else "unknown"
    now = monotonic()
    with _RATE_LIMIT_LOCK:
        recent = [t for t in _RATE_BUCKET.get(client_ip, []) if now - t < 60.0]
        if len(recent) >= RULE_RATE_LIMIT_PER_MIN:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit: max {RULE_RATE_LIMIT_PER_MIN} rule creations/minute. Wait and retry.",
            )
        recent.append(now)
        _RATE_BUCKET[client_ip] = recent

# ── Admin observability ────────────────────────────────────────────────────
_admin_log: collections.deque = collections.deque(maxlen=500)
_run_history: list = []
_seq_counter = itertools.count()


def _alog(level: str, message: str, **meta) -> None:
    """Append a structured log entry to the in-memory admin log (thread-safe)."""
    entry = {
        "ts": datetime.now().strftime("%H:%M:%S"),
        "level": level,
        "msg": message,
        "seq": next(_seq_counter),
        **meta,
    }
    _admin_log.append(entry)


@asynccontextmanager
async def _lifespan(application: FastAPI):
    auto_load_data()
    sync_governance()
    _alog("info", "Server started — data loaded and governance synced")
    yield
    _alog("info", "Server shutting down")


app = FastAPI(title="Routing Guard", version="0.1.0", lifespan=_lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _log_requests(request: Request, call_next):
    response = await call_next(request)
    # Skip spammy admin-stream polling from the request log
    if not request.url.path.startswith("/api/admin"):
        log.info("%s %s → %s", request.method, request.url.path, response.status_code)
    return response


@app.exception_handler(Exception)
async def _unhandled_exception(request: Request, exc: Exception):
    log.exception("Unhandled error for %s %s", request.method, request.url.path)
    _alog("error", f"Unhandled error: {request.method} {request.url.path} — {type(exc).__name__}: {exc}")
    return JSONResponse(status_code=500, content={"error": "Internal server error"})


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
    confidence: str = "high"
    automation_risk: str = "low"
    example_issue: str = ""


class NaturalLanguageRuleRequest(BaseModel):
    rule_text: str = Field(max_length=2000)
    author: str = "business_user"


class AskTurn(BaseModel):
    question: str = ""
    sql: str = ""


class AskRequest(BaseModel):
    question: str = Field(max_length=1000)
    history: list[AskTurn] = Field(default_factory=list)


class ModelRequest(BaseModel):
    model: str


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
    # ── 13 additional sample / test rules ─────────────────────────────────────
    Rule(
        id="ROUTING_WORK_CENTER_MISSING",
        name="Routing work center missing",
        severity="critical",
        active=True,
        table="routing",
        explanation="Routing operations must have a work center (ARBID). Missing assignments break capacity planning and costing.",
        columns=["Object_ID_PLPO_ARBID", "Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR"],
        source_fields=["Object_ID_PLPO_ARBID"],
        business_impact="Without a work center, SAP cannot schedule operations, calculate costs, or track capacity consumption.",
        expected_logic="Every routing operation must reference a valid work center.",
        recommended_action="Assign a valid work center in routing operation maintenance (CA02).",
        sql="""
            SELECT
              Material_MAPL_MATNR AS material,
              Group_PLPO_PLNNR AS routing_or_bom,
              Activity_PLPO_VORNR AS operation_or_component,
              'Object_ID_PLPO_ARBID' AS source_field,
              COALESCE(CAST(Object_ID_PLPO_ARBID AS VARCHAR), 'NULL') AS wrong_value
            FROM routing
            WHERE Object_ID_PLPO_ARBID IS NULL
               OR TRIM(CAST(Object_ID_PLPO_ARBID AS VARCHAR)) = ''
        """,
    ),
    Rule(
        id="ROUTING_ALL_STD_TIMES_ZERO_NONFINAL",
        name="All standard times zero (non-final inspection)",
        severity="warning",
        active=True,
        table="routing",
        explanation="Non-final-inspection routing operations where all three standard values are zero cannot be costed.",
        columns=["Standard_Value_PLPO_VGW01", "Standard_Value_PLPO_VGW02", "Standard_Value_PLPO_VGW03",
                 "Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR", "Operation_short_text_PLPO_LTXA1"],
        source_fields=["Standard_Value_PLPO_VGW01", "Standard_Value_PLPO_VGW02", "Standard_Value_PLPO_VGW03"],
        business_impact="Operations with no standard times are invisible to production costing and capacity planning.",
        expected_logic="Non-inspection routing operations should have at least one positive standard value (VGW01-VGW03).",
        recommended_action="Maintain standard values for the operation in routing maintenance (CA02).",
        sql="""
            SELECT
              Material_MAPL_MATNR AS material,
              Group_PLPO_PLNNR AS routing_or_bom,
              Activity_PLPO_VORNR AS operation_or_component,
              Operation_short_text_PLPO_LTXA1 AS context_text,
              'Standard_Value_PLPO_VGW01-03' AS source_field,
              CONCAT('VGW01=', COALESCE(CAST(Standard_Value_PLPO_VGW01 AS VARCHAR), 'NULL'),
                     ', VGW02=', COALESCE(CAST(Standard_Value_PLPO_VGW02 AS VARCHAR), 'NULL'),
                     ', VGW03=', COALESCE(CAST(Standard_Value_PLPO_VGW03 AS VARCHAR), 'NULL')) AS wrong_value
            FROM routing
            WHERE UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) NOT LIKE '%ENDPRÜFUNG%'
              AND UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) NOT LIKE '%ENDPRUEFUNG%'
              AND UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) NOT LIKE '%FINAL INSPECTION%'
              AND COALESCE(TRY_CAST(Standard_Value_PLPO_VGW01 AS DOUBLE), 0) = 0
              AND COALESCE(TRY_CAST(Standard_Value_PLPO_VGW02 AS DOUBLE), 0) = 0
              AND COALESCE(TRY_CAST(Standard_Value_PLPO_VGW03 AS DOUBLE), 0) = 0
        """,
    ),
    Rule(
        id="ROUTING_MISSING_OPERATION_TEXT",
        name="Routing operation text missing",
        severity="warning",
        active=True,
        table="routing",
        explanation="Blank operation short text (LTXA1) makes it impossible to identify the operation purpose in production orders.",
        columns=["Operation_short_text_PLPO_LTXA1", "Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR"],
        source_fields=["Operation_short_text_PLPO_LTXA1"],
        business_impact="Operators and planners cannot identify operations without descriptive text, increasing error risk.",
        expected_logic="Every routing operation should have a non-blank operation short text.",
        recommended_action="Enter a meaningful operation description in routing maintenance (CA02).",
        sql="""
            SELECT
              Material_MAPL_MATNR AS material,
              Group_PLPO_PLNNR AS routing_or_bom,
              Activity_PLPO_VORNR AS operation_or_component,
              'Operation_short_text_PLPO_LTXA1' AS source_field,
              COALESCE(CAST(Operation_short_text_PLPO_LTXA1 AS VARCHAR), 'NULL') AS wrong_value
            FROM routing
            WHERE Operation_short_text_PLPO_LTXA1 IS NULL
               OR TRIM(CAST(Operation_short_text_PLPO_LTXA1 AS VARCHAR)) = ''
        """,
    ),
    Rule(
        id="ROUTING_ZERO_BASE_QUANTITY",
        name="Routing base quantity zero or missing",
        severity="critical",
        active=True,
        table="routing",
        explanation="Base quantity (BMSCH) of zero or null makes all standard value calculations meaningless.",
        columns=["Base_Quantity_PLPO_BMSCH", "Base_Quantity_PLKO_BMSCH", "Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR"],
        source_fields=["Base_Quantity_PLPO_BMSCH", "Base_Quantity_PLKO_BMSCH"],
        business_impact="Zero base quantity corrupts all per-unit cost and time calculations across the routing.",
        expected_logic="Base quantity must be positive (typically 1 or 1000 depending on unit).",
        recommended_action="Set a valid base quantity in routing header or operation maintenance (CA02).",
        sql="""
            SELECT
              Material_MAPL_MATNR AS material,
              Group_PLPO_PLNNR AS routing_or_bom,
              Activity_PLPO_VORNR AS operation_or_component,
              'Base_Quantity_PLPO_BMSCH' AS source_field,
              CONCAT('PLPO=', COALESCE(CAST(Base_Quantity_PLPO_BMSCH AS VARCHAR), 'NULL'),
                     ', PLKO=', COALESCE(CAST(Base_Quantity_PLKO_BMSCH AS VARCHAR), 'NULL')) AS wrong_value
            FROM routing
            WHERE COALESCE(TRY_CAST(Base_Quantity_PLPO_BMSCH AS DOUBLE),
                           TRY_CAST(Base_Quantity_PLKO_BMSCH AS DOUBLE), 0) <= 0
        """,
    ),
    Rule(
        id="ROUTING_ZERO_EMPLOYEE_NONFINAL",
        name="Zero employees on non-final-inspection operation",
        severity="warning",
        active=True,
        table="routing",
        explanation="Operations requiring labor but with zero employee count cannot be scheduled or costed correctly.",
        columns=["Number_of_employees_PLPO_ANZMA", "Operation_short_text_PLPO_LTXA1",
                 "Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR"],
        source_fields=["Number_of_employees_PLPO_ANZMA"],
        business_impact="Labor-intensive operations with zero employees understate capacity requirements and labor costs.",
        expected_logic="Non-inspection operations that use labor should have a positive employee count.",
        recommended_action="Set the correct number of employees in routing operation maintenance (CA02).",
        sql="""
            SELECT
              Material_MAPL_MATNR AS material,
              Group_PLPO_PLNNR AS routing_or_bom,
              Activity_PLPO_VORNR AS operation_or_component,
              Operation_short_text_PLPO_LTXA1 AS context_text,
              'Number_of_employees_PLPO_ANZMA' AS source_field,
              COALESCE(CAST(Number_of_employees_PLPO_ANZMA AS VARCHAR), 'NULL') AS wrong_value
            FROM routing
            WHERE UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) NOT LIKE '%ENDPRÜFUNG%'
              AND UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) NOT LIKE '%ENDPRUEFUNG%'
              AND UPPER(COALESCE(Operation_short_text_PLPO_LTXA1, '')) NOT LIKE '%FINAL INSPECTION%'
              AND COALESCE(TRY_CAST(Number_of_employees_PLPO_ANZMA AS DOUBLE), 0) = 0
        """,
    ),
    Rule(
        id="ROUTING_HIGH_EMPLOYEE_COUNT",
        name="Implausibly high employee count",
        severity="warning",
        active=True,
        table="routing",
        explanation="Employee count above 10 per operation is unusual and likely a data entry error (e.g. 10 instead of 1.0).",
        columns=["Number_of_employees_PLPO_ANZMA", "Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR"],
        source_fields=["Number_of_employees_PLPO_ANZMA"],
        business_impact="Inflated employee counts cause overstatement of labor costs and capacity consumption.",
        expected_logic="Employee count per operation should typically be between 0.1 and 10.",
        recommended_action="Review and correct the employee count in routing operation maintenance (CA02).",
        sql="""
            SELECT
              Material_MAPL_MATNR AS material,
              Group_PLPO_PLNNR AS routing_or_bom,
              Activity_PLPO_VORNR AS operation_or_component,
              'Number_of_employees_PLPO_ANZMA' AS source_field,
              CAST(Number_of_employees_PLPO_ANZMA AS VARCHAR) AS wrong_value
            FROM routing
            WHERE TRY_CAST(Number_of_employees_PLPO_ANZMA AS DOUBLE) > 10
        """,
    ),
    Rule(
        id="ROUTING_NO_ACTIVITY_TYPES",
        name="Routing operation has no activity types",
        severity="warning",
        active=True,
        table="routing",
        explanation="Operations with all activity type fields blank cannot have costs posted to them.",
        columns=["Activity_Type_PLPO_LAR01", "Activity_Type_PLPO_LAR02", "Activity_Type_PLPO_LAR03",
                 "Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR", "Object_ID_PLPO_ARBID"],
        source_fields=["Activity_Type_PLPO_LAR01", "Activity_Type_PLPO_LAR02", "Activity_Type_PLPO_LAR03"],
        business_impact="Without activity types, the work center cannot post costs, making production order settlement incomplete.",
        expected_logic="Operations assigned to a work center should have at least one activity type configured.",
        recommended_action="Configure activity types on the work center or routing operation in CA02/CR02.",
        sql="""
            SELECT
              Material_MAPL_MATNR AS material,
              Group_PLPO_PLNNR AS routing_or_bom,
              Activity_PLPO_VORNR AS operation_or_component,
              Object_ID_PLPO_ARBID AS context_text,
              'Activity_Type_PLPO_LAR01-03' AS source_field,
              CONCAT('LAR01=', COALESCE(CAST(Activity_Type_PLPO_LAR01 AS VARCHAR), 'NULL'),
                     ', LAR02=', COALESCE(CAST(Activity_Type_PLPO_LAR02 AS VARCHAR), 'NULL'),
                     ', LAR03=', COALESCE(CAST(Activity_Type_PLPO_LAR03 AS VARCHAR), 'NULL')) AS wrong_value
            FROM routing
            WHERE (Activity_Type_PLPO_LAR01 IS NULL OR TRIM(CAST(Activity_Type_PLPO_LAR01 AS VARCHAR)) = '')
              AND (Activity_Type_PLPO_LAR02 IS NULL OR TRIM(CAST(Activity_Type_PLPO_LAR02 AS VARCHAR)) = '')
              AND (Activity_Type_PLPO_LAR03 IS NULL OR TRIM(CAST(Activity_Type_PLPO_LAR03 AS VARCHAR)) = '')
              AND Object_ID_PLPO_ARBID IS NOT NULL
        """,
    ),
    Rule(
        id="BOM_ZERO_COMPONENT_QTY",
        name="BOM zero or missing component quantity",
        severity="critical",
        active=True,
        table="bom",
        explanation="Component quantity of zero means SAP ignores this item in MRP, causing material shortages in production.",
        columns=["Component_Quantity_STPO_MENGE", "Component_STPO_IDNRK",
                 "Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR"],
        source_fields=["Component_Quantity_STPO_MENGE"],
        business_impact="Zero-quantity BOM components are excluded from MRP runs, creating unplanned material shortages.",
        expected_logic="Every active BOM component must have a positive non-zero quantity.",
        recommended_action="Set the correct component quantity in BOM maintenance (CS02).",
        sql="""
            SELECT
              Material_MAST_MATNR AS material,
              Bill_of_Material_STPO_STLNR AS routing_or_bom,
              Component_STPO_IDNRK AS operation_or_component,
              'Component_Quantity_STPO_MENGE' AS source_field,
              COALESCE(CAST(Component_Quantity_STPO_MENGE AS VARCHAR), 'NULL') AS wrong_value
            FROM bom
            WHERE COALESCE(TRY_CAST(Component_Quantity_STPO_MENGE AS DOUBLE), 0) = 0
        """,
    ),
    Rule(
        id="BOM_MISSING_UOM",
        name="BOM component unit of measure missing",
        severity="critical",
        active=True,
        table="bom",
        explanation="A blank unit of measure on a BOM component breaks quantity calculations, procurement, and costing.",
        columns=["Component_UoM_STPO_MEINS", "Component_STPO_IDNRK",
                 "Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR"],
        source_fields=["Component_UoM_STPO_MEINS"],
        business_impact="Without a unit of measure, SAP cannot convert quantities for procurement or production orders.",
        expected_logic="Every BOM component must have a valid unit of measure.",
        recommended_action="Assign the correct unit of measure to the BOM component in CS02.",
        sql="""
            SELECT
              Material_MAST_MATNR AS material,
              Bill_of_Material_STPO_STLNR AS routing_or_bom,
              Component_STPO_IDNRK AS operation_or_component,
              'Component_UoM_STPO_MEINS' AS source_field,
              COALESCE(CAST(Component_UoM_STPO_MEINS AS VARCHAR), 'NULL') AS wrong_value
            FROM bom
            WHERE Component_UoM_STPO_MEINS IS NULL
               OR TRIM(CAST(Component_UoM_STPO_MEINS AS VARCHAR)) = ''
        """,
    ),
    Rule(
        id="BOM_EXCESSIVE_SCRAP",
        name="BOM excessive component scrap",
        severity="warning",
        active=True,
        table="bom",
        explanation="Component scrap above 50% is almost certainly a data entry error (e.g. 50 entered instead of 5.0%).",
        columns=["Component_Scrap__STPO_AUSCH", "Component_STPO_IDNRK",
                 "Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR"],
        source_fields=["Component_Scrap__STPO_AUSCH"],
        business_impact="Inflated scrap percentages cause SAP to over-order materials, wasting budget and storage.",
        expected_logic="Component scrap should be between 0 and 50 percent for a realistic manufacturing process.",
        recommended_action="Review and correct the scrap percentage in BOM maintenance (CS02).",
        sql="""
            SELECT
              Material_MAST_MATNR AS material,
              Bill_of_Material_STPO_STLNR AS routing_or_bom,
              Component_STPO_IDNRK AS operation_or_component,
              'Component_Scrap__STPO_AUSCH' AS source_field,
              CAST(Component_Scrap__STPO_AUSCH AS VARCHAR) AS wrong_value
            FROM bom
            WHERE TRY_CAST(Component_Scrap__STPO_AUSCH AS DOUBLE) > 50
        """,
    ),
    Rule(
        id="BOM_COMPONENT_MISSING",
        name="BOM component number missing",
        severity="critical",
        active=True,
        table="bom",
        explanation="A BOM item with no component number (IDNRK) is a phantom row that cannot be procured or planned.",
        columns=["Component_STPO_IDNRK", "Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR", "Item_Number_STPO_POSNR"],
        source_fields=["Component_STPO_IDNRK"],
        business_impact="BOM items without a component cannot be planned by MRP, leading to undetected shortages.",
        expected_logic="Every BOM item must reference a valid component material number.",
        recommended_action="Assign or delete the empty BOM item in CS02.",
        sql="""
            SELECT
              Material_MAST_MATNR AS material,
              Bill_of_Material_STPO_STLNR AS routing_or_bom,
              COALESCE(CAST(Item_Number_STPO_POSNR AS VARCHAR), '?') AS operation_or_component,
              'Component_STPO_IDNRK' AS source_field,
              COALESCE(CAST(Component_STPO_IDNRK AS VARCHAR), 'NULL') AS wrong_value
            FROM bom
            WHERE Component_STPO_IDNRK IS NULL
               OR TRIM(CAST(Component_STPO_IDNRK AS VARCHAR)) = ''
        """,
    ),
    Rule(
        id="BOM_CIRCULAR_COMPONENT",
        name="BOM component equals parent material (circular)",
        severity="critical",
        active=True,
        table="bom",
        explanation="A BOM component that is the same material as the parent causes an infinite loop in MRP explosion.",
        columns=["Component_STPO_IDNRK", "Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR"],
        source_fields=["Component_STPO_IDNRK", "Material_MAST_MATNR"],
        business_impact="Circular BOMs crash MRP explosion and can lock up production planning runs.",
        expected_logic="A BOM component must never reference the same material as its own header.",
        recommended_action="Remove the self-referencing component from the BOM immediately (CS02).",
        sql="""
            SELECT
              Material_MAST_MATNR AS material,
              Bill_of_Material_STPO_STLNR AS routing_or_bom,
              Component_STPO_IDNRK AS operation_or_component,
              'Component_STPO_IDNRK / Material_MAST_MATNR' AS source_field,
              CONCAT('Component=', CAST(Component_STPO_IDNRK AS VARCHAR),
                     ' equals parent=', CAST(Material_MAST_MATNR AS VARCHAR)) AS wrong_value
            FROM bom
            WHERE UPPER(TRIM(COALESCE(CAST(Component_STPO_IDNRK AS VARCHAR), '')))
                  = UPPER(TRIM(COALESCE(CAST(Material_MAST_MATNR AS VARCHAR), '')))
              AND Component_STPO_IDNRK IS NOT NULL
        """,
    ),
    Rule(
        id="BOM_IMPLAUSIBLE_HIGH_QUANTITY",
        name="BOM component quantity implausibly high",
        severity="warning",
        active=True,
        table="bom",
        explanation="Component quantities above 10,000 per order unit are unusual and likely missing UoM conversion.",
        columns=["Component_Quantity_STPO_MENGE", "Component_UoM_STPO_MEINS",
                 "Component_STPO_IDNRK", "Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR"],
        source_fields=["Component_Quantity_STPO_MENGE"],
        business_impact="Inflated component quantities cause massive over-procurement and material budget overruns.",
        expected_logic="Component quantities above 10,000 should be reviewed for UoM conversion errors.",
        recommended_action="Verify the quantity and unit of measure and correct in CS02.",
        sql="""
            SELECT
              Material_MAST_MATNR AS material,
              Bill_of_Material_STPO_STLNR AS routing_or_bom,
              Component_STPO_IDNRK AS operation_or_component,
              Component_UoM_STPO_MEINS AS context_text,
              'Component_Quantity_STPO_MENGE' AS source_field,
              CAST(Component_Quantity_STPO_MENGE AS VARCHAR) AS wrong_value
            FROM bom
            WHERE TRY_CAST(Component_Quantity_STPO_MENGE AS DOUBLE) > 10000
        """,
    ),
    # ── 7 additional rules (total 25) ─────────────────────────────────────────
    Rule(
        id="ROUTING_DUPLICATE_ACTIVITY_NUMBER",
        name="Routing duplicate activity number",
        severity="critical",
        active=True,
        table="routing",
        explanation="The same activity number appears more than once within a routing group, causing operation sequence conflicts.",
        columns=["Group_PLPO_PLNNR", "Activity_PLPO_VORNR", "Material_MAPL_MATNR"],
        source_fields=["Activity_PLPO_VORNR", "Group_PLPO_PLNNR"],
        business_impact="Duplicate activity numbers cause SAP to sequence operations incorrectly, breaking production orders.",
        expected_logic="Each activity number must be unique within a routing group.",
        recommended_action="Remove or renumber the duplicate operation in routing maintenance (CA02).",
        sql="""
            SELECT
              r.Material_MAPL_MATNR AS material,
              r.Group_PLPO_PLNNR AS routing_or_bom,
              r.Activity_PLPO_VORNR AS operation_or_component,
              'Group_PLPO_PLNNR / Activity_PLPO_VORNR' AS source_field,
              CONCAT('Activity ', r.Activity_PLPO_VORNR, ' appears ', d.cnt, ' times in group') AS wrong_value
            FROM routing r
            JOIN (
              SELECT Group_PLPO_PLNNR, Activity_PLPO_VORNR, COUNT(*) AS cnt
              FROM routing
              WHERE Group_PLPO_PLNNR IS NOT NULL AND Activity_PLPO_VORNR IS NOT NULL
              GROUP BY Group_PLPO_PLNNR, Activity_PLPO_VORNR
              HAVING COUNT(*) > 1
            ) d USING (Group_PLPO_PLNNR, Activity_PLPO_VORNR)
        """,
    ),
    Rule(
        id="ROUTING_VERY_HIGH_STANDARD_VALUE",
        name="Routing standard value implausibly high",
        severity="warning",
        active=True,
        table="routing",
        explanation="Any standard value (VGW01/02/03) above 100 units is almost certainly a data entry error.",
        columns=["Standard_Value_PLPO_VGW01", "Standard_Value_PLPO_VGW02", "Standard_Value_PLPO_VGW03",
                 "Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR"],
        source_fields=["Standard_Value_PLPO_VGW01", "Standard_Value_PLPO_VGW02", "Standard_Value_PLPO_VGW03"],
        business_impact="Implausibly high standard values inflate costing results and capacity requirements by orders of magnitude.",
        expected_logic="Standard values should reflect realistic operation times, typically under 100 units.",
        recommended_action="Review and correct standard values in routing maintenance (CA02).",
        sql="""
            SELECT
              Material_MAPL_MATNR AS material,
              Group_PLPO_PLNNR AS routing_or_bom,
              Activity_PLPO_VORNR AS operation_or_component,
              'Standard_Value_PLPO_VGW01-03' AS source_field,
              CONCAT('VGW01=', COALESCE(CAST(Standard_Value_PLPO_VGW01 AS VARCHAR), 'NULL'),
                     ', VGW02=', COALESCE(CAST(Standard_Value_PLPO_VGW02 AS VARCHAR), 'NULL'),
                     ', VGW03=', COALESCE(CAST(Standard_Value_PLPO_VGW03 AS VARCHAR), 'NULL')) AS wrong_value
            FROM routing
            WHERE TRY_CAST(Standard_Value_PLPO_VGW01 AS DOUBLE) > 100
               OR TRY_CAST(Standard_Value_PLPO_VGW02 AS DOUBLE) > 100
               OR TRY_CAST(Standard_Value_PLPO_VGW03 AS DOUBLE) > 100
        """,
    ),
    Rule(
        id="ROUTING_EMPLOYEE_COUNT_NEGATIVE",
        name="Routing negative employee count",
        severity="critical",
        active=True,
        table="routing",
        explanation="A negative number of employees is physically impossible and indicates a data entry error.",
        columns=["Number_of_employees_PLPO_ANZMA", "Material_MAPL_MATNR", "Group_PLPO_PLNNR", "Activity_PLPO_VORNR"],
        source_fields=["Number_of_employees_PLPO_ANZMA"],
        business_impact="Negative employee counts corrupt capacity planning calculations and labor cost postings.",
        expected_logic="Employee count must be zero or a positive number.",
        recommended_action="Correct the employee count to a non-negative value in routing maintenance (CA02).",
        sql="""
            SELECT
              Material_MAPL_MATNR AS material,
              Group_PLPO_PLNNR AS routing_or_bom,
              Activity_PLPO_VORNR AS operation_or_component,
              'Number_of_employees_PLPO_ANZMA' AS source_field,
              CAST(Number_of_employees_PLPO_ANZMA AS VARCHAR) AS wrong_value
            FROM routing
            WHERE TRY_CAST(Number_of_employees_PLPO_ANZMA AS DOUBLE) < 0
        """,
    ),
    Rule(
        id="BOM_DUPLICATE_COMPONENT",
        name="BOM duplicate component in same BOM",
        severity="warning",
        active=True,
        table="bom",
        explanation="The same component material appears more than once in the same BOM, causing doubled quantities in MRP.",
        columns=["Bill_of_Material_STPO_STLNR", "Component_STPO_IDNRK", "Material_MAST_MATNR"],
        source_fields=["Component_STPO_IDNRK", "Bill_of_Material_STPO_STLNR"],
        business_impact="Duplicate BOM components cause MRP to plan double the required quantity, resulting in over-procurement.",
        expected_logic="Each component material should appear at most once in a given BOM.",
        recommended_action="Merge the duplicate BOM items or remove the unintended one in BOM maintenance (CS02).",
        sql="""
            SELECT
              b.Material_MAST_MATNR AS material,
              b.Bill_of_Material_STPO_STLNR AS routing_or_bom,
              b.Component_STPO_IDNRK AS operation_or_component,
              'Component_STPO_IDNRK' AS source_field,
              CONCAT('Component appears ', d.cnt, ' times in BOM') AS wrong_value
            FROM bom b
            JOIN (
              SELECT Bill_of_Material_STPO_STLNR, Component_STPO_IDNRK, COUNT(*) AS cnt
              FROM bom
              WHERE Bill_of_Material_STPO_STLNR IS NOT NULL AND Component_STPO_IDNRK IS NOT NULL
              GROUP BY Bill_of_Material_STPO_STLNR, Component_STPO_IDNRK
              HAVING COUNT(*) > 1
            ) d USING (Bill_of_Material_STPO_STLNR, Component_STPO_IDNRK)
        """,
    ),
    Rule(
        id="BOM_OPERATION_SCRAP_HIGH",
        name="BOM operation scrap above 50%",
        severity="warning",
        active=True,
        table="bom",
        explanation="Operation scrap (AVOAU) above 50% is almost certainly a data entry error — typical values are 0–10%.",
        columns=["Operation_Scrap_in__STPO_AVOAU", "Component_STPO_IDNRK",
                 "Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR"],
        source_fields=["Operation_Scrap_in__STPO_AVOAU"],
        business_impact="Excessive operation scrap causes SAP to over-issue materials on every production order, distorting costs.",
        expected_logic="Operation scrap should be between 0 and 50 percent for realistic manufacturing.",
        recommended_action="Review and correct the operation scrap percentage in BOM maintenance (CS02).",
        sql="""
            SELECT
              Material_MAST_MATNR AS material,
              Bill_of_Material_STPO_STLNR AS routing_or_bom,
              Component_STPO_IDNRK AS operation_or_component,
              'Operation_Scrap_in__STPO_AVOAU' AS source_field,
              CAST(Operation_Scrap_in__STPO_AVOAU AS VARCHAR) AS wrong_value
            FROM bom
            WHERE TRY_CAST(Operation_Scrap_in__STPO_AVOAU AS DOUBLE) > 50
        """,
    ),
    Rule(
        id="BOM_COMBINED_SCRAP_HIGH",
        name="BOM combined scrap above 75%",
        severity="warning",
        active=True,
        table="bom",
        explanation="Component scrap plus operation scrap exceeding 75% signals an extreme data quality issue.",
        columns=["Component_Scrap__STPO_AUSCH", "Operation_Scrap_in__STPO_AVOAU",
                 "Component_STPO_IDNRK", "Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR"],
        source_fields=["Component_Scrap__STPO_AUSCH", "Operation_Scrap_in__STPO_AVOAU"],
        business_impact="Total scrap above 75% causes SAP to plan for 75%+ waste, massively inflating material requirements.",
        expected_logic="Combined scrap (component + operation) should not exceed 75%.",
        recommended_action="Review both scrap fields and correct to realistic values in CS02.",
        sql="""
            SELECT
              Material_MAST_MATNR AS material,
              Bill_of_Material_STPO_STLNR AS routing_or_bom,
              Component_STPO_IDNRK AS operation_or_component,
              'Component_Scrap__STPO_AUSCH + Operation_Scrap_in__STPO_AVOAU' AS source_field,
              CONCAT('Component=', COALESCE(CAST(Component_Scrap__STPO_AUSCH AS VARCHAR), '0'),
                     '%, Op=', COALESCE(CAST(Operation_Scrap_in__STPO_AVOAU AS VARCHAR), '0'),
                     '%, Total=', CAST(
                       COALESCE(TRY_CAST(Component_Scrap__STPO_AUSCH AS DOUBLE), 0) +
                       COALESCE(TRY_CAST(Operation_Scrap_in__STPO_AVOAU AS DOUBLE), 0)
                       AS VARCHAR), '%') AS wrong_value
            FROM bom
            WHERE (COALESCE(TRY_CAST(Component_Scrap__STPO_AUSCH AS DOUBLE), 0) +
                   COALESCE(TRY_CAST(Operation_Scrap_in__STPO_AVOAU AS DOUBLE), 0)) > 75
        """,
    ),
    Rule(
        id="BOM_NEGATIVE_OPERATION_SCRAP",
        name="BOM negative operation scrap",
        severity="critical",
        active=True,
        table="bom",
        explanation="Negative operation scrap is physically impossible and indicates data corruption.",
        columns=["Operation_Scrap_in__STPO_AVOAU", "Component_STPO_IDNRK",
                 "Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR"],
        source_fields=["Operation_Scrap_in__STPO_AVOAU"],
        business_impact="Negative scrap causes SAP to plan for less material than needed, causing production shortages.",
        expected_logic="Operation scrap must be zero or a positive percentage.",
        recommended_action="Set a valid non-negative operation scrap value in BOM maintenance (CS02).",
        sql="""
            SELECT
              Material_MAST_MATNR AS material,
              Bill_of_Material_STPO_STLNR AS routing_or_bom,
              Component_STPO_IDNRK AS operation_or_component,
              'Operation_Scrap_in__STPO_AVOAU' AS source_field,
              CAST(Operation_Scrap_in__STPO_AVOAU AS VARCHAR) AS wrong_value
            FROM bom
            WHERE TRY_CAST(Operation_Scrap_in__STPO_AVOAU AS DOUBLE) < 0
        """,
    ),
]


@contextmanager
def con():
    with DB_LOCK:
        db = duckdb.connect(str(DB_PATH))
        try:
            yield db
        finally:
            db.close()


def data_source():
    """Return the active data source.

    Default is the local mock Databricks (DuckDB) bound to the current DB_PATH so
    tests honour monkeypatching. Set DATA_SOURCE=databricks to use the real
    Databricks SQL Warehouse REST API instead — no other code changes.
    """
    if os.environ.get("DATA_SOURCE", "mock").strip().lower() in {"databricks", "prod", "production"}:
        return DatabricksRestDataSource()
    return DuckDBDataSource(DB_PATH)


def catalog_columns() -> dict[str, list[str]]:
    """{table: [column names]} from the active source, for rule validation."""
    return {table: sorted(existing_columns(table)) for table in TABLES}


def catalog_with_types() -> dict[str, dict[str, str]]:
    """{table: {column_name: duckdb_type}} — used to give the LLM accurate type info."""
    result: dict[str, dict[str, str]] = {}
    for table in TABLES:
        with con() as db:
            try:
                rows = db.execute(f"DESCRIBE {table}").fetchall()
                result[table] = {r[0]: r[1] for r in rows}
            except duckdb.CatalogException:
                result[table] = {}
    return result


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


_SCHEMA_CACHE: dict[str, set[str]] = {}


def existing_columns(table: str) -> set[str]:
    if table not in _SCHEMA_CACHE:
        with con() as db:
            try:
                rows = db.execute(f"DESCRIBE {table}").fetchall()
                _SCHEMA_CACHE[table] = {r[0] for r in rows}
            except duckdb.CatalogException:
                return set()
    return _SCHEMA_CACHE[table]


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
        confidence=raw.get("confidence", "medium"),
        automation_risk=raw.get("automation_risk", "low"),
        example_issue=raw.get("example_issue", ""),
    )


def rule_example_issue(rule: Rule) -> str:
    examples = {
        "ENDPRUEFUNG_ZERO_WORKLOAD": "Operation text ENDPRUEFUNG with ANZMA=0 and all standard values at 0.",
        "EMPLOYEE_COUNT_INCONSISTENCY": "Same work center ARBID appears with ANZMA=1.00 in one routing and 0.05 in another.",
        "BASE_QUANTITY_INCONSISTENCY": "Same material/routing group mixes base quantities 1 and 1000.",
        "BOM_NEGATIVE_COMPONENT_QTY": "BOM component has STPO_MENGE=-1147.56 KG.",
        "BOM_MISSING_SCRAP": "BOM component has AUSCH=0 and AVOAU=0 where scrap should be reviewed.",
    }
    if rule.id in examples:
        return examples[rule.id]
    if rule.id.startswith("AGENT_ROUTING_EMPLOYEE"):
        return "Routing operation has ANZMA blank, 0, or negative."
    if rule.id.startswith("AGENT_ROUTING_WORK_CENTER"):
        return "Routing operation has no PLPO_ARBID work center/object ID."
    if rule.id.startswith("AGENT_ROUTING_BASE_QTY"):
        return "Routing operation has PLPO_BMSCH blank, 0, or negative."
    if rule.id.startswith("AGENT_BOM_COMPONENT_QTY"):
        return "BOM component has STPO_MENGE blank or 0."
    if rule.id.startswith("AGENT_BOM_COMPONENT_UOM"):
        return "BOM component has missing STPO_MEINS unit."
    if rule.id.startswith("AGENT_BOM_COMPONENT_SCRAP"):
        return "BOM component has STPO_AUSCH blank or 0."
    if rule.id.startswith("NL_"):
        return "Preview rows show actual matches from the business-authored rule."
    return "A source row violates the rule condition."


def rule_payload(rule: Rule) -> dict[str, Any]:
    payload = rule.model_dump()
    payload["source_fields"] = rule.source_fields or rule.columns
    payload["sap_fields"] = rule.source_fields or rule.columns
    payload["what_it_checks"] = rule.explanation
    payload["why_it_matters"] = rule.business_impact or rule.explanation
    payload["example_issue"] = rule.example_issue or rule_example_issue(rule)
    return payload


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
        confidence=row.get("confidence") or "medium",
        automation_risk=row.get("automation_risk") or "medium",
        example_issue=row.get("example_issue") or "",
    )


def load_nl_rules() -> list[Rule]:
    ensure_governance_table()
    with con() as db:
        cursor = db.execute(
            """
            SELECT rule_id, rule_name, severity, status, table_name, explanation, sql, source_fields,
                   version, business_impact, expected_logic, recommended_action,
                   confidence, automation_risk, example_issue
            FROM governance
            WHERE created_by = 'nl_rule_agent'
            """
        )
        names = [desc[0] for desc in cursor.description]
        rows = [dict(zip(names, values)) for values in cursor.fetchall()]
    return [nl_rule_to_rule(row) for row in rows]


_DUPLICATE_MAPPING = {
    "AGENT_ROUTING_EMPLOYEE_COUNT_MISSING": "ROUTING_ZERO_EMPLOYEE_NONFINAL",
    "AGENT_ROUTING_WORK_CENTER_MISSING": "ROUTING_WORK_CENTER_MISSING",
    "AGENT_ROUTING_BASE_QTY_NONPOSITIVE": "ROUTING_ZERO_BASE_QUANTITY",
    "AGENT_BOM_COMPONENT_QTY_MISSING_OR_ZERO": "BOM_ZERO_COMPONENT_QTY",
    "AGENT_BOM_COMPONENT_UOM_MISSING": "BOM_MISSING_UOM",
    "AGENT_BOM_COMPONENT_SCRAP_ZERO": "BOM_MISSING_SCRAP",
}


def get_all_rules() -> list[Rule]:
    generated = [generated_rule_to_rule(rule) for rule in generate_rules(parsed_schema())]
    built_in_ids = {r.id for r in RULES}
    unique_generated = []
    for g in generated:
        equivalent_id = _DUPLICATE_MAPPING.get(g.id)
        if equivalent_id and equivalent_id in built_in_ids:
            continue
        unique_generated.append(g)
    return RULES + unique_generated + load_nl_rules()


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
        recommended_action VARCHAR,
        confidence VARCHAR,
        automation_risk VARCHAR,
        example_issue VARCHAR,
        author VARCHAR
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
            "confidence": "VARCHAR",
            "automation_risk": "VARCHAR",
            "example_issue": "VARCHAR",
            "author": "VARCHAR",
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
            existing = db.execute(
                "SELECT created_at, last_run_at, last_issue_count, status, author FROM governance WHERE rule_id = ?",
                [rule.id],
            ).fetchone()
            created_at = existing[0] if existing else now
            last_run_at = existing[1] if existing else None
            last_issue_count = existing[2] if existing and existing[2] is not None else 0
            # Preserve a previously stored status (draft / inactive) across syncs;
            # only fall back to the rule's active flag for brand-new rows.
            status = existing[3] if existing and existing[3] else ("active" if rule.active else "inactive")
            author = existing[4] if existing and existing[4] else (NL_AGENT if rule.generated else "system_agent")
            db.execute("DELETE FROM governance WHERE rule_id = ?", [rule.id])
            db.execute(
                """
                INSERT INTO governance (
                    rule_id, rule_name, created_by, created_at, version, sql, explanation,
                    source_fields, status, generated, last_run_at, last_issue_count,
                    table_name, severity, business_impact, expected_logic, recommended_action,
                    confidence, automation_risk, example_issue, author
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    status,
                    rule.generated,
                    last_run_at,
                    last_issue_count,
                    rule.table,
                    rule.severity,
                    rule.business_impact or rule.explanation,
                    rule.expected_logic,
                    rule.recommended_action,
                    rule.confidence,
                    rule.automation_risk,
                    rule.example_issue or rule_example_issue(rule),
                    author,
                ],
            )


def save_rule_to_governance(rule: Rule, *, status: str = "draft", author: str = "business_user") -> int:
    """Insert/replace a business rule, bumping version on re-create.

    Returns the stored version. Re-submitting the same rule_id (identical idea)
    increments the version instead of pretending it is always v1, giving real
    edit lineage. Returns the version actually stored.
    """
    ensure_governance_table()
    with con() as db:
        prior = db.execute(
            "SELECT version, created_at FROM governance WHERE rule_id = ?", [rule.id]
        ).fetchone()
        version = (int(prior[0]) + 1) if prior and prior[0] is not None else 1
        created_at = prior[1] if prior else datetime.now(timezone.utc)
        db.execute("DELETE FROM governance WHERE rule_id = ?", [rule.id])
        db.execute(
            """
            INSERT INTO governance (
                rule_id, rule_name, created_by, created_at, version, sql, explanation,
                source_fields, status, generated, last_run_at, last_issue_count,
                table_name, severity, business_impact, expected_logic, recommended_action,
                confidence, automation_risk, example_issue, author
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                rule.id,
                rule.name,
                rule.created_by,
                created_at,
                version,
                rule.sql,
                rule.explanation,
                json.dumps(rule.source_fields or rule.columns),
                status,
                rule.generated,
                None,
                0,
                rule.table,
                rule.severity,
                rule.business_impact or rule.explanation,
                rule.expected_logic,
                rule.recommended_action,
                rule.confidence,
                rule.automation_risk,
                rule.example_issue or rule_example_issue(rule),
                author,
            ],
        )
    return version


def update_governance_run(rule: Rule, issue_count: int) -> None:
    ensure_governance_table()
    with con() as db:
        db.execute(
            "UPDATE governance SET last_run_at = ?, last_issue_count = ? WHERE rule_id = ?",
            [datetime.now(timezone.utc), issue_count, rule.id],
        )


def validate_sql(sql: str, table: str, rule_columns: list[str]) -> str:
    try:
        statements = sqlglot.parse(sql, read="duckdb")
        if len(statements) != 1:
            raise HTTPException(status_code=400, detail="Only a single SQL statement is allowed")
        tree = statements[0]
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


def validate_query(sql: str, limit: int = 200) -> str:
    """Strong read-only gate for ad-hoc Ask Anything queries.

    Like validate_sql but does not require a specific table/columns — only that
    the statement is a SELECT over known tables and known columns, with a bounded
    row count. Any unknown table or hallucinated column is rejected.
    """
    try:
        statements = sqlglot.parse(sql, read="duckdb")
        if len(statements) != 1:
            raise HTTPException(status_code=400, detail="Only a single SQL statement is allowed")
        tree = statements[0]
    except sqlglot.errors.ParseError as exc:
        raise HTTPException(status_code=400, detail=f"SQL parse failed: {exc}") from exc
    if tree is None or (not isinstance(tree, exp.Select) and tree.find(exp.Select) is None):
        raise HTTPException(status_code=400, detail="Only SELECT queries are allowed")
    blocked_classes = tuple(cls for name in BLOCKED_SQL if (cls := getattr(exp, name, None)))
    if blocked_classes and tree.find(*blocked_classes):
        raise HTTPException(status_code=400, detail="Mutation or DDL SQL is blocked")
    cte_names = {cte.alias for cte in tree.find_all(exp.CTE) if cte.alias}
    referenced_tables = {t.name for t in tree.find_all(exp.Table)}
    unknown_tables = referenced_tables - TABLES - cte_names
    if unknown_tables:
        raise HTTPException(status_code=400, detail=f"Unknown tables: {sorted(unknown_tables)}")
    known_cols = all_known_columns()
    aliases = {a.alias for a in tree.find_all(exp.Alias) if a.alias}
    unknown_cols = sorted({c.name for c in tree.find_all(exp.Column) if c.name not in known_cols and c.name not in aliases})
    if unknown_cols:
        raise HTTPException(status_code=400, detail=f"Unknown columns: {unknown_cols}")
    existing_limit = tree.args.get("limit")
    if existing_limit is None:
        # No limit at all — bound the result.
        return f"SELECT * FROM ({sql}) AS ask_scope LIMIT {limit}"
    # A limit is present but the model may have set it far too high. Cap it.
    try:
        requested = int(existing_limit.expression.name)
    except (AttributeError, ValueError):
        requested = None
    if requested is None or requested > limit:
        return f"SELECT * FROM ({sql}) AS ask_scope LIMIT {limit}"
    return sql


def load_excel(path: Path, table: str) -> dict[str, Any]:
    try:
        df = pd.read_excel(path, sheet_name=0)
    except Exception as exc:
        raise ValueError(f"Failed to read Excel file for {table}: {exc}")
    df.columns = [normalize_col(c) for c in df.columns]
    with con() as db:
        db.execute(f"DROP TABLE IF EXISTS {table}")
        db.register("incoming_df", df)
        db.execute(f"CREATE TABLE {table} AS SELECT * FROM incoming_df")
    _SCHEMA_CACHE.clear()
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


def ensure_data_loaded() -> None:
    """Keep demo/API calls resilient when the server starts with an empty DuckDB."""
    auto_load_data()
    missing = [table for table in TABLES if not existing_columns(table)]
    if missing:
        raise HTTPException(
            status_code=503,
            detail=(
                "Sample data is not loaded. Put Michael_Ruhland_CA03.xlsx and "
                "Michael_Ruhland_CS03.xlsx in data/, then click Demo reset or POST /upload."
            ),
        )


def run_rule(rule: Rule) -> dict[str, Any]:
    _alog("info", f"Running rule: {rule.name}", rule_id=rule.id, table=rule.table, severity=rule.severity)
    safe_sql = validate_sql(rule.sql, rule.table, rule.columns)
    try:
        rows = data_source().rows(safe_sql)
    except DataSourceError as exc:
        _alog("error", f"Rule {rule.id} data-source error: {exc}", rule_id=rule.id)
        raise HTTPException(status_code=502, detail=f"Data source error: {exc}") from exc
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
                "source_fields": rule.source_fields or rule.columns,
                "confidence": rule.confidence,
                "automation_risk": rule.automation_risk,
                "context_text": row.get("context_text", ""),
                "raw": row,
            }
        )
    update_governance_run(rule, len(issues))
    _alog(
        "warn" if issues else "ok",
        f"Rule {rule.id}: {len(issues)} issue(s)",
        rule_id=rule.id,
        count=len(issues),
    )
    return {"rule": rule.model_dump(), "count": len(issues), "issues": issues}


def preview_rule(rule: Rule, limit: int = 10) -> list[dict[str, Any]]:
    validate_sql(rule.sql, rule.table, rule.columns)
    preview_sql = f"SELECT * FROM ({rule.sql}) AS nl_preview LIMIT {limit}"
    try:
        return data_source().rows(preview_sql)
    except DataSourceError as exc:
        raise HTTPException(status_code=502, detail=f"Data source error: {exc}") from exc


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


def active_base_rules() -> list[Rule]:
    ensure_data_loaded()
    generated = [generated_rule_to_rule(rule) for rule in generate_rules(parsed_schema())]
    built_in_ids = {r.id for r in RULES}
    unique_generated = []
    for g in generated:
        equivalent_id = _DUPLICATE_MAPPING.get(g.id)
        if equivalent_id and equivalent_id in built_in_ids:
            continue
        unique_generated.append(g)
    return RULES + unique_generated



@app.post("/upload", dependencies=[Depends(require_auth)])
async def upload(routing: UploadFile | None = File(None), bom: UploadFile | None = File(None)) -> dict[str, Any]:
    DATA_DIR.mkdir(exist_ok=True)
    loaded = []
    for upload_file, table in [(routing, "routing"), (bom, "bom")]:
        if not upload_file:
            continue
        suffix = Path(upload_file.filename or "").suffix.lower()
        if suffix not in {".xlsx", ".xls"}:
            raise HTTPException(status_code=400, detail=f"{table} must be an Excel file (.xlsx, .xls)")
        dest = DATA_DIR / f"{table}{suffix}"
        dest.write_bytes(await upload_file.read())
        try:
            loaded.append(load_excel(dest, table))
        except ValueError as exc:
            dest.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=str(exc))
    if not loaded:
        for path, table in [(DATA_DIR / "Michael_Ruhland_CA03.xlsx", "routing"), (DATA_DIR / "Michael_Ruhland_CS03.xlsx", "bom")]:
            if path.exists():
                loaded.append(load_excel(path, table))
    return {"loaded": loaded}


@app.get("/health")
def health() -> dict[str, Any]:
    """Simple liveness probe."""
    return {"status": "ok", "app": "Routing Guard"}


@app.get("/schema")
def schema() -> dict[str, Any]:
    ensure_data_loaded()
    return parsed_schema()


@app.get("/rules")
def rules() -> list[dict[str, Any]]:
    ensure_data_loaded()
    return [rule_payload(r) for r in get_all_rules()]


@app.post("/demo-reset", dependencies=[Depends(require_auth)])
def demo_reset() -> dict[str, Any]:
    routing_path = DATA_DIR / "Michael_Ruhland_CA03.xlsx"
    bom_path = DATA_DIR / "Michael_Ruhland_CS03.xlsx"
    if not routing_path.exists() or not bom_path.exists():
        raise HTTPException(status_code=500, detail="Sample Excel files are missing from data/.")

    _SCHEMA_CACHE.clear()
    loaded = [load_excel(routing_path, "routing"), load_excel(bom_path, "bom")]
    ensure_governance_table()
    with con() as db:
        db.execute("DELETE FROM governance")
    if REPORT_PATH.exists():
        REPORT_PATH.unlink()
    global last_report
    last_report = {
        "generated_at": None,
        "summary": {"total": 0, "critical": 0, "warning": 0},
        "issues": [],
        "groups": {},
    }
    base_rules = active_base_rules()
    sync_governance(base_rules)
    return {
        "status": "clean_demo_state",
        "loaded": loaded,
        "natural_language_rules": 0,
        "active_rules": len(base_rules),
        "report_cleared": True,
    }


def _nl_rule_count() -> int:
    ensure_governance_table()
    with con() as db:
        row = db.execute(
            "SELECT COUNT(*) FROM governance WHERE created_by = 'nl_rule_agent'"
        ).fetchone()
    return int(row[0]) if row else 0


def _find_duplicate_rule(rule: Rule) -> Rule | None:
    """Return an existing rule whose SQL is semantically identical (#4).

    Same rule_id is an in-place edit (allowed, bumps version), so it is skipped.
    Any *other* rule with the same normalized SQL is a true duplicate.
    """
    new_norm = norm_sql(rule.sql)
    for existing in load_nl_rules():
        if existing.id != rule.id and norm_sql(existing.sql) == new_norm:
            return existing
    return None


@app.post("/generate-rule-from-text", dependencies=[Depends(require_auth), Depends(rate_limit)])
def generate_rule_from_text_endpoint(request: NaturalLanguageRuleRequest) -> dict[str, Any]:
    ensure_data_loaded()

    existing_id_set = {r.id for r in load_nl_rules()}
    try:
        raw, meta = build_rule(request.rule_text, catalog_columns())
    except VagueRuleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    rule = Rule(
        id=raw["rule_id"],
        name=raw["name"],
        severity=raw["severity"],
        active=False,  # drafts are inactive until approved
        table=raw["table"],
        explanation=raw["description"],
        sql=raw["sql"],
        columns=raw["source_fields"],
        generated=True,
        version=1,
        created_by=NL_AGENT,
        source_fields=raw["source_fields"],
        business_impact=raw["business_impact"],
        expected_logic=raw["expected_logic"],
        recommended_action=raw["recommended_action"],
        confidence="medium",
        automation_risk="medium",
        example_issue=raw.get("example_issue", ""),
    )

    # Cap total business rules so the governance set cannot grow unbounded (#15).
    is_new = rule.id not in existing_id_set
    if is_new and _nl_rule_count() >= MAX_NL_RULES:
        raise HTTPException(
            status_code=400,
            detail=f"Rule limit reached ({MAX_NL_RULES}). Delete unused rules before creating new ones.",
        )

    try:
        validate_sql(rule.sql, rule.table, rule.columns)
    except HTTPException as exc:
        exc.detail = {"message": str(exc.detail), "generated_sql": rule.sql} if isinstance(exc.detail, str) else exc.detail
        raise exc
    quality = check_rules([rule.model_dump()], all_known_columns())
    blocking = [
        warning
        for warning in quality["warnings"]
        if warning["type"] in {"missing_source_fields", "missing_business_explanation", "invalid_sql", "unknown_columns", "weak_filter"}
    ]
    if blocking:
        raise HTTPException(status_code=400, detail={"message": "Generated rule failed quality checks.", "quality_warnings": blocking, "generated_sql": rule.sql})

    # Reject a rule that duplicates an existing one's SQL (#4).
    duplicate = _find_duplicate_rule(rule)
    if duplicate is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"An equivalent rule already exists: {duplicate.name} ({duplicate.id}).",
                "existing_rule_id": duplicate.id,
            },
        )

    status = "active" if RULE_AUTO_ACTIVATE else "draft"
    version = save_rule_to_governance(rule, status=status, author=(request.author or "business_user").strip() or "business_user")
    _alog("ok", f"NL rule saved: {rule.name} ({rule.id}) v{version} → {status}", rule_id=rule.id, status=status)
    preview_rows = preview_rule(rule, 10)
    sync_governance(get_all_rules())
    return {
        "rule_id": rule.id,
        "name": rule.name,
        "description": rule.explanation,
        "sql": rule.sql,
        "severity": rule.severity,
        "status": status,
        "version": version,
        "author": request.author,
        "source_fields": rule.source_fields,
        "business_impact": rule.business_impact,
        "confidence": rule.confidence,
        "automation_risk": rule.automation_risk,
        "example_issue": rule.example_issue or rule_example_issue(rule),
        "quality_warnings": quality["warnings"],
        "preview_rows": preview_rows,
        "saved": True,
        "source": meta.get("source", "keyword"),
        "model": meta.get("model"),
    }


def _set_rule_status(rule_id: str, status: str) -> dict[str, Any]:
    ensure_governance_table()
    with con() as db:
        row = db.execute(
            "SELECT created_by FROM governance WHERE rule_id = ?", [rule_id]
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Rule not found.")
        if row[0] != NL_AGENT:
            raise HTTPException(status_code=403, detail="Only business-authored rules can be changed.")
        db.execute("UPDATE governance SET status = ? WHERE rule_id = ?", [status, rule_id])
    return {"rule_id": rule_id, "status": status}


@app.post("/rules/{rule_id}/activate", dependencies=[Depends(require_auth)])
def activate_rule(rule_id: str) -> dict[str, Any]:
    """Approve a draft / re-enable a business rule so it runs (#2, #10)."""
    return _set_rule_status(rule_id, "active")


@app.post("/rules/{rule_id}/deactivate", dependencies=[Depends(require_auth)])
def deactivate_rule(rule_id: str) -> dict[str, Any]:
    """Stop a business rule from running without deleting it (#10)."""
    return _set_rule_status(rule_id, "inactive")


@app.delete("/rules/{rule_id}", dependencies=[Depends(require_auth)])
def delete_rule(rule_id: str) -> dict[str, Any]:
    """Delete a single business-authored rule (#10)."""
    ensure_governance_table()
    with con() as db:
        row = db.execute(
            "SELECT created_by FROM governance WHERE rule_id = ?", [rule_id]
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Rule not found.")
        if row[0] != NL_AGENT:
            raise HTTPException(status_code=403, detail="Only business-authored rules can be deleted.")
        db.execute("DELETE FROM governance WHERE rule_id = ?", [rule_id])
    return {"rule_id": rule_id, "deleted": True}


@app.get("/catalog")
def catalog() -> dict[str, Any]:
    """INFORMATION_SCHEMA-style catalog from the active data source."""
    ensure_data_loaded()
    kind = os.environ.get("DATA_SOURCE", "mock").strip().lower()
    label = "databricks" if kind in {"databricks", "prod", "production"} else "mock"
    return {"data_source": label, "tables": catalog_columns()}


@app.get("/llm-status")
def llm_status_endpoint() -> dict[str, Any]:
    """Whether the OpenRouter model is configured (UI badge + diagnostics)."""
    return llm_status()


@app.post("/llm/model", dependencies=[Depends(require_auth)])
def llm_set_model(request: ModelRequest) -> dict[str, Any]:
    """Switch the active OpenRouter model (no restart needed)."""
    try:
        active = set_model(request.model)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"active_model": active}


@app.post("/ask")
def ask(request: AskRequest) -> dict[str, Any]:
    """Ask Anything: natural-language, read-only Q&A over routing/BOM data.

    The OpenRouter model writes a SELECT, the strong read-only gate validates it,
    the DataSource runs it, and the model phrases a one-line answer. Read-only end
    to end — no mutation path exists.
    """
    ensure_data_loaded()
    catalog = catalog_columns()
    col_types = catalog_with_types()
    history = [turn.model_dump() for turn in request.history]
    # Only a relevant slice of the catalog is sent to the model (speed); the full
    # catalog still governs validation in validate_query.
    model_catalog = select_relevant_columns(request.question, catalog, history)
    # Pass only the types for the columns actually sent to the model.
    model_types = {
        table: {col: col_types.get(table, {}).get(col, "") for col in cols}
        for table, cols in model_catalog.items()
    }
    try:
        raw_sql = generate_sql(request.question, model_catalog, history, model_types)
    except AskError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    try:
        safe_sql = validate_query(raw_sql)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        raise HTTPException(status_code=400, detail={"message": detail, "generated_sql": raw_sql}) from exc

    try:
        rows = data_source().rows(safe_sql)
    except DataSourceError as exc:
        # Many failures are model SQL-quality errors (type/binder). Give the model
        # one chance to repair the query using the real DuckDB error message.
        try:
            raw_sql = repair_sql(request.question, raw_sql, str(exc), model_catalog, model_types)
            safe_sql = validate_query(raw_sql)
            rows = data_source().rows(safe_sql)
        except AskError as repair_exc:
            raise HTTPException(status_code=503, detail=str(repair_exc)) from repair_exc
        except HTTPException as repair_exc:
            detail = repair_exc.detail if isinstance(repair_exc.detail, str) else str(repair_exc.detail)
            raise HTTPException(status_code=400, detail={"message": detail, "generated_sql": raw_sql}) from repair_exc
        except DataSourceError as repair_exc:
            raise HTTPException(status_code=502, detail=f"Data source error: {repair_exc}") from repair_exc

    columns = list(rows[0].keys()) if rows else []
    return {
        "question": request.question,
        "answer": summarize(request.question, rows, raw_sql.strip()),
        "sql": raw_sql.strip(),
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "source": "openrouter",
        "model": llm_status().get("model"),
    }


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, default=str)}\n\n"


@app.post("/ask/stream")
def ask_stream(request: AskRequest) -> StreamingResponse:
    """Streaming Ask Anything: emits Server-Sent Events for live progress.

    Stages (interpreting → writing_sql → running → answering) and the answer
    tokens stream as they happen, so the UI shows what is going on and the answer
    appears immediately instead of after one long blocking wait.
    """
    ensure_data_loaded()
    catalog = catalog_columns()
    col_types = catalog_with_types()
    history = [turn.model_dump() for turn in request.history]
    model_catalog = select_relevant_columns(request.question, catalog, history)
    model_types = {
        table: {col: col_types.get(table, {}).get(col, "") for col in cols}
        for table, cols in model_catalog.items()
    }
    question = request.question

    def stages():
        yield _sse({"type": "stage", "stage": "interpreting", "label": "Reading your question"})

        # 1) Write SQL.
        yield _sse({"type": "stage", "stage": "writing_sql", "label": "Writing the SQL query"})
        try:
            raw_sql = generate_sql(question, model_catalog, history, model_types)
        except AskError as exc:
            yield _sse({"type": "error", "message": str(exc)})
            yield _sse({"type": "done"})
            return
        yield _sse({"type": "sql", "sql": raw_sql.strip()})

        # 2) Validate + run, with one repair round on a DB error.
        yield _sse({"type": "stage", "stage": "running", "label": "Running the query on your data"})
        try:
            rows = data_source().rows(validate_query(raw_sql))
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
            yield _sse({"type": "error", "message": detail, "generated_sql": raw_sql.strip()})
            yield _sse({"type": "done"})
            return
        except DataSourceError as exc:
            yield _sse({"type": "stage", "stage": "repairing", "label": "Fixing the query and retrying"})
            try:
                raw_sql = repair_sql(question, raw_sql, str(exc), model_catalog, model_types)
                yield _sse({"type": "sql", "sql": raw_sql.strip()})
                rows = data_source().rows(validate_query(raw_sql))
            except (AskError, HTTPException, DataSourceError) as repair_exc:
                message = repair_exc.detail if isinstance(getattr(repair_exc, "detail", None), str) else str(repair_exc)
                yield _sse({"type": "error", "message": message, "generated_sql": raw_sql.strip()})
                yield _sse({"type": "done"})
                return

        columns = list(rows[0].keys()) if rows else []
        yield _sse({"type": "rows", "columns": columns, "rows": rows, "row_count": len(rows)})

        # 3) Stream the natural-language answer.
        yield _sse({"type": "stage", "stage": "answering", "label": "Writing the answer"})
        answer_parts: list[str] = []
        for piece in summarize_stream(question, rows, raw_sql.strip()):
            answer_parts.append(piece)
            yield _sse({"type": "answer_delta", "text": piece})

        yield _sse(
            {
                "type": "result",
                "question": question,
                "answer": "".join(answer_parts).strip(),
                "sql": raw_sql.strip(),
                "columns": columns,
                "rows": rows,
                "row_count": len(rows),
                "source": "openrouter",
                "model": llm_status().get("model"),
            }
        )
        yield _sse({"type": "done"})

    return StreamingResponse(
        stages(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@app.post("/run-rule/{rule_id}", dependencies=[Depends(require_auth)])
def run_one(rule_id: str) -> dict[str, Any]:
    ensure_data_loaded()
    sync_governance()
    rule = next((r for r in get_all_rules() if r.id == rule_id), None)
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    return run_rule(rule)


def _run_all_sync() -> dict[str, Any]:
    global last_report, _run_history
    ensure_data_loaded()
    sync_governance()
    active = [r for r in get_all_rules() if r.active]
    _alog("info", f"Validation run started — {len(active)} active rule(s)")
    results = [run_rule(rule) for rule in active]
    last_report = build_report(results)
    _run_history.append({
        "ts": datetime.now(timezone.utc).isoformat(),
        "rules_run": len(active),
        "total_issues": last_report["summary"]["total"],
        "critical": last_report["summary"]["critical"],
        "warning": last_report["summary"]["warning"],
    })
    if len(_run_history) > 20:
        _run_history.pop(0)
    _alog(
        "ok",
        f"Validation complete — {last_report['summary']['total']} issue(s) "
        f"({last_report['summary']['critical']} critical, {last_report['summary']['warning']} warning)",
        total=last_report["summary"]["total"],
        critical=last_report["summary"]["critical"],
    )
    return last_report

def _do_run_all(job_id: str):
    try:
        report = _run_all_sync()
        _RUN_JOBS[job_id] = {"status": "completed", "report": report}
    except Exception as exc:
        _RUN_JOBS[job_id] = {"status": "failed", "error": str(exc)}

@app.post("/run-all", dependencies=[Depends(require_auth)])
def run_all(background_tasks: BackgroundTasks) -> dict[str, Any]:
    job_id = str(uuid.uuid4())
    _RUN_JOBS[job_id] = {"status": "running"}
    background_tasks.add_task(_do_run_all, job_id)
    return {"job_id": job_id, "status": "running"}

@app.get("/status/{job_id}")
def run_status(job_id: str) -> dict[str, Any]:
    if job_id not in _RUN_JOBS:
        raise HTTPException(status_code=404, detail="Job not found")
    return _RUN_JOBS[job_id]


@app.get("/governance")
def governance() -> dict[str, Any]:
    ensure_data_loaded()
    rules = get_all_rules()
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
        row["confidence"] = row.get("confidence") or ("medium" if row.get("created_by") == "nl_rule_agent" else "high")
        row["automation_risk"] = row.get("automation_risk") or ("medium" if row.get("created_by") == "nl_rule_agent" else "low")
        row["example_issue"] = row.get("example_issue") or "A source row violates the rule condition."
        row["quality_warnings"] = [w for w in quality["warnings"] if row["rule_id"] in w.get("rule_ids", [])]
    return {"rules": rows, "quality": quality}


@app.post("/simulate-scheduled-run", dependencies=[Depends(require_auth)])
def simulate_scheduled_run() -> dict[str, Any]:
    report_data = _run_all_sync()
    return {
        "scheduled_time": "Monday 08:00",
        "total_rules_executed": len([r for r in get_all_rules() if r.active]),
        "total_issues": report_data["summary"]["total"],
        "critical_count": report_data["summary"]["critical"],
        "warning_count": report_data["summary"]["warning"],
        "generated_report": report_data,
    }


@app.get("/report")
def report(skip: int = 0, limit: int = 100) -> dict[str, Any]:
    if REPORT_PATH.exists():
        data = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
    else:
        data = last_report
    issues = data.get("issues", [])
    data["issues"] = issues[skip : skip + limit]
    data["pagination"] = {"skip": skip, "limit": limit, "total": len(issues)}
    return data


@app.get("/admin", response_class=HTMLResponse)
async def serve_admin():
    html_path = Path(__file__).parent / "admin.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/api/admin/stats")
def admin_stats() -> dict[str, Any]:
    all_rules: list[Rule] = []
    try:
        all_rules = get_all_rules()
    except Exception:
        pass
    rule_counts = {
        "total": len(all_rules),
        "active": sum(1 for r in all_rules if r.active),
        "critical": sum(1 for r in all_rules if r.severity == "critical"),
        "warning": sum(1 for r in all_rules if r.severity == "warning"),
    }
    kind = os.environ.get("DATA_SOURCE", "mock").strip().lower()
    return {
        "data_source": "databricks" if kind in {"databricks", "prod", "production"} else "mock",
        "llm": llm_status(),
        "rule_counts": rule_counts,
        "last_run": _run_history[-1] if _run_history else None,
        "run_history": _run_history[-10:],
        "log_entries": list(_admin_log)[-100:],
        "active_sse_clients": 0,
    }


@app.get("/api/admin/stream")
async def admin_stream():
    """Server-Sent Events — pushes new admin log entries as they arrive (poll-based, thread-safe)."""
    async def event_generator():
        snapshot = list(_admin_log)
        for entry in snapshot[-50:]:
            yield f"data: {json.dumps(entry, default=str)}\n\n"
        last_seq = snapshot[-1]["seq"] if snapshot else -1
        while True:
            await asyncio.sleep(0.5)
            for entry in list(_admin_log):
                if entry["seq"] > last_seq:
                    yield f"data: {json.dumps(entry, default=str)}\n\n"
                    last_seq = entry["seq"]

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@app.get("/suggested-rules")
def suggested_rules() -> list[dict]:
    """Return 5 curated rule suggestions for the UI demo."""
    return [
        {
            "id": "suggest_missing_work_center",
            "name": "Missing work center assignment",
            "category": "routing",
            "severity_hint": "critical",
            "description": "Routing operations must have a work center assigned. Missing assignments break capacity planning.",
            "rule_text": "Flag all routing operations where the work center object ID is missing or blank",
        },
        {
            "id": "suggest_zero_component_qty",
            "name": "BOM component with zero quantity",
            "category": "bom",
            "severity_hint": "critical",
            "description": "A BOM component with zero or missing quantity will be ignored in MRP, causing material shortages.",
            "rule_text": "Find all BOM components where the component quantity is zero, negative, or missing",
        },
        {
            "id": "suggest_missing_uom",
            "name": "BOM component missing unit of measure",
            "category": "bom",
            "severity_hint": "critical",
            "description": "Every BOM component must have a unit of measure. Missing UoM breaks procurement and costing.",
            "rule_text": "Find BOM items where the component unit of measure is blank or missing",
        },
        {
            "id": "suggest_excessive_scrap",
            "name": "Unusually high scrap percentage",
            "category": "bom",
            "severity_hint": "warning",
            "description": "Component scrap percentages above 50% are almost always data entry errors and inflate material costs.",
            "rule_text": "Flag BOM components where the component scrap percentage is greater than 50",
        },
        {
            "id": "suggest_zero_standard_values",
            "name": "Operations with all zero standard times",
            "category": "routing",
            "severity_hint": "warning",
            "description": "Operations with no standard times (VGW01, VGW02, VGW03 all zero) are invisible to capacity planning and costing.",
            "rule_text": "Flag routing operations where all three standard values VGW01, VGW02, and VGW03 are zero and the operation is not a final inspection",
        },
    ]


@app.get("/report/export")
def export_report() -> StreamingResponse:
    report_data = report()
    output = io.StringIO()
    fields = [
        "rule_name",
        "severity",
        "material",
        "routing_group",
        "operation",
        "bom_component",
        "wrong_value",
        "expected_logic",
        "source_fields",
        "recommended_action",
    ]
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    for issue in report_data.get("issues", []):
        writer.writerow(
            {
                "rule_name": issue.get("rule_name", ""),
                "severity": issue.get("severity", ""),
                "material": issue.get("material_number") or issue.get("material", ""),
                "routing_group": issue.get("routing_group") or issue.get("routing_or_bom", ""),
                "operation": issue.get("operation_number", ""),
                "bom_component": issue.get("bom_component", ""),
                "wrong_value": issue.get("wrong_value", ""),
                "expected_logic": issue.get("expected_logic", ""),
                "source_fields": " / ".join(issue.get("source_fields", [])),
                "recommended_action": issue.get("recommended_action", ""),
            }
        )
    output.seek(0)
    headers = {"Content-Disposition": 'attachment; filename="routing_guard_report.csv"'}
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv", headers=headers)
