from __future__ import annotations

import re
from typing import Any

import sqlglot
from sqlglot import exp


def _norm_sql(sql: str) -> str:
    return re.sub(r"\s+", " ", sql.strip().lower())


def _where(sql: str) -> str:
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.ParseError:
        return ""
    where = tree.find(exp.Where)
    return _norm_sql(where.sql(dialect="duckdb") if where else "")


def _result_aliases(sql: str) -> set[str]:
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.ParseError:
        return set()
    aliases: set[str] = set()
    for expr in tree.expressions:
        alias = expr.alias_or_name
        if alias:
            aliases.add(alias.lower())
    return aliases


def _opposite_conditions(a: str, b: str) -> bool:
    pairs = [("< 0", ">= 0"), ("> 0", "<= 0"), ("= 0", "<> 0"), (" is null", " is not null")]
    return any((left in a and right in b) or (right in a and left in b) for left, right in pairs)


def check_rules(rules: list[dict[str, Any]], known_columns: set[str] | None = None) -> dict[str, Any]:
    warnings: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    by_sql: dict[str, str] = {}

    for rule in rules:
        rule_id = rule.get("id") or rule.get("rule_id")
        source_fields = rule.get("columns") or rule.get("source_fields") or []
        sql = rule.get("sql", "")

        if rule_id in by_id:
            warnings.append({"type": "duplicate_rule_id", "rule_ids": [by_id[rule_id]["rule_id"], rule_id], "message": "Duplicate rule id."})
        by_id[rule_id] = {"rule_id": rule_id}

        norm = _norm_sql(sql)
        if norm in by_sql:
            warnings.append({"type": "duplicate_sql", "rule_ids": [by_sql[norm], rule_id], "message": "Rules have same SQL meaning after whitespace normalization."})
        by_sql[norm] = rule_id

        if not source_fields:
            warnings.append({"type": "missing_source_fields", "rule_ids": [rule_id], "message": "Rule has no source fields."})

        if not (rule.get("explanation") or rule.get("description") or rule.get("business_impact")):
            warnings.append({"type": "missing_business_explanation", "rule_ids": [rule_id], "message": "Rule has no business explanation."})

        try:
            tree = sqlglot.parse_one(sql, read="duckdb")
            if tree.find(exp.Select) is None:
                warnings.append({"type": "invalid_sql", "rule_ids": [rule_id], "message": "Rule is not a SELECT query."})
            if known_columns is not None:
                aliases = {a.alias for a in tree.find_all(exp.Alias) if a.alias}
                unknown = sorted({c.name for c in tree.find_all(exp.Column) if c.name not in known_columns and c.name not in aliases})
                if unknown:
                    warnings.append({"type": "unknown_columns", "rule_ids": [rule_id], "message": f"Unknown columns: {unknown}"})
            where = _where(sql)
            if len(where) < 12 and " limit " not in norm:
                warnings.append({"type": "weak_filter", "rule_ids": [rule_id], "message": "Rule may return too many rows without clear filtering."})
        except sqlglot.errors.ParseError as exc:
            warnings.append({"type": "invalid_sql", "rule_ids": [rule_id], "message": f"SQL parse failed: {exc}"})

    for i, left in enumerate(rules):
        for right in rules[i + 1 :]:
            left_id = left.get("id") or left.get("rule_id")
            right_id = right.get("id") or right.get("rule_id")
            left_fields = set(left.get("columns") or left.get("source_fields") or [])
            right_fields = set(right.get("columns") or right.get("source_fields") or [])
            if left_fields and left_fields == right_fields:
                warnings.append({"type": "overlap_source_fields", "rule_ids": [left_id, right_id], "message": "Rules use same source fields."})
                if _opposite_conditions(_where(left.get("sql", "")), _where(right.get("sql", ""))):
                    warnings.append({"type": "possible_contradiction", "rule_ids": [left_id, right_id], "message": "Rules use same fields with opposite-looking conditions."})
            left_aliases = _result_aliases(left.get("sql", ""))
            right_aliases = _result_aliases(right.get("sql", ""))
            if left_aliases and left_aliases == right_aliases and left.get("table") == right.get("table"):
                warnings.append({"type": "duplicate_or_overlap_result_shape", "rule_ids": [left_id, right_id], "message": "Rules return same result columns from same table."})

    return {"warnings": warnings, "warning_count": len(warnings)}
