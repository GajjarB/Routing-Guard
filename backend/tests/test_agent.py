from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import backend.main as main


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", tmp_path / "test_validation.duckdb")
    monkeypatch.setattr(main, "REPORT_PATH", tmp_path / "test_report.json")
    # Force the deterministic keyword path so tests never depend on a running
    # Ollama instance. The Ollama path is exercised separately by mocking.
    monkeypatch.setenv("OLLAMA_DISABLED", "1")
    monkeypatch.setenv("DATA_SOURCE", "mock")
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
    assert generated
    for rule in generated:
        safe = main.validate_sql(rule.sql, rule.table, rule.columns)
        assert "LIMIT 500" in safe


def test_governance_endpoint_works(client):
    response = client.get("/governance")
    assert response.status_code == 200
    payload = response.json()
    assert payload["rules"]
    assert "quality" in payload


def test_run_all_returns_report(client):
    response = client.post("/run-all")
    assert response.status_code == 200
    payload = response.json()
    assert payload["summary"]["total"] >= 0
    assert "issues" in payload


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
    assert matches[0]["status"] == "active"


def test_natural_language_rule_appears_in_run_all(client):
    created = client.post(
        "/generate-rule-from-text",
        json={"rule_text": "Find routing operations where final inspection has zero employees or zero time"},
    ).json()
    report = client.post("/run-all").json()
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
    assert payload["active_rules"] == 11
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
    response = client.post("/run-all")
    assert response.status_code == 200
    payload = response.json()
    assert payload["summary"]["total"] >= 0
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
    assert response.json()["available"] is False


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


# --- Ollama path (mocked, no real model needed) ----------------------------

def test_ollama_spec_path_used_when_model_returns_valid_json(client, monkeypatch):
    from backend.agents import spec_extractor

    monkeypatch.setenv("OLLAMA_DISABLED", "0")

    def fake_ollama(text):
        return {
            "table": "bom",
            "field": "Component_Quantity_STPO_MENGE",
            "operator": "is_negative",
            "severity": "critical",
        }

    monkeypatch.setattr(spec_extractor, "_ollama_spec", fake_ollama)
    rule, meta = spec_extractor.build_rule("flag negative component quantities", main.catalog_columns())
    assert meta["source"] == "ollama"
    assert rule["table"] == "bom"
    assert rule["sql"].strip().upper().startswith("SELECT")


def test_ollama_hallucination_falls_back_to_keyword(client, monkeypatch):
    from backend.agents import spec_extractor

    monkeypatch.setenv("OLLAMA_DISABLED", "0")

    def bad_ollama(text):
        return {"table": "bom", "field": "Nonexistent_COL", "operator": "is_zero"}

    monkeypatch.setattr(spec_extractor, "_ollama_spec", bad_ollama)
    # Keyword path can still build this from the text, proving safe fallback.
    rule, meta = spec_extractor.build_rule("Find BOM component quantity that is negative", main.catalog_columns())
    assert meta["source"] == "keyword"
    assert rule["table"] == "bom"


# --- Ask Anything (read-only NL Q&A) ---------------------------------------

def test_ask_returns_503_when_ollama_disabled(client):
    response = client.post("/ask", json={"question": "How many BOM components have negative quantity?"})
    assert response.status_code == 503
    assert "ollama" in response.text.lower()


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
        lambda question, catalog=None: "SELECT Material_MAST_MATNR FROM bom WHERE TRY_CAST(Component_Quantity_STPO_MENGE AS DOUBLE) < 0 LIMIT 5",
    )
    monkeypatch.setattr(main, "summarize", lambda question, rows: f"{len(rows)} components have negative quantity.")
    response = client.post("/ask", json={"question": "Which BOM components have negative quantity?"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "ollama"
    assert "answer" in payload
    assert payload["sql"].upper().startswith("SELECT")
    assert payload["row_count"] == len(payload["rows"])


def test_ask_invalid_sql_from_model_returns_400(client, monkeypatch):
    monkeypatch.setattr(main, "generate_sql", lambda question, catalog=None: "SELECT made_up_column FROM routing")
    response = client.post("/ask", json={"question": "anything"})
    assert response.status_code == 400
    assert response.json()["detail"]["generated_sql"] == "SELECT made_up_column FROM routing"


# --- Ollama model selection + start ----------------------------------------

def test_ollama_models_endpoint_shape(client):
    response = client.get("/ollama/models")
    assert response.status_code == 200
    payload = response.json()
    assert "active_model" in payload
    assert "installed_models" in payload
    assert payload["active_model"]  # defaults to qwen2.5-coder:7b


def test_set_active_model(client):
    from backend.agents import spec_extractor

    original = spec_extractor.get_model()
    try:
        response = client.post("/ollama/model", json={"model": "llama3.1:8b"})
        assert response.status_code == 200
        assert response.json()["active_model"] == "llama3.1:8b"
        assert spec_extractor.get_model() == "llama3.1:8b"
    finally:
        spec_extractor.set_model(original)


def test_set_empty_model_rejected(client):
    response = client.post("/ollama/model", json={"model": "   "})
    assert response.status_code == 400


def test_start_ollama_missing_binary_returns_400(client, monkeypatch):
    from backend.agents.ollama_control import OllamaControlError

    def boom(models_path=None):
        raise OllamaControlError("Could not find 'ollama' on PATH.")

    monkeypatch.setattr(main, "start_ollama", boom)
    response = client.post("/ollama/start", json={})
    assert response.status_code == 400
    assert "ollama" in response.text.lower()


def test_ollama_auto_detect_shape(client):
    response = client.post("/ollama/auto-detect")
    assert response.status_code == 200
    payload = response.json()
    for key in ("executable", "models_dirs", "active_model", "installed_models", "running"):
        assert key in payload
    assert isinstance(payload["models_dirs"], list)


def test_auto_select_keeps_installed_current(monkeypatch):
    from backend.agents import ollama_control, spec_extractor

    original = spec_extractor.get_model()
    try:
        spec_extractor.set_model("mistral:latest")
        assert ollama_control.auto_select_model(["mistral:latest", "qwen2.5-coder:7b"]) == "mistral:latest"
        # When current is absent, prefer a coder model.
        spec_extractor.set_model("not-installed:1b")
        assert ollama_control.auto_select_model(["mistral:latest", "qwen2.5-coder:7b"]) == "qwen2.5-coder:7b"
    finally:
        spec_extractor.set_model(original)


def test_start_ollama_success(client, monkeypatch):
    monkeypatch.setattr(main, "start_ollama", lambda models_path=None: {"started": True, "ready": True})
    response = client.post("/ollama/start", json={"models_path": None})
    assert response.status_code == 200
    payload = response.json()
    assert payload["started"] is True
    assert "status" in payload
