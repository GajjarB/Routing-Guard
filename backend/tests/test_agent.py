from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import backend.main as main


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", tmp_path / "test_validation.duckdb")
    monkeypatch.setattr(main, "REPORT_PATH", tmp_path / "test_report.json")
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
