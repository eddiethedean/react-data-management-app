"""Docker-run Spark and Delta Lake behind the Databricks connector's ``sql_connect`` hook."""

from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest
from databricks.sql.parameters.native import DbsqlParameterBase, dbsql_parameter_from_primitive

from tests.databricks_tools_support import TOOLS, require_tool

IMAGE = (
    "apache/spark:4.0.1-python3"
    "@sha256:acfe7e06e95dd13aa32ee03c464766900d52fba15f58e421f8e1213ec041bb94"
)
DELTA_JARS = ("delta-spark_2.13-4.0.0.jar", "delta-storage-4.0.0.jar")
SERVER = Path(__file__).parent / "databricks_spark" / "server.py"
STARTUP_SECONDS = 120


def _docker(*arguments: str, timeout: int = 60) -> str:
    result = subprocess.run(
        ["docker", *arguments], capture_output=True, text=True, timeout=timeout, check=False
    )
    if result.returncode:
        raise RuntimeError(f"docker {arguments[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


@contextmanager
def run_databricks_spark() -> Iterator[str]:
    """Start one Spark container on a loopback port and yield its endpoint."""
    if not shutil.which("docker"):
        pytest.fail("The Databricks Docker tests need Docker. Run make databricks-docker-test.")
    mounts = [f"{SERVER}:/opt/datamover/server.py:ro"]
    mounts += [f"{require_tool(TOOLS / jar)}:/opt/datamover/{jar}:ro" for jar in DELTA_JARS]
    container = _docker(
        "run",
        "--detach",
        "--rm",
        "--publish",
        "127.0.0.1::8080",
        "--workdir",
        "/tmp",
        *(part for mount in mounts for part in ("--volume", mount)),
        IMAGE,
        "/opt/spark/bin/spark-submit",
        "--master",
        "local[2]",
        "--jars",
        ",".join(f"/opt/datamover/{jar}" for jar in DELTA_JARS),
        "--conf",
        "spark.sql.extensions=io.delta.sql.DeltaSparkSessionExtension",
        "--conf",
        "spark.sql.catalog.spark_catalog=org.apache.spark.sql.delta.catalog.DeltaCatalog",
        "--conf",
        "spark.sql.session.timeZone=UTC",
        "--conf",
        "spark.sql.shuffle.partitions=1",
        "--conf",
        "spark.ui.enabled=false",
        "/opt/datamover/server.py",
        timeout=600,
    )
    try:
        endpoint = "http://" + _docker("port", container, "8080/tcp").splitlines()[0]
        deadline = time.monotonic() + STARTUP_SECONDS
        while True:
            try:
                with httpx2.Client(timeout=5, trust_env=False) as client:
                    client.get(endpoint).raise_for_status()
                break
            except (httpx2.HTTPError, OSError):
                if time.monotonic() > deadline:
                    logs = _docker("logs", "--tail", "50", container)
                    raise RuntimeError(f"Spark did not start:\n{logs}") from None
                time.sleep(0.5)
        yield endpoint
    finally:
        _docker("rm", "--force", container)


def _wire_parameter(parameter: Any) -> dict[str, Any]:
    """Serialize one ``TSparkParameter`` or nested argument."""
    if parameter.arguments is not None:
        return {
            "type": parameter.type,
            "arguments": [_wire_parameter(item) for item in parameter.arguments],
        }
    value = getattr(parameter.value, "stringValue", parameter.value)
    return {"type": parameter.type, "value": value}


def _bind(value: Any) -> dict[str, Any]:
    """Apply the installed Databricks SQL connector's own parameter typing."""
    if not isinstance(value, DbsqlParameterBase):
        value = dbsql_parameter_from_primitive(value)
    return _wire_parameter(value.as_tspark_param(named=False))


def _decode(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    ((kind, text),) = value.items()
    return {
        "decimal": Decimal,
        "binary": bytes.fromhex,
        "datetime": datetime.fromisoformat,
        "date": date.fromisoformat,
    }[kind](text)


class SparkConnection:
    """The part of a Databricks SQL connection that ``DatabricksConnector`` uses."""

    def __init__(self, endpoint: str) -> None:
        self._client = httpx2.Client(base_url=endpoint, timeout=120, trust_env=False)
        self._session = self._post("/open", {})["session"]

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        response = self._client.post(path, json=body)
        payload = response.json()
        if "error" in payload:
            raise RuntimeError(payload["error"])
        return payload

    def execute(self, statement: str, parameters: Any) -> dict[str, Any]:
        return self._post(
            "/execute",
            {
                "session": self._session,
                "statement": statement,
                "parameters": [_bind(value) for value in parameters or ()],
            },
        )

    def cursor(self) -> SparkCursor:
        return SparkCursor(self)

    def close(self) -> None:
        self._post("/close", {"session": self._session})
        self._client.close()


class SparkCursor:
    def __init__(self, connection: SparkConnection) -> None:
        self._connection = connection
        self._rows: list[tuple[Any, ...]] = []
        self.description: list[tuple[str]] = []
        self.arraysize = 1

    def execute(self, statement: str, parameters: Any = None) -> SparkCursor:
        result = self._connection.execute(statement, parameters)
        self.description = [(name,) for name in result["columns"]]
        self._rows = [tuple(_decode(value) for value in row) for row in result["rows"]]
        return self

    def executemany(self, statement: str, rows: Any) -> SparkCursor:
        for row in rows:
            self.execute(statement, row)
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows.pop(0) if self._rows else None

    def fetchmany(self, size: int) -> list[tuple[Any, ...]]:
        rows, self._rows = self._rows[:size], self._rows[size:]
        return rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.fetchmany(len(self._rows))

    def cancel(self) -> None:
        self._rows = []

    def close(self) -> None:
        self._rows = []


def spark_sql_connect(endpoint: str) -> Any:
    def connect(**_options: Any) -> SparkConnection:
        return SparkConnection(endpoint)

    return connect
