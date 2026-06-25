from __future__ import annotations

import json
import shutil

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import backend.main as main


@pytest.fixture(scope="session")
def template_db_path(tmp_path_factory):
    # Create a session-scoped temp directory to load and populate data once
    session_tmp = tmp_path_factory.mktemp("session_db")
    db_path = session_tmp / "template.duckdb"
    
    original_db_path = main.DB_PATH
    main.DB_PATH = db_path
    try:
        # Load the data once
        main.auto_load_data()
        main.sync_governance()
    finally:
        main.DB_PATH = original_db_path
        
    return db_path


@pytest.fixture()
def client(tmp_path, template_db_path, monkeypatch):
    # Copy the populated template database to a test-isolated path
    test_db_path = tmp_path / "test_validation.duckdb"
    shutil.copy(template_db_path, test_db_path)
    
    # Invalidate schema cache so the test uses the fresh file
    main._SCHEMA_CACHE.clear()
    
    monkeypatch.setattr(main, "DB_PATH", test_db_path)
    monkeypatch.setattr(main, "REPORT_PATH", tmp_path / "test_report.json")
    # Force the deterministic keyword path so tests never call the OpenRouter
    # cloud. The LLM path is exercised separately by mocking.
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_DISABLED", "1")
    monkeypatch.setenv("DATA_SOURCE", "mock")
    # Isolate auth + rate-limit state between tests (both are process-global).
    monkeypatch.delenv("APP_API_KEY", raising=False)
    main._RATE_BUCKET.clear()
    with TestClient(main.app) as test_client:
        yield test_client


def test_select_only_sql_safety_allows_select(client):
    safe = main.validate_sql("SELECT Material_MAPL_MATNR FROM routing", "routing", ["Material_MAPL_MATNR"])
    assert safe.lower().startswith("select * from")


def test_mutation_sql_blocked(client):
    with pytest.raises(HTTPException):
        main.validate_sql("DELETE FROM routing WHERE 1=1", "routing", [])


def test_schema_parser():
    parsed = main.parse_column("Number_of_employees_PLPO_ANZMA")
    assert parsed["description"] == "Number of employees"
    assert parsed["sap_table"] == "PLPO"
    assert parsed["sap_field"] == "ANZMA"
    assert parsed["inferred_area"] == "Routing operation"


def test_five_builtin_rules_still_work(client):
    for rule in main.RULES:
        response = client.post(f"/run-rule/{rule.id}")
        assert response.status_code == 200
        payload = response.json()
        assert payload["rule"]["id"] == rule.id
        assert "issues" in payload


def test_generated_rules_return_valid_sql(client):
    generated = [rule for rule in main.get_all_rules() if rule.generated]
    if not generated:
        # If all generated rules are deduplicated, create a mock one for testing
        from backend.main import Rule
        generated = [
            Rule(
                id="AGENT_TEST_RULE",
                name="Test Rule",
                severity="warning",
                table="routing",
                explanation="Test",
                sql="SELECT Material_MAPL_MATNR AS material, Group_PLPO_PLNNR AS routing_group, Activity_PLPO_VORNR AS operation_number, NULL AS bom_component, CAST(Number_of_employees_PLPO_ANZMA AS VARCHAR) AS wrong_value, 'Number_of_employees_PLPO_ANZMA' AS source_field FROM routing WHERE 1=2",
                columns=["Number_of_employees_PLPO_ANZMA"],
                generated=True
            )
        ]
    for rule in generated:
        safe = main.validate_sql(rule.sql, rule.table, rule.columns)
        assert "LIMIT 500" in safe


def test_governance_endpoint_works(client):
    response = client.get("/governance")
    assert response.status_code == 200
    payload = response.json()
    assert payload["rules"]
    assert "quality" in payload


import time

def test_run_all_returns_report(client):
    response = client.post("/run-all")
    assert response.status_code == 200
    payload = response.json()
    assert "job_id" in payload
    assert payload["status"] == "running"
    
    job_id = payload["job_id"]
    for _ in range(50):
        res = client.get(f"/status/{job_id}")
        assert res.status_code == 200
        job_payload = res.json()
        if job_payload["status"] == "completed":
            assert job_payload["report"]["summary"]["total"] >= 0
            assert "issues" in job_payload["report"]
            break
        time.sleep(0.1)
    else:
        assert False, "Job did not complete in time"

def test_simulated_scheduled_run(client):
    response = client.post("/simulate-scheduled-run")
    assert response.status_code == 200
    payload = response.json()
    assert payload["scheduled_time"] == "Monday 08:00"
    assert payload["total_rules_executed"] >= 5


def test_natural_language_rule_creation(client):
    response = client.post(
        "/generate-rule-from-text",
        json={"rule_text": "Find routing operations where final inspection has zero employees or zero time"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["rule_id"].startswith("NL_")
    assert payload["saved"] is True
    assert payload["source_fields"]
    assert "SELECT" in payload["sql"].upper()
    assert "preview_rows" in payload


def test_invalid_natural_language_rule_text(client):
    response = client.post("/generate-rule-from-text", json={"rule_text": "check stuff"})
    assert response.status_code == 400


def test_unsafe_natural_language_rule_text_blocked(client):
    response = client.post("/generate-rule-from-text", json={"rule_text": "Delete bad routing rows from SAP"})
    assert response.status_code == 400
    assert "unsafe" in response.text.lower()


def test_natural_language_generated_sql_is_select_only(client):
    response = client.post(
        "/generate-rule-from-text",
        json={"rule_text": "Find BOM component quantity that is negative"},
    )
    assert response.status_code == 200
    payload = response.json()
    safe_sql = main.validate_sql(payload["sql"], "bom", payload["source_fields"])
    assert safe_sql.lower().startswith("select * from")


def test_natural_language_rule_is_stored_in_governance(client):
    created = client.post(
        "/generate-rule-from-text",
        json={"rule_text": "Find BOM components where scrap is zero or missing"},
    ).json()
    governance = client.get("/governance").json()
    matches = [rule for rule in governance["rules"] if rule["rule_id"] == created["rule_id"]]
    assert matches
    assert matches[0]["created_by"] == "nl_rule_agent"
    # New business rules start as drafts and must be approved before they run.
    assert matches[0]["status"] == "draft"
    assert created["status"] == "draft"


def test_natural_language_rule_appears_in_run_all_after_activation(client):
    created = client.post(
        "/generate-rule-from-text",
        json={"rule_text": "Find routing operations where final inspection has zero employees or zero time"},
    ).json()
    
    job_id = client.post("/run-all").json()["job_id"]
    while True:
        res = client.get(f"/status/{job_id}").json()
        if res["status"] == "completed":
            assert created["rule_id"] not in res["report"]["groups"]
            break
        time.sleep(0.1)
    activated = client.post(f"/rules/{created['rule_id']}/activate")
    assert activated.status_code == 200
    job_id2 = client.post("/run-all").json()["job_id"]
    while True:
        res2 = client.get(f"/status/{job_id2}").json()
        if res2["status"] == "completed":
            report = res2["report"]
            break
        time.sleep(0.1)
    assert created["rule_id"] in report["groups"]


def test_demo_reset_clears_natural_language_rules_and_report(client):
    client.post(
        "/generate-rule-from-text",
        json={"rule_text": "Find routing operations where final inspection has zero employees or zero time"},
    )
    reset = client.post("/demo-reset")
    assert reset.status_code == 200
    payload = reset.json()
    assert payload["natural_language_rules"] == 0
    assert payload["active_rules"] == 25
    governance = client.get("/governance").json()
    assert not [rule for rule in governance["rules"] if rule["created_by"] == "nl_rule_agent"]
    report = client.get("/report").json()
    assert report["summary"]["total"] == 0


def test_export_report_csv(client):
    client.post("/run-all")
    response = client.get("/report/export")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    text = response.text
    assert "rule_name,severity,material,routing_group,operation,bom_component" in text
    assert "recommended_action" in text


def test_confidence_and_risk_fields(client):
    payload = client.get("/rules").json()
    assert payload
    for rule in payload:
        assert rule["confidence"] in {"high", "medium", "low"}
        assert rule["automation_risk"] in {"low", "medium", "high"}
    governance = client.get("/governance").json()
    assert all(rule["confidence"] for rule in governance["rules"])
    assert all(rule["automation_risk"] for rule in governance["rules"])


def test_helpful_invalid_natural_language_messages(client):
    vague = client.post("/generate-rule-from-text", json={"rule_text": "check stuff"})
    assert vague.status_code == 400
    assert "too vague" in vague.text.lower()
    unsafe = client.post("/generate-rule-from-text", json={"rule_text": "Update SAP routing employee count"})
    assert unsafe.status_code == 400
    assert "unsafe" in unsafe.text.lower()
    setup = client.post("/generate-rule-from-text", json={"rule_text": "Find setup time that is missing"})
    assert setup.status_code == 400
    assert "setup time" in setup.text.lower()


def test_run_all_after_demo_reset(client):
    client.post(
        "/generate-rule-from-text",
        json={"rule_text": "Find routing operations where final inspection has zero employees or zero time"},
    )
    client.post("/demo-reset")
    job_id = client.post("/run-all").json()["job_id"]
    while True:
        res = client.get(f"/status/{job_id}").json()
        if res["status"] == "completed":
            assert res["report"]["summary"]["total"] >= 0
            payload = res["report"]
            break
        time.sleep(0.1)
    assert not [rule_id for rule_id in payload["groups"] if rule_id.startswith("NL_")]


# --- DataSource layer ------------------------------------------------------

def test_datasource_returns_databricks_shaped_envelope(client):
    source = main.data_source()
    envelope = source.execute("SELECT 1 AS one")
    assert envelope["status"]["state"] == "SUCCEEDED"
    assert envelope["manifest"]["schema"]["columns"][0]["name"] == "one"
    assert envelope["result"]["data_array"] == [[1]]


def test_datasource_catalog_lists_real_columns(client):
    catalog = main.catalog_columns()
    assert "Number_of_employees_PLPO_ANZMA" in catalog["routing"]
    assert "Component_Quantity_STPO_MENGE" in catalog["bom"]


def test_catalog_endpoint(client):
    response = client.get("/catalog")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data_source"] == "mock"
    assert payload["tables"]["bom"]


def test_llm_status_reports_disabled_in_tests(client):
    response = client.get("/llm-status")
    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] is False
    assert payload["provider"] == "openrouter"


# --- Rule compiler + catalog validation -----------------------------------

def test_compiler_rejects_hallucinated_column():
    from backend.agents.rule_compiler import CompileError, compile_spec

    catalog = {"routing": ["Number_of_employees_PLPO_ANZMA"], "bom": []}
    spec = {"table": "routing", "field": "Totally_Made_Up_COL", "operator": "is_zero", "intent": "x"}
    with pytest.raises(CompileError):
        compile_spec(spec, catalog)


def test_compiler_builds_select_only_sql():
    from backend.agents.rule_compiler import compile_spec

    catalog = {"routing": [], "bom": ["Material_MAST_MATNR", "Bill_of_Material_STPO_STLNR", "Component_STPO_IDNRK", "Component_Quantity_STPO_MENGE"]}
    spec = {"table": "bom", "field": "Component_Quantity_STPO_MENGE", "operator": "is_negative", "intent": "neg qty"}
    rule = compile_spec(spec, catalog)
    assert rule["sql"].strip().upper().startswith("SELECT")
    assert rule["rule_id"].startswith("NL_")
    assert rule["source_fields"] == ["Component_Quantity_STPO_MENGE"]


def test_compiler_unknown_operator_rejected():
    from backend.agents.rule_compiler import CompileError, compile_spec

    catalog = {"routing": ["Number_of_employees_PLPO_ANZMA"], "bom": []}
    spec = {"table": "routing", "field": "Number_of_employees_PLPO_ANZMA", "operator": "drop_table", "intent": "x"}
    with pytest.raises(CompileError):
        compile_spec(spec, catalog)


# --- OpenRouter LLM path (mocked, no real API call) -------------------------

def test_llm_spec_path_used_when_model_returns_valid_json(client, monkeypatch):
    from backend.agents import spec_extractor

    def fake_llm(text):
        return {
            "table": "bom",
            "field": "Component_Quantity_STPO_MENGE",
            "operator": "is_negative",
            "severity": "critical",
        }

    monkeypatch.setattr(spec_extractor, "_llm_spec", fake_llm)
    rule, meta = spec_extractor.build_rule("flag negative component quantities", main.catalog_columns())
    assert meta["source"] == "openrouter"
    assert rule["table"] == "bom"
    assert rule["sql"].strip().upper().startswith("SELECT")


def test_llm_hallucination_falls_back_to_keyword(client, monkeypatch):
    from backend.agents import spec_extractor

    def bad_llm(text):
        return {"table": "bom", "field": "Nonexistent_COL", "operator": "is_zero"}

    monkeypatch.setattr(spec_extractor, "_llm_spec", bad_llm)
    # Keyword path can still build this from the text, proving safe fallback.
    rule, meta = spec_extractor.build_rule("Find BOM component quantity that is negative", main.catalog_columns())
    assert meta["source"] == "keyword"
    assert rule["table"] == "bom"


# --- Ask Anything (read-only NL Q&A) ---------------------------------------

def test_ask_returns_503_when_llm_disabled(client):
    response = client.post("/ask", json={"question": "How many BOM components have negative quantity?"})
    assert response.status_code == 503
    assert "openrouter" in response.text.lower()


def test_ask_history_context_includes_prior_turns():
    from backend.agents.ask_agent import _history_context

    ctx = _history_context([{"question": "count negative qty", "sql": "SELECT COUNT(*) FROM bom"}])
    assert "count negative qty" in ctx
    assert "SELECT COUNT(*) FROM bom" in ctx
    assert _history_context([]) == ""
    assert _history_context(None) == ""


def test_ask_forwards_history_to_generate_sql(client, monkeypatch):
    captured = {}

    def fake_generate(question, catalog=None, history=None, types=None):
        captured["history"] = history
        return "SELECT Material_MAST_MATNR FROM bom LIMIT 5"

    monkeypatch.setattr(main, "generate_sql", fake_generate)
    monkeypatch.setattr(main, "summarize", lambda question, rows, sql=None: "ok")
    response = client.post(
        "/ask",
        json={"question": "only critical", "history": [{"question": "list issues", "sql": "SELECT 1"}]},
    )
    assert response.status_code == 200
    assert captured["history"] == [{"question": "list issues", "sql": "SELECT 1"}]


def test_strip_sql_handles_think_prose_and_fences():
    from backend.agents.ask_agent import _strip_sql

    # <think> reasoning block then a fenced query.
    raw = "<think>let me work it out</think>\n```sql\nSELECT 1 AS n FROM routing LIMIT 5;\n```"
    assert _strip_sql(raw).lower().startswith("select 1 as n from routing")

    # Prose preamble with no fences.
    raw2 = "Sure, here is the query you asked for:\nSELECT COUNT(*) FROM bom LIMIT 10"
    assert _strip_sql(raw2).lower().startswith("select count(*) from bom")

    # Only the first statement is kept.
    raw3 = "WITH x AS (SELECT 1) SELECT * FROM x LIMIT 1; DROP TABLE routing;"
    cleaned = _strip_sql(raw3)
    assert "drop" not in cleaned.lower()


def test_validate_query_caps_oversized_limit(client):
    safe = main.validate_query("SELECT Material_MAPL_MATNR FROM routing LIMIT 100000")
    # The model's huge limit must be bounded by an outer cap.
    assert "ask_scope" in safe
    assert "LIMIT 200" in safe.upper()


def test_validate_query_keeps_reasonable_limit(client):
    safe = main.validate_query("SELECT Material_MAPL_MATNR FROM routing LIMIT 5")
    # A small explicit limit is left untouched (no wrapper added).
    assert "ask_scope" not in safe
    assert safe.upper().rstrip().endswith("LIMIT 5")


def test_validate_query_blocks_mutation(client):
    with pytest.raises(HTTPException):
        main.validate_query("DELETE FROM routing WHERE 1=1")


def test_validate_query_forces_limit(client):
    safe = main.validate_query("SELECT Material_MAPL_MATNR FROM routing")
    assert "LIMIT" in safe.upper()


def test_validate_query_rejects_unknown_table(client):
    with pytest.raises(HTTPException):
        main.validate_query("SELECT * FROM secret_table")


def test_validate_query_rejects_unknown_column(client):
    with pytest.raises(HTTPException):
        main.validate_query("SELECT totally_made_up_column FROM routing")


def test_ask_with_mocked_model_returns_rows(client, monkeypatch):
    monkeypatch.setattr(
        main,
        "generate_sql",
        lambda question, catalog=None, history=None, types=None: "SELECT Material_MAST_MATNR FROM bom WHERE TRY_CAST(Component_Quantity_STPO_MENGE AS DOUBLE) < 0 LIMIT 5",
    )
    monkeypatch.setattr(main, "summarize", lambda question, rows, sql=None: f"{len(rows)} components have negative quantity.")
    response = client.post("/ask", json={"question": "Which BOM components have negative quantity?"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "openrouter"
    assert "answer" in payload
    assert payload["sql"].upper().startswith("SELECT")
    assert payload["row_count"] == len(payload["rows"])


def test_select_relevant_columns_trims_and_keeps_core(client):
    from backend.agents.ask_agent import select_relevant_columns

    catalog = main.catalog_columns()
    trimmed = select_relevant_columns("how many routing operations have zero employees", catalog, [])
    assert len(trimmed["routing"]) < len(catalog["routing"])
    assert len(trimmed["routing"]) <= 60
    assert "Number_of_employees_PLPO_ANZMA" in trimmed["routing"]
    assert "Material_MAST_MATNR" in trimmed["bom"]


def test_ask_stream_emits_stages_and_result(client, monkeypatch):
    monkeypatch.setattr(
        main,
        "generate_sql",
        lambda question, catalog=None, history=None, types=None: "SELECT Material_MAST_MATNR FROM bom WHERE TRY_CAST(Component_Quantity_STPO_MENGE AS DOUBLE) < 0 LIMIT 5",
    )
    monkeypatch.setattr(main, "summarize_stream", lambda question, rows, sql=None: iter(["2 ", "components ", "negative."]))

    events = []
    with client.stream("POST", "/ask/stream", json={"question": "negative components?"}) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        buffer = ""
        for chunk in response.iter_text():
            buffer += chunk
            while "\n\n" in buffer:
                block, buffer = buffer.split("\n\n", 1)
                line = next((l for l in block.split("\n") if l.startswith("data:")), None)
                if line:
                    events.append(json.loads(line[5:].strip()))

    types = [e["type"] for e in events]
    assert types[0] == "stage"
    assert "sql" in types
    assert "rows" in types
    assert types.count("answer_delta") == 3
    assert types[-1] == "done"
    result = next(e for e in events if e["type"] == "result")
    assert result["answer"] == "2 components negative."
    assert result["row_count"] == len(result["rows"])


def test_ask_invalid_sql_from_model_returns_400(client, monkeypatch):
    monkeypatch.setattr(main, "generate_sql", lambda question, catalog=None, history=None, types=None: "SELECT made_up_column FROM routing")
    response = client.post("/ask", json={"question": "anything"})
    assert response.status_code == 400
    assert response.json()["detail"]["generated_sql"] == "SELECT made_up_column FROM routing"


# --- OpenRouter model selection --------------------------------------------

def test_set_active_model(client):
    from backend.agents import llm

    original = llm.get_model()
    try:
        response = client.post("/llm/model", json={"model": "openai/gpt-oss-20b:free"})
        assert response.status_code == 200
        assert response.json()["active_model"] == "openai/gpt-oss-20b:free"
        assert llm.get_model() == "openai/gpt-oss-20b:free"
    finally:
        llm.set_model(original)


def test_set_empty_model_rejected(client):
    response = client.post("/llm/model", json={"model": "   "})
    assert response.status_code == 400


def test_llm_default_model_is_free_chat(client):
    from backend.agents import llm

    assert llm.get_model() == "openai/gpt-oss-120b:free"


def test_chat_raises_when_disabled(monkeypatch):
    from backend.agents import llm

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_DISABLED", "1")
    with pytest.raises(llm.LLMError):
        llm.chat("system", "user")


# --- Rule governance: drafts, approval, versioning, delete -----------------

def _create(client, text, author="business_user"):
    return client.post("/generate-rule-from-text", json={"rule_text": text, "author": author})


def test_new_rule_is_draft_with_author(client):
    res = _create(client, "Find BOM component quantity that is negative", author="alice").json()
    assert res["status"] == "draft"
    assert res["author"] == "alice"
    assert res["version"] == 1


def test_resubmitting_same_rule_bumps_version(client):
    text = "Find BOM component quantity that is negative"
    first = _create(client, text).json()
    second = _create(client, text).json()
    assert first["rule_id"] == second["rule_id"]
    assert second["version"] == 2


def test_duplicate_sql_from_different_text_is_rejected(client):
    _create(client, "Find BOM component quantity that is negative")
    dup = _create(client, "flag negative component quantity in bom")
    assert dup.status_code == 409
    assert "already exists" in dup.text.lower()


def test_activate_then_deactivate_rule(client):
    rid = _create(client, "Find BOM component quantity that is negative").json()["rule_id"]
    assert client.post(f"/rules/{rid}/activate").json()["status"] == "active"
    
    job_id = client.post("/run-all").json()["job_id"]
    while True:
        res = client.get(f"/status/{job_id}").json()
        if res["status"] == "completed":
            assert res["report"]["groups"].get(rid) is not None
            break
        time.sleep(0.1)
    assert client.post(f"/rules/{rid}/deactivate").json()["status"] == "inactive"
    job_id2 = client.post("/run-all").json()["job_id"]
    while True:
        res2 = client.get(f"/status/{job_id2}").json()
        if res2["status"] == "completed":
            report2 = res2["report"]
            break
        time.sleep(0.1)
    assert rid not in report2["groups"]


def test_delete_rule(client):
    rid = _create(client, "Find BOM component quantity that is negative").json()["rule_id"]
    assert client.delete(f"/rules/{rid}").json()["deleted"] is True
    governance = client.get("/governance").json()
    assert not [r for r in governance["rules"] if r["rule_id"] == rid]


def test_delete_unknown_rule_returns_404(client):
    assert client.delete("/rules/NL_DOES_NOT_EXIST").status_code == 404


def test_cannot_change_builtin_rule(client):
    # Built-in rules are not business-authored and must not be mutable here.
    assert client.post("/rules/ENDPRUEFUNG_ZERO_WORKLOAD/activate").status_code == 403
    assert client.delete("/rules/ENDPRUEFUNG_ZERO_WORKLOAD").status_code == 403


def test_max_nl_rule_cap(client, monkeypatch):
    monkeypatch.setattr(main, "MAX_NL_RULES", 1)
    assert _create(client, "Find BOM component quantity that is negative").status_code == 200
    capped = _create(client, "Find routing base quantity that is missing")
    assert capped.status_code == 400
    assert "limit reached" in capped.text.lower()


def test_api_key_required_when_configured(client, monkeypatch):
    monkeypatch.setenv("APP_API_KEY", "secret123")
    blocked = _create(client, "Find BOM component quantity that is negative")
    assert blocked.status_code == 401
    allowed = client.post(
        "/generate-rule-from-text",
        json={"rule_text": "Find BOM component quantity that is negative"},
        headers={"X-API-Key": "secret123"},
    )
    assert allowed.status_code == 200


def test_rate_limit_enforced(client, monkeypatch):
    monkeypatch.setattr(main, "RULE_RATE_LIMIT_PER_MIN", 1)
    monkeypatch.setattr(main, "_RATE_BUCKET", {})
    assert _create(client, "Find BOM component quantity that is negative").status_code == 200
    assert _create(client, "Find routing base quantity that is missing").status_code == 429


def test_auto_activate_env(client, monkeypatch):
    monkeypatch.setattr(main, "RULE_AUTO_ACTIVATE", True)
    res = _create(client, "Find BOM component quantity that is negative").json()
    assert res["status"] == "active"


# --- Keyword extractor robustness ------------------------------------------

def test_mentions_zero_ignores_embedded_digit():
    from backend.agents.spec_extractor import _mentions_zero

    assert _mentions_zero("zero employees")
    assert _mentions_zero("employees = 0")
    assert _mentions_zero("missing unit of measure")
    assert not _mentions_zero("operations with 100 employees")
    assert not _mentions_zero("year 2020 batch")


def test_keyword_inconsistency_builds_inconsistent_across(client):
    from backend.agents.spec_extractor import build_rule

    rule, meta = build_rule(
        "employee count is inconsistent across the same work center",
        main.catalog_columns(),
    )
    assert meta["source"] == "keyword"
    assert "inconsistent" in rule["sql"].lower() or "count(distinct" in rule["sql"].lower()
    assert set(rule["source_fields"]) == {"Number_of_employees_PLPO_ANZMA", "Object_ID_PLPO_ARBID"}


def test_llm_spec_extracts_json_from_fenced_content(monkeypatch):
    from backend.agents import spec_extractor

    monkeypatch.delenv("OPENROUTER_DISABLED", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    # Model ignores response_format and wraps JSON in a fence + prose.
    monkeypatch.setattr(
        spec_extractor,
        "chat",
        lambda system, user, as_json=False: 'Sure:\n```json\n{"table":"bom","field":"Component_Quantity_STPO_MENGE","operator":"is_negative"}\n```',
    )
    spec = spec_extractor._llm_spec("flag negative quantities")
    assert spec == {"table": "bom", "field": "Component_Quantity_STPO_MENGE", "operator": "is_negative"}
