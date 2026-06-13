"""Swappable data source layer.

The whole app talks to a DataSource, never to a database directly. Two
implementations share one contract shaped like the Databricks SQL Statement
Execution REST API:

- ``DuckDBDataSource`` (default, free, offline): a local "mock Databricks" that
  answers from the bundled DuckDB file and returns the same result envelope a
  real Databricks SQL Warehouse returns.
- ``DatabricksRestDataSource`` (production): calls the real Databricks REST API
  over httpx. Byte-for-byte the same request/response shape as the mock.

Go-live is a config swap (``DATA_SOURCE=databricks`` + host/token), not a code
change. Nothing above this layer knows which source is active.
"""

from __future__ import annotations

import os
from pathlib import Path
from threading import RLock
from typing import Any, Protocol

import duckdb

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = ROOT / "validation.duckdb"
KNOWN_TABLES = ("routing", "bom")

# One shared lock: DuckDB single-file is single-writer.
_DB_LOCK = RLock()


class DataSourceError(RuntimeError):
    """Raised when a data source cannot serve a request."""


def _databricks_envelope(columns: list[str], rows: list[tuple[Any, ...]]) -> dict[str, Any]:
    """Format results exactly like the Databricks SQL Statement Execution API.

    Mirrors the ``manifest`` + ``result.data_array`` shape so production and the
    local mock are indistinguishable to callers.
    """
    return {
        "statement_id": "local-mock",
        "status": {"state": "SUCCEEDED"},
        "manifest": {
            "schema": {
                "column_count": len(columns),
                "columns": [
                    {"name": name, "position": index}
                    for index, name in enumerate(columns)
                ],
            }
        },
        "result": {
            "row_count": len(rows),
            "data_array": [
                ["" if value is None else value for value in row] for row in rows
            ],
        },
    }


class DataSource(Protocol):
    """Contract every source implements."""

    def execute(self, sql: str) -> dict[str, Any]:
        """Run a read-only SQL statement, return a Databricks-shaped envelope."""

    def rows(self, sql: str) -> list[dict[str, Any]]:
        """Convenience: execute and return a list of name->value dicts."""

    def catalog(self) -> dict[str, list[str]]:
        """Return ``{table: [column names]}`` like ``INFORMATION_SCHEMA``."""


class DuckDBDataSource:
    """Local mock Databricks backed by DuckDB. Free, offline, demo-ready."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self._db_path = str(db_path)

    def _connect(self) -> duckdb.DuckDBPyConnection:
        return duckdb.connect(self._db_path)

    def execute(self, sql: str) -> dict[str, Any]:
        with _DB_LOCK:
            db = self._connect()
            try:
                cursor = db.execute(sql)
                columns = [desc[0] for desc in cursor.description]
                rows = cursor.fetchall()
            except duckdb.Error as exc:
                raise DataSourceError(str(exc)) from exc
            finally:
                db.close()
        return _databricks_envelope(columns, rows)

    def rows(self, sql: str) -> list[dict[str, Any]]:
        envelope = self.execute(sql)
        names = [column["name"] for column in envelope["manifest"]["schema"]["columns"]]
        return [dict(zip(names, row)) for row in envelope["result"]["data_array"]]

    def catalog(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        with _DB_LOCK:
            db = self._connect()
            try:
                for table in KNOWN_TABLES:
                    try:
                        cols = [row[0] for row in db.execute(f"DESCRIBE {table}").fetchall()]
                    except duckdb.CatalogException:
                        cols = []
                    out[table] = sorted(cols)
            finally:
                db.close()
        return out


class DatabricksRestDataSource:
    """Production source: real Databricks SQL Statement Execution REST API.

    Not used in the offline demo. Present to prove the contract is identical and
    that going live needs only env config. Requires ``httpx`` and three env vars:
    ``DATABRICKS_HOST``, ``DATABRICKS_WAREHOUSE_ID``, ``DATABRICKS_TOKEN``.
    """

    def __init__(self) -> None:
        self._host = os.environ.get("DATABRICKS_HOST", "").rstrip("/")
        self._warehouse_id = os.environ.get("DATABRICKS_WAREHOUSE_ID", "")
        self._token = os.environ.get("DATABRICKS_TOKEN", "")
        self._catalog_name = os.environ.get("DATABRICKS_CATALOG", "dev_gold")
        self._schema_name = os.environ.get("DATABRICKS_SCHEMA", "GX_P")
        if not (self._host and self._warehouse_id and self._token):
            raise DataSourceError(
                "Databricks source selected but DATABRICKS_HOST / "
                "DATABRICKS_WAREHOUSE_ID / DATABRICKS_TOKEN are not all set."
            )

    def execute(self, sql: str) -> dict[str, Any]:
        import httpx  # imported lazily so the mock path never needs it

        url = f"{self._host}/api/2.0/sql/statements"
        payload = {
            "warehouse_id": self._warehouse_id,
            "statement": sql,
            "wait_timeout": "30s",
            "format": "JSON_ARRAY",
        }
        headers = {"Authorization": f"Bearer {self._token}"}
        try:
            response = httpx.post(url, json=payload, headers=headers, timeout=60.0)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise DataSourceError(f"Databricks REST call failed: {exc}") from exc
        return response.json()

    def rows(self, sql: str) -> list[dict[str, Any]]:
        envelope = self.execute(sql)
        columns = envelope.get("manifest", {}).get("schema", {}).get("columns", [])
        names = [column["name"] for column in columns]
        data = envelope.get("result", {}).get("data_array", []) or []
        return [dict(zip(names, row)) for row in data]

    def catalog(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for table in KNOWN_TABLES:
            sql = (
                "SELECT column_name FROM "
                f"{self._catalog_name}.information_schema.columns "
                f"WHERE table_schema = '{self._schema_name}' "
                f"AND table_name = '{table}' ORDER BY column_name"
            )
            try:
                out[table] = [row["column_name"] for row in self.rows(sql)]
            except DataSourceError:
                out[table] = []
        return out


def get_data_source() -> DataSource:
    """Factory: pick the source from the ``DATA_SOURCE`` env var (default mock)."""
    kind = os.environ.get("DATA_SOURCE", "mock").strip().lower()
    if kind in {"databricks", "prod", "production"}:
        return DatabricksRestDataSource()
    return DuckDBDataSource()
