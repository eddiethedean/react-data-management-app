"""Run Databricks connector SQL on open-source Spark and Delta Lake, inside a test container.

The tests post each statement with the parameter types and text that the Databricks SQL
connector would send. Spark parses and executes the statement unchanged, except that
``information_schema`` relations, which open-source Spark does not have, become temporary views
built from the Spark catalog. The tag relations are always empty.
"""

# pyright: reportMissingImports=false

from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from pyspark.sql import SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import TimestampType

CATALOG = "spark_catalog"
INFORMATION_SCHEMA = re.compile(r"(?:`?spark_catalog`?|system)\.information_schema\.(\w+)")
VIEWS = {
    "schemata": "catalog_name STRING, schema_name STRING",
    "tables": "table_schema STRING, table_name STRING, table_type STRING, "
    "data_source_format STRING, last_altered STRING",
    "columns": "table_schema STRING, table_name STRING, column_name STRING, data_type STRING, "
    "full_data_type STRING, is_nullable STRING, ordinal_position INT",
    "catalog_tags": "catalog_name STRING, tag_name STRING, tag_value STRING",
    "schema_tags": "catalog_name STRING, schema_name STRING, tag_name STRING, tag_value STRING",
    "table_tags": "catalog_name STRING, schema_name STRING, table_name STRING, "
    "tag_name STRING, tag_value STRING",
    "column_tags": "catalog_name STRING, schema_name STRING, table_name STRING, "
    "column_name STRING, tag_name STRING, tag_value STRING",
}

LITERALS = {
    "STRING": str,
    "BOOLEAN": lambda text: text == "True",
    "TINYINT": int,
    "SMALLINT": int,
    "INT": int,
    "BIGINT": int,
    "FLOAT": float,
    "DOUBLE": float,
    "DECIMAL": Decimal,
}


def view_rows(spark: Any, relation: str) -> list[tuple[Any, ...]]:
    if relation.endswith("_tags"):
        return []
    schemas = [row[0] for row in spark.sql("SHOW SCHEMAS").collect()]
    if relation == "schemata":
        return [(CATALOG, schema) for schema in schemas]
    rows: list[tuple[Any, ...]] = []
    for schema in schemas:
        for table in spark.catalog.listTables(schema):
            if table.isTemporary:
                continue
            if relation == "tables":
                detail = spark.sql(f"DESCRIBE DETAIL `{schema}`.`{table.name}`").first()
                rows.append((schema, table.name, table.tableType, detail["format"].upper(), ""))
                continue
            for position, field in enumerate(spark.table(f"`{schema}`.`{table.name}`").schema):
                full_type = field.dataType.simpleString().upper()
                rows.append(
                    (
                        schema,
                        table.name,
                        field.name,
                        full_type.split("(")[0],
                        full_type,
                        "YES" if field.nullable else "NO",
                        position,
                    )
                )
    return rows


def literal(parameter: dict[str, Any]) -> Any:
    """Build the literal the server would bind for one typed connector parameter."""
    kind = parameter["type"]
    if kind == "ARRAY":
        return F.array(*(literal(item) for item in parameter["arguments"]))
    if kind == "VOID":
        return F.lit(None)
    text = parameter["value"]
    if kind in {"DATE", "TIMESTAMP", "TIMESTAMP_NTZ"}:
        # Spark binds literals only, so this is a typed literal instead of a cast.
        return F.expr(f"{kind} '{text}'")
    kind = kind.split("(")[0]
    return F.lit(LITERALS[kind](text))


def encode(value: Any, *, utc: bool) -> Any:
    if isinstance(value, Decimal):
        return {"decimal": str(value)}
    if isinstance(value, (bytes, bytearray)):
        return {"binary": value.hex()}
    if isinstance(value, datetime):
        return {"datetime": (value.replace(tzinfo=timezone.utc) if utc else value).isoformat()}  # noqa: UP017 - the image has Python 3.10
    if isinstance(value, date):
        return {"date": value.isoformat()}
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


class Handler(BaseHTTPRequestHandler):
    sessions: dict[str, Any] = {}
    root: Any = None

    def do_GET(self) -> None:
        self.reply({"status": "ready"})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        try:
            self.reply(getattr(self, "post_" + self.path.strip("/"))(body))
        except Exception as exc:
            # Py4J wraps a Java error in its own text; Databricks sends the error's message.
            java_error = getattr(exc, "java_exception", None)
            message = java_error.getMessage() if java_error is not None else str(exc)
            self.reply({"error": message or type(exc).__name__}, status=400)

    def post_open(self, _body: dict[str, Any]) -> dict[str, Any]:
        session_id = uuid.uuid4().hex
        self.sessions[session_id] = self.root.newSession()
        return {"session": session_id}

    def post_close(self, body: dict[str, Any]) -> dict[str, Any]:
        self.sessions.pop(body["session"], None)
        return {}

    def post_execute(self, body: dict[str, Any]) -> dict[str, Any]:
        spark = self.sessions[body["session"]]
        for relation in set(INFORMATION_SCHEMA.findall(body["statement"])):
            spark.createDataFrame(
                view_rows(spark, relation), VIEWS[relation]
            ).createOrReplaceTempView(f"information_schema_{relation}")
        statement = INFORMATION_SCHEMA.sub(r"information_schema_\1", body["statement"])
        parameters = [literal(item) for item in body["parameters"]]
        frame = spark.sql(statement, args=parameters) if parameters else spark.sql(statement)
        utc = [isinstance(field.dataType, TimestampType) for field in frame.schema]
        return {
            "columns": frame.columns,
            "rows": [
                [encode(value, utc=is_utc) for value, is_utc in zip(row, utc, strict=True)]
                for row in frame.collect()
            ],
        }

    def reply(self, payload: dict[str, Any], *, status: int = 200) -> None:
        content = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


if __name__ == "__main__":
    Handler.root = SparkSession.builder.getOrCreate()
    Handler.root.sql("SELECT 1").collect()
    HTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
