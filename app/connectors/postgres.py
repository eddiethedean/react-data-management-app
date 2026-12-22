"""PostgreSQL connector using psycopg 3 and bounded Polars batches."""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import re
import struct
from collections.abc import Iterator, Mapping, Sequence
from decimal import Decimal
from uuid import uuid4

import polars as pl
import psycopg
from psycopg import sql
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.connectors.base import (
    AbortResult,
    BatchWriteResult,
    CatalogPage,
    ColumnSchema,
    ConnectionHealth,
    DestinationManifest,
    DiagnosticScratchCleaner,
    LoadSession,
    ObjectSchema,
    ProviderCapabilities,
    RemoteNamespace,
    RemoteObject,
    TransferBatch,
    bounded_frame_batches,
)
from app.connectors.decimal_validation import validate_decimal_destination_schema
from app.connectors.errors import ConnectorError, TransferErrorCode
from app.connectors.locators import (
    Locator,
    PostgresAppendPolicy,
    PostgresReplacePolicy,
    PostgresTableLocator,
    PostgresUpsertPolicy,
    WritePolicy,
    postgres_table,
)
from app.connectors.registry import connector_settings, register_connector
from app.domain.column_types import postgres_transfer_type

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_DECIMAL = re.compile(
    r"decimal\(precision=(?P<precision>\d+|None),\s*scale=(?P<scale>\d+|None)\)",
    re.IGNORECASE,
)
log = logging.getLogger(__name__)
_POLARS_TO_PG = {
    pl.Int8: "SMALLINT",
    pl.Int16: "SMALLINT",
    pl.Int32: "INTEGER",
    pl.Int64: "BIGINT",
    pl.UInt8: "INTEGER",
    pl.UInt16: "INTEGER",
    pl.UInt32: "BIGINT",
    pl.UInt64: "NUMERIC",
    pl.Float32: "REAL",
    pl.Float64: "DOUBLE PRECISION",
    pl.Boolean: "BOOLEAN",
    pl.Utf8: "TEXT",
    pl.String: "TEXT",
    pl.Date: "DATE",
    pl.Datetime: "TIMESTAMP",
    pl.Time: "TIME",
    pl.Duration: "INTERVAL",
    pl.Binary: "BYTEA",
}
_INTEGER_POLARS_TYPES = (
    pl.Int8,
    pl.Int16,
    pl.Int32,
    pl.Int64,
    pl.UInt8,
    pl.UInt16,
    pl.UInt32,
    pl.UInt64,
)


def _ident(value: str) -> str:
    if not _IDENT.fullmatch(value):
        raise ConnectorError(
            TransferErrorCode.UNSUPPORTED_TYPE,
            "PostgreSQL identifiers must be unquoted letters, numbers, or underscores.",
            retryable=False,
        )
    return value


def connect(credentials: Mapping[str, str], settings: Settings | None = None) -> psycopg.Connection:
    cfg = settings or get_settings()
    try:
        conn = psycopg.connect(
            host=credentials["host"],
            port=int(credentials.get("port") or "5432"),
            dbname=credentials["database"],
            user=credentials["username"],
            password=credentials.get("password", ""),
            sslmode=credentials.get("sslmode") or "require",
            connect_timeout=int(
                credentials.get("connect_timeout") or cfg.pipeline_http_connect_seconds
            ),
            application_name=credentials.get("application_name") or "data-mover",
        )
    except psycopg.OperationalError as exc:
        message = str(exc).casefold()
        if "timeout" in message:
            raise ConnectorError(
                TransferErrorCode.CONNECTION_TIMEOUT, "PostgreSQL connection timed out."
            ) from exc
        if "password" in message or "authentication" in message:
            raise ConnectorError(
                TransferErrorCode.AUTHENTICATION_FAILED, "PostgreSQL authentication failed."
            ) from exc
        raise ConnectorError(
            TransferErrorCode.PROVIDER_UNAVAILABLE, "PostgreSQL is unavailable."
        ) from exc
    conn.autocommit = True
    timeout_ms = int(cfg.pipeline_http_read_seconds * 1000)
    idle_ms = int(cfg.pipeline_lease_seconds * 1000)
    with conn.cursor() as cursor:
        cursor.execute(sql.SQL("SET statement_timeout = {}").format(sql.Literal(timeout_ms)))
        cursor.execute(
            sql.SQL("SET idle_in_transaction_session_timeout = {}").format(sql.Literal(idle_ms))
        )
    conn.autocommit = False
    return conn


class PostgresConnector(DiagnosticScratchCleaner):
    capabilities = ProviderCapabilities(
        provider="postgres",
        label="PostgreSQL",
        technology="PostgreSQL 16",
        mark="PG",
        source=True,
        destination=True,
        object_model="database → schema → table",
        write_modes=("append", "upsert", "replace"),
        namespaces_label="Schema",
        objects_label="Table",
        limitations=(
            "Tables with quoted or nonstandard identifiers are omitted from the object list.",
        ),
        writer_enabled=True,
        writer_setting="pipeline_enable_postgres_writer",
    )

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or connector_settings()
        self._load_conn: psycopg.Connection | None = None
        self._load_credentials: dict[str, str] | None = None

    def test_connection(self, credentials) -> ConnectionHealth:
        conn = connect(credentials, self.settings)
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.execute("SELECT current_database(), current_user, version()")
                row = cursor.fetchone()
                if row is None:
                    raise ConnectorError(
                        TransferErrorCode.PROVIDER_UNAVAILABLE, "PostgreSQL returned no identity."
                    )
                database, user, version = row
            return ConnectionHealth(
                status="connected",
                message=f"{database} as {user}",
                latency_ms=1,
                server_identity=str(version).split(",")[0],
            )
        finally:
            conn.close()

    def identify_diagnostic_target(self, credentials, locator: Locator) -> str | None:
        """Read the current PostgreSQL relation OID for a typed scratch table."""
        if not isinstance(locator, PostgresTableLocator):
            raise ConnectorError(
                TransferErrorCode.DESTINATION_NOT_FOUND,
                "The PostgreSQL diagnostic target is invalid.",
                retryable=False,
            )
        conn = connect(credentials, self.settings)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT c.oid::text
                    FROM pg_class AS c
                    JOIN pg_namespace AS n ON n.oid = c.relnamespace
                    WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r', 'p')
                    """,
                    (locator.schema_name, locator.table),
                )
                row = cursor.fetchone()
            return f"postgres-oid:{row[0]}" if row and row[0] else None
        except psycopg.Error as exc:
            raise _postgres_connector_error(
                exc, operation="diagnostic target identity check"
            ) from None
        finally:
            conn.close()

    def read_smoke_fixture(
        self,
        credentials,
        locator: Locator,
        *,
        expected_identity: str,
        max_rows: int,
        max_bytes: int,
    ) -> dict[str, object]:
        """Read only the confirmed, bounded diagnostic target; retain facts, not rows."""
        from app.services.diagnostic_smoke_fixture import COLUMNS, EXPECTED, mismatch_reason

        if not isinstance(locator, PostgresTableLocator) or max_rows < len(EXPECTED):
            raise ConnectorError(
                TransferErrorCode.PERMISSION_DENIED, "Invalid smoke readback bounds."
            )
        relation = sql.Identifier(locator.schema_name, locator.table)
        conn = connect(credentials, self.settings)
        try:
            with conn.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                cursor.execute("SET LOCAL statement_timeout = '10s'")
                cursor.execute("SET LOCAL lock_timeout = '5s'")
                cursor.execute(sql.SQL("LOCK TABLE {} IN ACCESS SHARE MODE").format(relation))
                cursor.execute(
                    """SELECT c.oid::text FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname=%s AND c.relname=%s AND c.relkind='r'""",
                    (locator.schema_name, locator.table),
                )
                identity = cursor.fetchone()
                if identity is None or f"postgres-oid:{identity[0]}" != expected_identity:
                    raise ConnectorError(
                        TransferErrorCode.DESTINATION_CONFLICT,
                        "The published scratch identity is unavailable.",
                    )
                cursor.execute(
                    """SELECT a.attname, format_type(a.atttypid,a.atttypmod), a.attnotnull
                    FROM pg_attribute a WHERE a.attrelid=%s::oid AND a.attnum>0 AND NOT a.attisdropped
                    ORDER BY a.attnum""",
                    (identity[0],),
                )
                schema = cursor.fetchall()
                expected_schema = [
                    ("id", "bigint", True),
                    ("label", "text", False),
                    ("units", "bigint", False),
                    ("amount", "numeric(5,2)", False),
                    ("active", "boolean", False),
                    ("note", "text", False),
                ]
                cursor.execute(
                    "SELECT conkey FROM pg_constraint WHERE conrelid=%s::oid AND contype='p'",
                    (identity[0],),
                )
                schema_match = schema == expected_schema and cursor.fetchall() == [([1],)]
                if not schema_match:
                    return {
                        "diagnostic_readback_state": "mismatch",
                        "diagnostic_schema_match": False,
                        "diagnostic_readback_reason": "readback_schema_mismatch",
                    }
                cols = sql.SQL(",").join(sql.Identifier(c) for c in COLUMNS)
                cursor.execute(
                    sql.SQL(
                        "SELECT count(*),coalesce(sum(coalesce(octet_length(label),0)+coalesce(octet_length(note),0)+64),0) FROM (SELECT {} FROM {} LIMIT %s) AS bounded"
                    ).format(cols, relation),
                    (len(EXPECTED) + 1,),
                )
                measured = cursor.fetchone()
                if measured is None:
                    raise ConnectorError(
                        TransferErrorCode.PROVIDER_UNAVAILABLE,
                        "The smoke readback was unavailable.",
                    )
                count, size = measured
                if count > len(EXPECTED):
                    return {
                        "diagnostic_readback_state": "mismatch",
                        "diagnostic_schema_match": True,
                        "diagnostic_row_overflow": True,
                        "diagnostic_readback_reason": "readback_extra_rows",
                    }
                if size > max_bytes:
                    return {
                        "diagnostic_readback_state": "incomplete",
                        "diagnostic_schema_match": True,
                        "destination_rows_after": int(count),
                        "diagnostic_readback_reason": "readback_byte_limit_exceeded",
                    }
                cursor.execute(
                    sql.SQL("SELECT {} FROM {} LIMIT %s").format(cols, relation),
                    (min(max_rows, len(EXPECTED)),),
                )
                reason = mismatch_reason(cursor.fetchall())
                return {
                    "diagnostic_readback_state": "verified" if reason is None else "mismatch",
                    "diagnostic_schema_match": True,
                    "diagnostic_values_match": reason is None,
                    "destination_rows_after": int(count),
                    **({"diagnostic_readback_reason": reason} if reason else {}),
                }
        except psycopg.Error as exc:
            raise _postgres_connector_error(exc, operation="diagnostic readback") from None
        finally:
            conn.close()

    @staticmethod
    def _matrix_read_cursor(cursor, locator, *, expected_identity, case, seed, limits):
        from app.services.diagnostic_matrix_catalog import rows_match

        relation = sql.Identifier(locator.schema_name, locator.table)
        cursor.execute(
            """SELECT c.oid::text FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
               WHERE n.nspname=%s AND c.relname=%s AND c.relkind='r'""",
            (locator.schema_name, locator.table),
        )
        identity = cursor.fetchone()
        if identity is None or f"postgres-oid:{identity[0]}" != expected_identity:
            raise ConnectorError(
                TransferErrorCode.DESTINATION_CONFLICT, "The diagnostic scratch identity changed."
            )
        cursor.execute(
            """SELECT a.attname, format_type(a.atttypid,a.atttypmod), a.attnotnull
               FROM pg_attribute a WHERE a.attrelid=%s::oid AND a.attnum>0 AND NOT a.attisdropped
               ORDER BY a.attnum""",
            (identity[0],),
        )
        observed_schema = cursor.fetchall()
        columns = case.columns(seed=seed)
        types = {
            "integer": "bigint",
            "text": "text",
            "decimal": "numeric(5,2)",
            "boolean": "boolean",
        }
        expected_schema = [
            (name, types[kind], name == "id")
            for name, kind in zip(columns, case.types(seed=seed), strict=True)
        ]
        cursor.execute(
            "SELECT conkey FROM pg_constraint WHERE conrelid=%s::oid AND contype='p'",
            (identity[0],),
        )
        schema_match = observed_schema == expected_schema and cursor.fetchall() == [([1],)]
        if not schema_match:
            return {
                "diagnostic_readback_state": "mismatch",
                "diagnostic_schema_match": False,
                "diagnostic_readback_reason": "readback_schema_mismatch",
            }
        cols = sql.SQL(",").join(sql.Identifier(column) for column in columns)
        expected = case.expected(seed=seed)
        # Bound count and total bytes on the server before fetching any actual values.
        text_columns = [
            name
            for name, kind in zip(columns, case.types(seed=seed), strict=True)
            if kind == "text"
        ]
        row_bytes = sql.SQL(" + ").join(
            [sql.SQL("64")]
            + [
                sql.SQL("coalesce(octet_length({}),0)").format(sql.Identifier(name))
                for name in text_columns
            ]
        )
        cursor.execute(
            sql.SQL(
                "SELECT count(*),coalesce(sum({}),0) FROM (SELECT {} FROM {} LIMIT %s) AS bounded"
            ).format(row_bytes, cols, relation),
            (min(limits["rows"], len(expected)) + 1,),
        )
        count, size = cursor.fetchone()
        if count > len(expected):
            return {
                "diagnostic_readback_state": "mismatch",
                "diagnostic_schema_match": True,
                "diagnostic_row_overflow": True,
                "diagnostic_readback_reason": "readback_extra_rows",
            }
        if size > limits["bytes"]:
            return {
                "diagnostic_readback_state": "incomplete",
                "diagnostic_schema_match": True,
                "diagnostic_readback_reason": "readback_byte_limit_exceeded",
            }
        cursor.execute(
            sql.SQL("SELECT {} FROM {} LIMIT %s").format(cols, relation), (len(expected),)
        )
        match = rows_match(cursor.fetchall(), expected)
        return {
            "diagnostic_readback_state": "verified" if match else "mismatch",
            "diagnostic_schema_match": True,
            "diagnostic_values_match": match,
            "diagnostic_observed_rows": int(count),
            **({} if match else {"diagnostic_readback_reason": "readback_value_mismatch"}),
        }

    def read_matrix_fixture(self, credentials, locator, *, expected_identity, case, seed, limits):
        if not isinstance(locator, PostgresTableLocator):
            raise ConnectorError(TransferErrorCode.DESTINATION_NOT_FOUND, "Invalid matrix target.")
        conn = connect(credentials, self.settings)
        try:
            with conn.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                cursor.execute("SET LOCAL statement_timeout = '10s'")
                cursor.execute("SET LOCAL lock_timeout = '5s'")
                cursor.execute(
                    sql.SQL("LOCK TABLE {} IN ACCESS SHARE MODE").format(
                        sql.Identifier(locator.schema_name, locator.table)
                    )
                )
                return self._matrix_read_cursor(
                    cursor,
                    locator,
                    expected_identity=expected_identity,
                    case=case,
                    seed=seed,
                    limits=limits,
                )
        except psycopg.Error as exc:
            raise _postgres_connector_error(exc, operation="diagnostic matrix readback") from None
        finally:
            conn.close()

    def prepare_matrix_destination(
        self, credentials, locator, schema, write_policy, *, run_id, fence
    ):
        if fence.creates:
            return self.prepare_destination(
                credentials,
                locator,
                schema,
                write_policy,
                run_id=run_id,
                diagnostic_create_only=True,
                matrix_fence=fence,
            )
        if not fence.expected_identity:
            raise ConnectorError(
                TransferErrorCode.DESTINATION_CONFLICT, "The matrix seed identity is unavailable."
            )
        return self.prepare_destination(
            credentials, locator, schema, write_policy, run_id=run_id, matrix_fence=fence
        )

    def preflight_diagnostic_target(self, credentials, locator: Locator) -> dict[str, bool]:
        """Check exact schema usage, name availability, and CREATE privilege in one query."""
        if not isinstance(locator, PostgresTableLocator):
            raise ConnectorError(
                TransferErrorCode.DESTINATION_NOT_FOUND,
                "The PostgreSQL diagnostic target is invalid.",
                retryable=False,
            )
        conn = connect(credentials, self.settings)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT
                        EXISTS (
                            SELECT 1 FROM pg_namespace
                            WHERE nspname = %s
                        ),
                        has_schema_privilege(current_user, %s, 'USAGE'),
                        has_schema_privilege(current_user, %s, 'CREATE'),
                        EXISTS (
                            SELECT 1
                            FROM pg_class AS c
                            JOIN pg_namespace AS n ON n.oid = c.relnamespace
                            WHERE n.nspname = %s AND c.relname = %s
                        )
                    """,
                    (
                        locator.schema_name,
                        locator.schema_name,
                        locator.schema_name,
                        locator.schema_name,
                        locator.table,
                    ),
                )
                row = cursor.fetchone()
            if row is None:
                raise ConnectorError(
                    TransferErrorCode.PROVIDER_UNAVAILABLE,
                    "PostgreSQL returned no diagnostic target preflight result.",
                    retryable=False,
                )
            return {
                "namespace_visible": bool(row[0]) and bool(row[1]),
                "can_create": bool(row[2]),
                "target_exists": bool(row[3]),
            }
        except psycopg.Error as exc:
            raise _postgres_connector_error(exc, operation="diagnostic target preflight") from None
        finally:
            conn.close()

    def delete_diagnostic_target(
        self,
        credentials,
        locator: Locator,
        *,
        expected_identity: str,
    ) -> bool:
        """Drop a PostgreSQL scratch table only while its locked relation OID matches."""
        if not isinstance(locator, PostgresTableLocator) or not re.fullmatch(
            r"postgres-oid:[0-9]+", expected_identity
        ):
            return False
        expected_oid = expected_identity.removeprefix("postgres-oid:")
        conn = connect(credentials, self.settings)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT c.oid::text
                    FROM pg_class AS c
                    JOIN pg_namespace AS n ON n.oid = c.relnamespace
                    WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r', 'p')
                    """,
                    (locator.schema_name, locator.table),
                )
                row = cursor.fetchone()
                if row is None:
                    conn.commit()
                    return True
                if str(row[0]) != expected_oid:
                    conn.rollback()
                    return False
                relation = sql.Identifier(locator.schema_name, locator.table)
                cursor.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(relation))
                cursor.execute(
                    """
                    SELECT c.oid::text
                    FROM pg_class AS c
                    JOIN pg_namespace AS n ON n.oid = c.relnamespace
                    WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r', 'p')
                    """,
                    (locator.schema_name, locator.table),
                )
                locked_row = cursor.fetchone()
                if locked_row is None:
                    conn.commit()
                    return True
                if str(locked_row[0]) != expected_oid:
                    conn.rollback()
                    return False
                cursor.execute(sql.SQL("DROP TABLE {}").format(relation))
            conn.commit()
        except psycopg.Error as exc:
            conn.rollback()
            raise _postgres_connector_error(exc, operation="diagnostic target cleanup") from None
        finally:
            conn.close()
        return self.identify_diagnostic_target(credentials, locator) is None

    def list_namespaces(self, credentials) -> list[RemoteNamespace]:
        conn = connect(credentials, self.settings)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT schema_name
                    FROM information_schema.schemata
                    WHERE schema_name NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
                    ORDER BY schema_name
                    """
                )
                return [
                    RemoteNamespace(name=row[0], display_name=row[0], kind="schema")
                    for row in cursor.fetchall()
                ]
        finally:
            conn.close()

    def list_objects(self, credentials, namespace: str, cursor: str | None = None) -> CatalogPage:
        schema_name = _ident(namespace)
        conn = connect(credentials, self.settings)
        try:
            with conn.cursor() as db_cursor:
                db_cursor.execute(
                    """
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = %s AND table_type = 'BASE TABLE'
                    ORDER BY table_name
                    """,
                    (schema_name,),
                )
                items_list: list[RemoteObject] = []
                for row in db_cursor.fetchall():
                    table_name = row[0]
                    try:
                        locator = postgres_table(schema_name, table_name)
                    except ValidationError:
                        continue
                    items_list.append(
                        RemoteObject(
                            name=table_name,
                            display_name=table_name,
                            locator=locator,
                        )
                    )
                items = tuple(items_list)
            return CatalogPage(items=items)
        finally:
            conn.close()

    def inspect_object(self, credentials, locator: Locator) -> ObjectSchema:
        if not isinstance(locator, PostgresTableLocator):
            raise ConnectorError(
                TransferErrorCode.SOURCE_NOT_FOUND, "PostgreSQL locator is invalid."
            )
        conn = connect(credentials, self.settings)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT column_name, data_type, is_nullable,
                           numeric_precision, numeric_scale
                    FROM information_schema.columns
                    WHERE table_schema = %s AND table_name = %s
                    ORDER BY ordinal_position
                    """,
                    (locator.schema_name, locator.table),
                )
                source_rows = cursor.fetchall()
                exact_types = _exact_column_types(cursor, locator) if source_rows else {}
                columns = tuple(
                    ColumnSchema(
                        name=row[0],
                        data_type=(
                            f"Decimal(precision={row[3]}, scale={row[4]})"
                            if row[1] in {"numeric", "decimal"} and row[3] is not None
                            else _resolve_nested_domain(row[1], exact_types[row[0]])
                        ),
                        nullable=row[2] == "YES",
                    )
                    for row in source_rows
                )
                if not columns:
                    raise ConnectorError(
                        TransferErrorCode.SOURCE_NOT_FOUND, "That table was not found."
                    )
                text_columns = {
                    column.name
                    for column in columns
                    if column.data_type != "text"
                    and postgres_transfer_type(column.data_type) == "text"
                }
                native_column_types = tuple(
                    (name, exact_type)
                    for name, exact_type in exact_types.items()
                    if name in text_columns
                )
                cursor.execute(
                    """
                    SELECT a.attname
                    FROM pg_index i
                    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
                    JOIN pg_class c ON c.oid = i.indrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = %s AND c.relname = %s AND i.indisprimary
                    ORDER BY a.attnum
                    """,
                    (locator.schema_name, locator.table),
                )
                primary_key = tuple(row[0] for row in cursor.fetchall())
                cursor.execute(
                    """
                    SELECT tc.constraint_name, kcu.column_name
                    FROM information_schema.table_constraints AS tc
                    JOIN information_schema.key_column_usage AS kcu
                     ON tc.constraint_catalog = kcu.constraint_catalog
                     AND tc.constraint_schema = kcu.constraint_schema
                     AND tc.constraint_name = kcu.constraint_name
                     AND tc.table_schema = kcu.table_schema
                     AND tc.table_name = kcu.table_name
                    WHERE tc.table_schema = %s
                      AND tc.table_name = %s
                      AND tc.constraint_type = 'UNIQUE'
                    ORDER BY tc.constraint_name, kcu.ordinal_position
                    """,
                    (locator.schema_name, locator.table),
                )
                unique_columns: dict[str, list[str]] = {}
                for constraint_name, column_name in cursor.fetchall():
                    unique_columns.setdefault(str(constraint_name), []).append(str(column_name))
            return ObjectSchema(
                locator=locator,
                columns=columns,
                primary_key=primary_key,
                unique_constraints=tuple(tuple(items) for items in unique_columns.values()),
                native_column_types=native_column_types,
            )
        finally:
            conn.close()

    def preflight_source(self, credentials, locator: Locator) -> ObjectSchema:
        """Confirm that the selected PostgreSQL source is readable now."""

        if not isinstance(locator, PostgresTableLocator):
            raise ConnectorError(
                TransferErrorCode.SOURCE_NOT_FOUND,
                "The selected PostgreSQL source is invalid.",
                retryable=False,
            )
        conn = connect(credentials, self.settings)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT c.oid, has_table_privilege(current_user, c.oid, 'SELECT')
                    FROM pg_namespace n
                    LEFT JOIN pg_class c ON c.relnamespace = n.oid
                        AND c.relname = %s AND c.relkind IN ('r', 'p')
                    WHERE n.nspname = %s
                    """,
                    (locator.table, locator.schema_name),
                )
                row = cursor.fetchone()
            if row is None or row[0] is None:
                raise ConnectorError(
                    TransferErrorCode.SOURCE_NOT_FOUND,
                    "The selected source table is no longer available.",
                    retryable=False,
                )
            if not row[1]:
                raise ConnectorError(
                    TransferErrorCode.PERMISSION_DENIED,
                    "The selected source table does not grant select permission.",
                    retryable=False,
                )
        except psycopg.Error as exc:
            raise _postgres_connector_error(exc, operation="source readiness check") from exc
        finally:
            conn.close()
        return self.inspect_object(credentials, locator)

    def preflight_destination(
        self, credentials, locator: Locator, source_schema: ObjectSchema, write_policy: WritePolicy
    ) -> ObjectSchema | None:
        """Validate the selected PostgreSQL destination without changing it."""

        if not isinstance(locator, PostgresTableLocator):
            raise ConnectorError(
                TransferErrorCode.DESTINATION_NOT_FOUND,
                "The selected PostgreSQL destination is invalid.",
                retryable=False,
            )
        conn = connect(credentials, self.settings)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT n.oid,
                           has_schema_privilege(current_user, n.oid, 'CREATE'),
                           has_database_privilege(current_user, current_database(), 'CREATE'),
                           c.oid,
                           c.relkind,
                           CASE WHEN c.oid IS NULL THEN false
                                ELSE has_table_privilege(current_user, c.oid, 'INSERT') END,
                           CASE WHEN c.oid IS NULL THEN false
                                ELSE has_table_privilege(current_user, c.oid, 'UPDATE') END,
                           CASE WHEN c.oid IS NULL THEN false
                                ELSE has_table_privilege(current_user, c.oid, 'SELECT') END,
                           CASE WHEN c.oid IS NULL THEN false
                                ELSE has_table_privilege(current_user, c.oid, 'DELETE') END,
                           CASE WHEN c.oid IS NULL THEN false
                                ELSE pg_has_role(current_user, c.relowner, 'USAGE') END
                    FROM (SELECT 1) AS seed
                    LEFT JOIN pg_namespace n ON n.nspname = %s
                    LEFT JOIN pg_class c ON c.relnamespace = n.oid
                        AND c.relname = %s
                    """,
                    (locator.schema_name, locator.table),
                )
                facts = cursor.fetchone()
                if facts is None:
                    raise ConnectorError(
                        TransferErrorCode.INTERNAL_ERROR,
                        "The destination readiness check could not be completed.",
                        retryable=False,
                    )
                (
                    schema_oid,
                    schema_create,
                    database_create,
                    table_oid,
                    relation_kind,
                    can_insert,
                    can_update,
                    can_select,
                    can_delete,
                    owns_table,
                ) = facts
                if table_oid is not None and relation_kind not in {"r", "p"}:
                    raise ConnectorError(
                        TransferErrorCode.DESTINATION_NOT_FOUND,
                        "The selected PostgreSQL destination is not a writable table.",
                        retryable=False,
                    )
                if not schema_create and not (schema_oid is None and database_create):
                    raise ConnectorError(
                        TransferErrorCode.PERMISSION_DENIED,
                        "The destination schema does not grant the required create permission.",
                        retryable=False,
                    )
                if table_oid is None:
                    if isinstance(write_policy, (PostgresAppendPolicy, PostgresReplacePolicy)) and (
                        write_policy.allow_create is False
                    ):
                        raise ConnectorError(
                            TransferErrorCode.DESTINATION_NOT_FOUND,
                            "The selected PostgreSQL destination table no longer exists.",
                            retryable=False,
                        )
                    if relation_kind is not None:
                        raise ConnectorError(
                            TransferErrorCode.DESTINATION_CONFLICT,
                            "The selected destination name is already used by a non-table object.",
                            retryable=False,
                        )
                    if isinstance(write_policy, PostgresUpsertPolicy):
                        raise ConnectorError(
                            TransferErrorCode.DESTINATION_CONFLICT,
                            "The destination upsert key is not available because the table does not exist.",
                            retryable=False,
                        )
                    _validate_generated_key_policy(source_schema, write_policy)
                    return None
                recreates_schema = (
                    isinstance(write_policy, PostgresReplacePolicy)
                    and write_policy.schema_policy == "recreate"
                )
                removed_destination_columns = set(source_schema.removed_columns)
                if removed_destination_columns and not recreates_schema and not owns_table:
                    cursor.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = %s AND table_name = %s",
                        (locator.schema_name, locator.table),
                    )
                    existing_names = {str(row[0]) for row in cursor.fetchall()}
                    if removed_destination_columns.intersection(existing_names):
                        raise ConnectorError(
                            TransferErrorCode.PERMISSION_DENIED,
                            "The destination table must be owned by the run account to remove selected sensitive columns.",
                            retryable=False,
                        )
                if not can_insert and not recreates_schema:
                    raise ConnectorError(
                        TransferErrorCode.PERMISSION_DENIED,
                        "The destination table does not grant insert permission.",
                        retryable=False,
                    )
                if isinstance(write_policy, PostgresUpsertPolicy):
                    if write_policy.action == "update" and not can_update:
                        raise ConnectorError(
                            TransferErrorCode.PERMISSION_DENIED,
                            "The destination table does not grant update permission.",
                            retryable=False,
                        )
                    if not can_select:
                        raise ConnectorError(
                            TransferErrorCode.PERMISSION_DENIED,
                            "The destination table does not grant select permission required for upsert.",
                            retryable=False,
                        )
                if isinstance(write_policy, PostgresReplacePolicy) and (
                    not owns_table or (not recreates_schema and not can_delete)
                ):
                    raise ConnectorError(
                        TransferErrorCode.PERMISSION_DENIED,
                        "The destination table does not grant the ownership and delete permissions required for replacement.",
                        retryable=False,
                    )
                if recreates_schema:
                    return ObjectSchema(locator=locator, columns=source_schema.columns)
                _reject_removed_destination_keys(cursor, locator, source_schema.removed_columns)
                cursor.execute(
                    """
                    SELECT column_name, data_type, is_nullable, numeric_precision, numeric_scale,
                           is_generated, is_identity, identity_generation, column_default,
                           pg_get_serial_sequence(
                               quote_ident(table_schema) || '.' || quote_ident(table_name),
                               column_name
                           )
                    FROM information_schema.columns
                    WHERE table_schema = %s AND table_name = %s
                    ORDER BY ordinal_position
                    """,
                    (locator.schema_name, locator.table),
                )
                destination_rows = cursor.fetchall()
                destination_types = _column_data_types(cursor, locator)
                source_names = {column.name for column in source_schema.columns}
                for row in destination_rows:
                    if row[0] in source_names and row[9]:
                        _owned_sequence_settings(cursor, locator, str(row[0]))
                cursor.execute(
                    """
                    SELECT a.attname
                    FROM pg_index i
                    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
                    JOIN pg_class c ON c.oid = i.indrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = %s AND c.relname = %s AND i.indisprimary
                    ORDER BY a.attnum
                    """,
                    (locator.schema_name, locator.table),
                )
                primary_key = tuple(str(row[0]) for row in cursor.fetchall())
                cursor.execute(
                    """
                    SELECT tc.constraint_name, kcu.column_name
                    FROM information_schema.table_constraints AS tc
                    JOIN information_schema.key_column_usage AS kcu
                     ON tc.constraint_catalog = kcu.constraint_catalog
                     AND tc.constraint_schema = kcu.constraint_schema
                     AND tc.constraint_name = kcu.constraint_name
                     AND tc.table_schema = kcu.table_schema
                     AND tc.table_name = kcu.table_name
                    WHERE tc.table_schema = %s AND tc.table_name = %s
                      AND tc.constraint_type = 'UNIQUE'
                    ORDER BY tc.constraint_name, kcu.ordinal_position
                    """,
                    (locator.schema_name, locator.table),
                )
                unique_columns: dict[str, list[str]] = {}
                for constraint_name, column_name in cursor.fetchall():
                    unique_columns.setdefault(str(constraint_name), []).append(str(column_name))

            destination_columns = tuple(
                ColumnSchema(
                    name=str(row[0]),
                    data_type=destination_types[str(row[0])],
                    nullable=row[2] == "YES",
                )
                for row in destination_rows
            )
            destination_names = {column.name for column in destination_columns}
            generated = {str(row[0]) for row in destination_rows if row[5] == "ALWAYS"}
            transferable_schema = ObjectSchema(
                locator=source_schema.locator,
                columns=tuple(
                    column for column in source_schema.columns if column.name not in generated
                ),
                primary_key=source_schema.primary_key,
                unique_constraints=source_schema.unique_constraints,
                estimated_rows=source_schema.estimated_rows,
                native_column_types=tuple(
                    item for item in source_schema.native_column_types if item[0] not in generated
                ),
            )
            for row in destination_rows:
                (
                    name,
                    _type,
                    nullable,
                    _precision,
                    _scale,
                    generated_kind,
                    identity,
                    _generation,
                    default,
                    _owned_sequence,
                ) = row
                if (
                    source_names
                    and name not in source_names
                    and name not in source_schema.removed_columns
                    and nullable == "NO"
                    and not default
                    and generated_kind != "ALWAYS"
                    and identity != "YES"
                ):
                    raise ConnectorError(
                        TransferErrorCode.SCHEMA_DRIFT,
                        f"Required destination column '{name}' is missing from the source schema.",
                        retryable=False,
                        field_errors={
                            f"Destination column {name}": "This required column has no source value or destination default."
                        },
                    )
            if isinstance(write_policy, PostgresUpsertPolicy):
                keys = tuple(write_policy.conflict_columns)
                if not source_names:
                    raise ConnectorError(
                        TransferErrorCode.SCHEMA_DRIFT,
                        "The current source schema is unavailable for the selected upsert key.",
                        retryable=False,
                    )
                if not set(keys).issubset(source_names & destination_names):
                    raise ConnectorError(
                        TransferErrorCode.SCHEMA_DRIFT,
                        "The destination upsert key includes a column missing from the current schema.",
                        retryable=False,
                        field_errors={
                            "Write policy": "Every upsert key column must exist in both current schemas."
                        },
                    )
                unique_keys = {frozenset(primary_key)}
                unique_keys.update(frozenset(items) for items in unique_columns.values())
                if frozenset(keys) not in unique_keys:
                    raise ConnectorError(
                        TransferErrorCode.DESTINATION_CONFLICT,
                        "The destination upsert key does not match a current unique constraint.",
                        retryable=False,
                        field_errors={
                            "Write policy": "Choose conflict columns that match a destination primary or unique key."
                        },
                    )
            _validate_generated_key_policy(source_schema, write_policy)
            with conn.cursor() as cursor:
                _validate_destination_column_casts(cursor, locator, transferable_schema)
            if not (
                isinstance(write_policy, PostgresReplacePolicy)
                and write_policy.schema_policy == "recreate"
            ):
                validate_decimal_destination_schema(
                    transferable_schema.columns, destination_columns
                )
            return ObjectSchema(
                locator=locator,
                columns=destination_columns,
                primary_key=primary_key,
                unique_constraints=tuple(tuple(items) for items in unique_columns.values()),
            )
        except psycopg.Error as exc:
            raise _postgres_connector_error(exc, operation="destination readiness check") from exc
        finally:
            conn.close()

    def count_rows(self, credentials, locator: Locator) -> int | None:
        """Return the exact destination row count, or zero when the table is new."""

        if not isinstance(locator, PostgresTableLocator):
            raise ConnectorError(
                TransferErrorCode.DESTINATION_NOT_FOUND, "PostgreSQL locator is invalid."
            )
        conn = connect(credentials, self.settings)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM information_schema.tables
                        WHERE table_schema = %s AND table_name = %s
                    )
                    """,
                    (locator.schema_name, locator.table),
                )
                exists_row = cursor.fetchone()
                if not exists_row or not exists_row[0]:
                    return 0
                cursor.execute(
                    sql.SQL("SELECT COUNT(*) FROM {}").format(
                        sql.Identifier(locator.schema_name, locator.table)
                    )
                )
                count_row = cursor.fetchone()
                return int(count_row[0]) if count_row else 0
        finally:
            conn.close()

    def extract(
        self, credentials, locator: Locator, *, batch_rows: int, batch_bytes: int
    ) -> Iterator[TransferBatch]:
        if not isinstance(locator, PostgresTableLocator):
            raise ConnectorError(
                TransferErrorCode.SOURCE_NOT_FOUND, "PostgreSQL locator is invalid."
            )
        schema = self.inspect_object(credentials, locator)
        native_types = dict(schema.native_column_types)
        polars_schema = {column.name: _polars_type(column.data_type) for column in schema.columns}
        # Convert values without a lossless Polars dtype on the server before
        # psycopg or Polars can coerce them into a narrower representation.
        selections = [
            _extract_expression(
                column.name,
                native_types.get(column.name, column.data_type),
                polars_schema[column.name],
            )
            for column in schema.columns
        ]
        decimal_columns = [
            (index, column.name)
            for index, column in enumerate(schema.columns)
            if isinstance(polars_schema[column.name], pl.Decimal)
        ]
        conn = connect(credentials, self.settings)
        try:
            conn.autocommit = False
            # Set the transaction snapshot before declaring the server-side
            # cursor; psycopg cannot execute SET through that cursor.
            with conn.cursor() as transaction_cursor:
                transaction_cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                # PostgreSQL's default interval text depends on IntervalStyle.
                # ISO 8601 preserves component signs when another server parses
                # the extracted value under a different setting.
                transaction_cursor.execute("SET LOCAL intervalstyle = 'iso_8601'")
                # Ranges, arrays and composites embed dates and floats in their
                # text. Fix both forms so that server settings cannot change them.
                transaction_cursor.execute("SET LOCAL datestyle = 'ISO'")
                transaction_cursor.execute("SET LOCAL extra_float_digits = 3")
                _reject_nested_money(transaction_cursor, locator)
            with conn.cursor(name=f"dm_{uuid4().hex}") as cursor:
                query = sql.SQL("SELECT {} FROM {}").format(
                    sql.SQL(", ").join(selections),
                    sql.Identifier(locator.schema_name, locator.table),
                )
                cursor.execute(query)
                sequence = 1
                while True:
                    try:
                        rows = cursor.fetchmany(batch_rows)
                    except psycopg.DataError as exc:
                        if exc.sqlstate is not None:
                            raise
                        # psycopg, not the server, rejected a value that Python's
                        # date and time types cannot hold.
                        raise ConnectorError(
                            TransferErrorCode.UNSUPPORTED_TYPE,
                            "The source has a date or time value that cannot be transferred, "
                            "such as infinity, 24:00, or a year outside 1 to 9999.",
                            retryable=False,
                        ) from None
                    if not rows:
                        break
                    _reject_non_finite_decimals(rows, decimal_columns)
                    frame = pl.DataFrame(rows, schema=polars_schema, orient="row")
                    batches = tuple(
                        bounded_frame_batches(
                            frame,
                            batch_rows=batch_rows,
                            batch_bytes=batch_bytes,
                            sequence_start=sequence,
                        )
                    )
                    yield from batches
                    sequence += len(batches)
        finally:
            conn.close()

    def prepare_diagnostic_destination(self, credentials, locator, schema, write_policy, *, run_id):
        """Use the ordinary writer with a strict create-only scratch contract."""
        return self.prepare_destination(
            credentials, locator, schema, write_policy, run_id=run_id, diagnostic_create_only=True
        )

    def prepare_destination(
        self,
        credentials,
        locator: Locator,
        schema: ObjectSchema,
        write_policy: WritePolicy,
        *,
        run_id: str,
        diagnostic_create_only: bool = False,
        matrix_fence=None,
    ) -> LoadSession:
        self._matrix_fence = matrix_fence
        if not isinstance(locator, PostgresTableLocator):
            raise ConnectorError(
                TransferErrorCode.DESTINATION_NOT_FOUND, "PostgreSQL locator is invalid."
            )
        if diagnostic_create_only and (
            not isinstance(write_policy, PostgresReplacePolicy)
            or write_policy.schema_policy != "require_compatible"
            or schema.removed_columns
        ):
            raise ConnectorError(
                TransferErrorCode.PERMISSION_DENIED,
                "The diagnostic writer requires a create-only scratch table.",
            )
        staging = f"dm_stage_{run_id.replace('-', '')[:12]}"
        columns = [column.name for column in schema.columns]
        primary_key = tuple(getattr(write_policy, "primary_key_columns", ()) or ())
        auto_increment_primary_key = str(
            getattr(write_policy, "auto_increment_primary_key", "") or ""
        ).strip()
        if auto_increment_primary_key:
            if auto_increment_primary_key in columns:
                raise ConnectorError(
                    TransferErrorCode.SCHEMA_DRIFT,
                    "The generated primary-key name already exists in the source schema.",
                    retryable=False,
                )
            primary_key = (auto_increment_primary_key,)
        elif not primary_key:
            primary_key = tuple(schema.primary_key)
        available_columns = set(columns)
        if auto_increment_primary_key:
            available_columns.add(auto_increment_primary_key)
        if primary_key and not set(primary_key).issubset(available_columns):
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "The source primary key refers to columns that are missing from its schema.",
                retryable=False,
            )
        conn = connect(credentials, self.settings)
        staging_sequence = ""
        override_identity = False
        supplied_sequence_columns: list[str] = []
        float_targets: dict[str, str] = {}
        money_columns: dict[str, str] = {}
        definitions = [
            sql.SQL("{} {}").format(
                sql.Identifier(column.name),
                sql.SQL(_pg_type(column.data_type)),  # type: ignore[arg-type]
            )
            for column in schema.columns
        ]
        if auto_increment_primary_key:
            definitions.append(
                sql.SQL("{} BIGINT GENERATED BY DEFAULT AS IDENTITY").format(
                    sql.Identifier(auto_increment_primary_key)
                )
            )
        if primary_key:
            definitions.append(
                sql.SQL("PRIMARY KEY ({})").format(
                    sql.SQL(", ").join(sql.Identifier(name) for name in primary_key)
                )
            )
        col_defs = sql.SQL(", ").join(definitions)
        try:
            generated_columns: set[str] = set()
            with conn.cursor() as cursor:
                if matrix_fence is not None and not matrix_fence.creates:
                    from app.services.diagnostic_matrix_verification import (
                        require_verified_baseline,
                    )

                    # Keep the exclusive relation lock through staging and publication.
                    # No concurrent DDL or DML can replace the verified baseline.
                    cursor.execute("SET LOCAL lock_timeout = '5s'")
                    cursor.execute("SET LOCAL statement_timeout = '10s'")
                    cursor.execute(
                        sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(
                            sql.Identifier(locator.schema_name, locator.table)
                        )
                    )
                    require_verified_baseline(
                        self._matrix_read_cursor(
                            cursor,
                            locator,
                            expected_identity=matrix_fence.expected_identity,
                            case=matrix_fence.case,
                            seed=True,
                            limits=matrix_fence.limits,
                        )
                    )
                if matrix_fence is not None:
                    matrix_fence.authorize()
                recreates_schema = (
                    isinstance(write_policy, PostgresReplacePolicy)
                    and write_policy.schema_policy == "recreate"
                )
                if diagnostic_create_only:
                    cursor.execute(
                        sql.SQL("CREATE TABLE {} ({})").format(
                            sql.Identifier(locator.schema_name, locator.table), col_defs
                        )
                    )
                destination_exists = False
                if not recreates_schema and not diagnostic_create_only:
                    destination_exists = _lock_existing_destination(
                        cursor, locator, exclusive=bool(schema.removed_columns)
                    )
                    if (
                        not destination_exists
                        and isinstance(write_policy, (PostgresAppendPolicy, PostgresReplacePolicy))
                        and write_policy.allow_create is False
                    ):
                        raise ConnectorError(
                            TransferErrorCode.DESTINATION_NOT_FOUND,
                            "The selected PostgreSQL destination table no longer exists.",
                            retryable=False,
                        )
                    cursor.execute(
                        """
                        SELECT column_name, is_generated, is_identity, identity_generation,
                               pg_get_serial_sequence(
                                   quote_ident(table_schema) || '.' || quote_ident(table_name),
                                   column_name
                               )
                        FROM information_schema.columns
                        WHERE table_schema = %s
                          AND table_name = %s
                        """,
                        (locator.schema_name, locator.table),
                    )
                    for (
                        column_name,
                        is_generated,
                        is_identity,
                        identity_generation,
                        sequence_name,
                    ) in cursor.fetchall():
                        name = str(column_name)
                        if is_identity == "YES":
                            if name in columns:
                                if identity_generation == "ALWAYS":
                                    override_identity = True
                            else:
                                generated_columns.add(name)
                        elif is_generated == "ALWAYS":
                            generated_columns.add(name)
                        if name in columns and sequence_name:
                            supplied_sequence_columns.append(name)
                    transferable_schema = ObjectSchema(
                        locator=schema.locator,
                        columns=tuple(
                            column
                            for column in schema.columns
                            if column.name not in generated_columns
                        ),
                        primary_key=schema.primary_key,
                        unique_constraints=schema.unique_constraints,
                        estimated_rows=schema.estimated_rows,
                        native_column_types=tuple(
                            item
                            for item in schema.native_column_types
                            if item[0] not in generated_columns
                        ),
                    )
                    _validate_existing_decimal_columns(cursor, locator, transferable_schema)
                    if isinstance(write_policy, PostgresUpsertPolicy):
                        _validate_upsert_policy(cursor, locator, schema, write_policy)
                    for column_name in supplied_sequence_columns:
                        _owned_sequence_settings(cursor, locator, column_name)
                    if destination_exists:
                        _validate_destination_column_casts(cursor, locator, transferable_schema)
                if not diagnostic_create_only and not destination_exists:
                    cursor.execute(
                        sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(
                            sql.Identifier(locator.schema_name)
                        )
                    )
                if recreates_schema:
                    # Build the complete replacement without touching the live
                    # table. finalize() performs the destructive swap atomically.
                    cursor.execute(
                        sql.SQL("CREATE TABLE {} ({})").format(
                            sql.Identifier(locator.schema_name, staging), col_defs
                        )
                    )
                else:
                    if not diagnostic_create_only and not destination_exists:
                        cursor.execute(
                            sql.SQL("CREATE TABLE IF NOT EXISTS {} ({})").format(
                                sql.Identifier(locator.schema_name, locator.table), col_defs
                            )
                        )
                        # Another session may have created the table since the first check.
                        _lock_existing_destination(
                            cursor, locator, exclusive=bool(schema.removed_columns)
                        )
                        _validate_existing_decimal_columns(cursor, locator, schema)
                        _validate_destination_column_casts(cursor, locator, schema)
                    destination_types = {
                        name: data_type
                        for name, data_type in _column_data_types(cursor, locator).items()
                        if name in columns
                    }
                    float_targets = {
                        column_name: float_type
                        for column_name, data_type in destination_types.items()
                        if (float_type := _postgres_float_type(data_type)) is not None
                    }
                    money_columns = {
                        column.name: "NUMERIC"
                        for column in schema.columns
                        if column.data_type.casefold() == "money"
                        and destination_types.get(column.name) == "money"
                        and column.name not in generated_columns
                    }
                    money_arrays = {
                        name
                        for name, native_type in schema.native_column_types
                        if native_type == "money[]" and name not in generated_columns
                    }
                    if money_arrays:
                        exact_types = _exact_column_types(cursor, locator)
                        money_columns.update(
                            (name, "NUMERIC[]")
                            for name in sorted(money_arrays)
                            if exact_types.get(name) == "money[]"
                        )
                    if schema.removed_columns:
                        # LOCK without ONLY includes all current descendants and
                        # prevents concurrent index creation or partition changes.
                        # Check after CREATE so a target created by another session
                        # since the earlier existence query is protected as well.
                        # The load transaction retains these locks until commit/abort.
                        cursor.execute(
                            sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(
                                sql.Identifier(locator.schema_name, locator.table)
                            )
                        )
                        _reject_removed_destination_keys(cursor, locator, schema.removed_columns)
                    cursor.execute(
                        sql.SQL(
                            "CREATE TABLE {} (LIKE {} INCLUDING DEFAULTS INCLUDING GENERATED)"
                        ).format(
                            sql.Identifier(locator.schema_name, staging),
                            sql.Identifier(locator.schema_name, locator.table),
                        )
                    )
                    for column_name in generated_columns:
                        cursor.execute(
                            sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                                sql.Identifier(locator.schema_name, staging),
                                sql.Identifier(column_name),
                            )
                        )
                    for column_name, staged_type in money_columns.items():
                        # COPY would parse the amount with the destination's
                        # lc_monetary, so stage a locale-independent number.
                        cursor.execute(
                            sql.SQL(
                                "ALTER TABLE {0} ALTER COLUMN {1} DROP DEFAULT, "
                                "ALTER COLUMN {1} TYPE {2} USING {1}::{2}"
                            ).format(
                                sql.Identifier(locator.schema_name, staging),
                                sql.Identifier(column_name),
                                sql.SQL(staged_type),  # type: ignore[arg-type]
                            )
                        )
                    for column_name in schema.removed_columns:
                        cursor.execute(
                            sql.SQL("ALTER TABLE {} DROP COLUMN IF EXISTS {}").format(
                                sql.Identifier(locator.schema_name, locator.table),
                                sql.Identifier(column_name),
                            )
                        )
                        cursor.execute(
                            sql.SQL("ALTER TABLE {} DROP COLUMN IF EXISTS {}").format(
                                sql.Identifier(locator.schema_name, staging),
                                sql.Identifier(column_name),
                            )
                        )
                    if isinstance(write_policy, PostgresUpsertPolicy):
                        cursor.execute(
                            """
                            SELECT column_name
                            FROM information_schema.columns
                            WHERE table_schema = %s AND table_name = %s
                            """,
                            (locator.schema_name, locator.table),
                        )
                        used_names = {str(row[0]) for row in cursor.fetchall()}
                        candidate = "dm_row_number"
                        suffix = 1
                        while candidate in used_names:
                            candidate = f"dm_row_number_{suffix}"
                            suffix += 1
                        cursor.execute(
                            sql.SQL("ALTER TABLE {} ADD COLUMN {} BIGSERIAL").format(
                                sql.Identifier(locator.schema_name, staging),
                                sql.Identifier(candidate),
                            )
                        )
                        staging_sequence = candidate
        except Exception:
            try:
                conn.rollback()
            except Exception as exc:
                _log_postgres_cleanup_failure(
                    "PostgreSQL destination rollback failed during preparation", exc
                )
            try:
                conn.close()
            except Exception as exc:
                _log_postgres_cleanup_failure(
                    "PostgreSQL destination close failed during preparation", exc
                )
            raise
        self._load_conn = conn
        writable_columns = tuple(column for column in columns if column not in generated_columns)
        self._load_credentials = dict(credentials)
        return LoadSession(
            locator=locator,
            write_policy=write_policy,
            staging_name=staging,
            columns=writable_columns,
            metadata={
                "diagnostic_create_only": "true" if diagnostic_create_only else "",
                "staging_sequence": staging_sequence,
                "override_identity": "true" if override_identity else "",
                "supplied_sequence_columns": json.dumps(supplied_sequence_columns),
                "float_targets": json.dumps(float_targets),
                "money_columns": json.dumps(money_columns),
            },
        )

    def write_batch(self, load_session: LoadSession, batch: TransferBatch) -> BatchWriteResult:
        conn = self._load_conn
        if conn is None:
            raise ConnectorError(
                TransferErrorCode.INTERNAL_ERROR, "Destination session is not open."
            )
        locator = load_session.locator
        assert isinstance(locator, PostgresTableLocator)
        buffer = io.StringIO()
        frame: pl.DataFrame = batch.frame.select(list(load_session.columns))
        _validate_float_batch(
            frame,
            json.loads(load_session.metadata.get("float_targets", "{}")),
        )
        for row in frame.iter_rows():
            fields = []
            for value in row:
                if value is None:
                    fields.append(r"\N")
                    continue
                if isinstance(value, bytes):
                    value = r"\x" + value.hex()
                field = io.StringIO()
                csv.writer(field, quoting=csv.QUOTE_ALL, lineterminator="").writerow([value])
                fields.append(field.getvalue())
            buffer.write(",".join(fields) + "\n")
        buffer.seek(0)
        copy_sql = sql.SQL("COPY {} ({}) FROM STDIN WITH (FORMAT CSV, NULL '\\N')").format(
            sql.Identifier(locator.schema_name, load_session.staging_name),
            sql.SQL(", ").join(sql.Identifier(name) for name in load_session.columns),
        )
        try:
            with conn.cursor() as cursor:
                with cursor.copy(copy_sql) as copy:
                    copy.write(buffer.getvalue())
        except psycopg.Error as exc:
            raise _postgres_connector_error(exc, operation="batch write") from None
        return BatchWriteResult(
            rows_acknowledged=batch.row_count, bytes_acknowledged=batch.byte_count
        )

    def finalize(self, load_session: LoadSession) -> DestinationManifest:
        conn = self._load_conn
        if conn is None:
            raise ConnectorError(
                TransferErrorCode.INTERNAL_ERROR, "Destination session is not open."
            )
        locator = load_session.locator
        assert isinstance(locator, PostgresTableLocator)
        policy = load_session.write_policy
        columns = sql.SQL(", ").join(sql.Identifier(name) for name in load_session.columns)
        dest = sql.Identifier(locator.schema_name, locator.table)
        stage = sql.Identifier(locator.schema_name, load_session.staging_name)
        identity_override = (
            sql.SQL(" OVERRIDING SYSTEM VALUE")
            if load_session.metadata.get("override_identity")
            else sql.SQL("")
        )
        supplied_sequence_columns = json.loads(
            load_session.metadata.get("supplied_sequence_columns", "[]")
        )
        upsert_expected_rows: int | None = None
        try:
            with conn.cursor() as cursor:
                fence = getattr(self, "_matrix_fence", None)
                if fence is not None:
                    fence.authorize()
                _validate_staged_money(
                    cursor, stage, json.loads(load_session.metadata.get("money_columns", "{}"))
                )
                if supplied_sequence_columns:
                    _advance_owned_sequences(
                        cursor, locator, load_session.staging_name, supplied_sequence_columns
                    )
                if (
                    isinstance(policy, PostgresAppendPolicy)
                    or load_session.metadata.get("diagnostic_create_only") == "true"
                ):
                    cursor.execute(
                        sql.SQL("INSERT INTO {} ({}){} SELECT {} FROM {}").format(
                            dest, columns, identity_override, columns, stage
                        )
                    )
                    loaded = cursor.rowcount
                elif isinstance(policy, PostgresUpsertPolicy):
                    conflict = sql.SQL(", ").join(
                        sql.Identifier(name) for name in policy.conflict_columns
                    )
                    source = sql.SQL("SELECT {} FROM {}").format(columns, stage)
                    update_columns = [
                        name for name in load_session.columns if name not in policy.conflict_columns
                    ]
                    if load_session.metadata.get("staging_sequence"):
                        nullable = sql.SQL(" OR ").join(
                            sql.SQL("{} IS NULL").format(sql.Identifier(name))
                            for name in policy.conflict_columns
                        )
                        non_null = sql.SQL(" AND ").join(
                            sql.SQL("{} IS NOT NULL").format(sql.Identifier(name))
                            for name in policy.conflict_columns
                        )
                        sequence = sql.Identifier(load_session.metadata["staging_sequence"])
                        source = sql.SQL(
                            "SELECT {columns} FROM {stage} WHERE {nullable} "
                            "UNION ALL "
                            "SELECT {columns} FROM ("
                            "SELECT DISTINCT ON ({conflict}) {columns} FROM {stage} "
                            "WHERE {non_null} ORDER BY {conflict}, {sequence} DESC"
                            ") AS dm_non_null"
                        ).format(
                            nullable=nullable,
                            non_null=non_null,
                            conflict=conflict,
                            columns=columns,
                            stage=stage,
                            sequence=sequence,
                        )
                        if policy.action == "update" and update_columns:
                            upsert_expected_rows = _upsert_source_row_count(
                                cursor,
                                stage=stage,
                                conflict_columns=policy.conflict_columns,
                                staging_sequence=load_session.metadata["staging_sequence"],
                            )
                    if policy.action == "ignore":
                        cursor.execute(
                            sql.SQL("INSERT INTO {} ({}){} {} ON CONFLICT ({}) DO NOTHING").format(
                                dest, columns, identity_override, source, conflict
                            )
                        )
                    else:
                        if update_columns:
                            assignments = sql.SQL(", ").join(
                                sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(name))
                                for name in update_columns
                            )
                            cursor.execute(
                                sql.SQL(
                                    "INSERT INTO {} ({}){} {} ON CONFLICT ({}) DO UPDATE SET {}"
                                ).format(
                                    dest, columns, identity_override, source, conflict, assignments
                                )
                            )
                        else:
                            # An upsert whose conflict key contains every column
                            # has nothing to update. PostgreSQL rejects an empty
                            # SET clause, so treat it as an idempotent no-op.
                            cursor.execute(
                                sql.SQL(
                                    "INSERT INTO {} ({}){} {} ON CONFLICT ({}) DO NOTHING"
                                ).format(dest, columns, identity_override, source, conflict)
                            )
                    loaded = cursor.rowcount
                elif (
                    isinstance(policy, PostgresReplacePolicy) and policy.schema_policy == "recreate"
                ):
                    cursor.execute(sql.SQL("SELECT COUNT(*) FROM {}").format(stage))
                    row = cursor.fetchone()
                    loaded = int(row[0]) if row else 0
                    cursor.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(dest))
                    cursor.execute(
                        sql.SQL("ALTER TABLE {} RENAME TO {}").format(
                            stage, sql.Identifier(locator.table)
                        )
                    )
                else:
                    cursor.execute(sql.SQL("DELETE FROM {}").format(dest))
                    cursor.execute(
                        sql.SQL("INSERT INTO {} ({}){} SELECT {} FROM {}").format(
                            dest, columns, identity_override, columns, stage
                        )
                    )
                    loaded = cursor.rowcount
                if not (
                    isinstance(policy, PostgresReplacePolicy) and policy.schema_policy == "recreate"
                ):
                    cursor.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(stage))
                cursor.execute(
                    """
                    SELECT c.oid::text
                    FROM pg_class AS c
                    JOIN pg_namespace AS n ON n.oid = c.relnamespace
                    WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r', 'p')
                    """,
                    (locator.schema_name, locator.table),
                )
                identity_row = cursor.fetchone()
                if identity_row is None or not identity_row[0]:
                    raise ConnectorError(
                        TransferErrorCode.DESTINATION_NOT_FOUND,
                        "PostgreSQL did not confirm the diagnostic target identity.",
                        retryable=False,
                    )
                remote_identity = f"postgres-oid:{identity_row[0]}"
        except psycopg.Error as exc:
            raise _postgres_connector_error(exc, operation="destination finalization") from None
        details = (
            {"expected_rows": str(upsert_expected_rows)} if upsert_expected_rows is not None else {}
        )
        manifest = DestinationManifest(
            locator=locator,
            rows=int(loaded or 0),
            bytes=0,
            remote_id=remote_identity,
            details=details,
        )
        try:
            conn.commit()
        except psycopg.Error as exc:
            self._load_conn = None
            try:
                conn.close()
            except Exception as close_exc:
                _log_postgres_cleanup_failure(
                    "PostgreSQL destination close failed after uncertain commit", close_exc
                )
            raise ConnectorError(
                TransferErrorCode.PUBLISH_UNCERTAIN,
                "PostgreSQL did not confirm whether the destination transaction committed.",
                retryable=False,
            ) from exc
        self._load_conn = None
        try:
            conn.close()
        except Exception as exc:
            # COMMIT was confirmed. A cleanup failure must not turn a completed
            # destination write into a retryable or ambiguous publication.
            _log_postgres_cleanup_failure("PostgreSQL destination close failed after commit", exc)
        return manifest

    def abort(self, load_session: LoadSession) -> AbortResult:
        conn = self._load_conn
        if conn is None:
            return AbortResult.ROLLED_BACK
        rollback_error: Exception | None = None
        try:
            # Destination preparation and staging remain in one transaction;
            # rollback removes uncommitted staging and preserves live data.
            try:
                conn.rollback()
            except Exception as exc:
                rollback_error = exc
                _log_postgres_cleanup_failure("PostgreSQL destination rollback failed", exc)
        finally:
            self._load_conn = None
            try:
                conn.close()
            except Exception as exc:
                _log_postgres_cleanup_failure("PostgreSQL destination close failed", exc)
        return AbortResult.ROLLED_BACK if rollback_error is None else AbortResult.UNCERTAIN


def _upsert_source_row_count(
    cursor,
    *,
    stage: sql.Composable,
    conflict_columns: list[str],
    staging_sequence: str,
) -> int:
    """Count the distinct input rows the PostgreSQL update-upsert will apply."""

    conflict = sql.SQL(", ").join(sql.Identifier(name) for name in conflict_columns)
    nullable = sql.SQL(" OR ").join(
        sql.SQL("{} IS NULL").format(sql.Identifier(name)) for name in conflict_columns
    )
    non_null = sql.SQL(" AND ").join(
        sql.SQL("{} IS NOT NULL").format(sql.Identifier(name)) for name in conflict_columns
    )
    cursor.execute(
        sql.SQL(
            "SELECT COUNT(*) FROM ("
            "SELECT 1 FROM {stage} WHERE {nullable} "
            "UNION ALL "
            "SELECT 1 FROM ("
            "SELECT DISTINCT ON ({conflict}) 1 FROM {stage} WHERE {non_null} "
            "ORDER BY {conflict}, {sequence} DESC"
            ") AS dm_non_null"
            ") AS dm_upsert_rows"
        ).format(
            stage=stage,
            nullable=nullable,
            non_null=non_null,
            conflict=conflict,
            sequence=sql.Identifier(staging_sequence),
        )
    )
    row = cursor.fetchone()
    return int(row[0]) if row else 0


def _owned_sequence_settings(
    cursor, locator: PostgresTableLocator, column_name: str
) -> tuple[str, int]:
    cursor.execute(
        "SELECT pg_get_serial_sequence(quote_ident(%s) || '.' || quote_ident(%s), %s)",
        (locator.schema_name, locator.table, column_name),
    )
    row = cursor.fetchone()
    sequence_name = str(row[0]) if row and row[0] else ""
    if not sequence_name:
        raise ConnectorError(
            TransferErrorCode.SCHEMA_DRIFT,
            "The destination sequence for this generated key could not be found.",
            retryable=False,
        )
    cursor.execute(
        "SELECT seqincrement, seqcache, has_sequence_privilege(%s::regclass, 'UPDATE') "
        "FROM pg_sequence WHERE seqrelid = %s::regclass",
        (sequence_name, sequence_name),
    )
    row = cursor.fetchone()
    if not row:
        raise ConnectorError(
            TransferErrorCode.SCHEMA_DRIFT,
            "The destination sequence settings could not be read.",
            retryable=False,
        )
    if int(row[1]) != 1:
        raise ConnectorError(
            TransferErrorCode.SCHEMA_DRIFT,
            "Explicit sequence-backed key values require a sequence with CACHE 1. Change the sequence "
            "cache and reconnect sessions holding cached values before running this route.",
            retryable=False,
        )
    if not row[2]:
        raise ConnectorError(
            TransferErrorCode.PERMISSION_DENIED,
            "Writing explicit sequence-backed key values requires UPDATE permission on the destination "
            "sequence.",
            retryable=False,
        )
    return sequence_name, int(row[0])


def _sequence_boundary(
    cursor,
    aggregate: sql.SQL,
    column_name: str,
    destination: sql.Identifier,
    staging: sql.Identifier,
) -> int | None:
    column = sql.Identifier(column_name)
    cursor.execute(
        sql.SQL(
            "SELECT {}(dm_sequence_value) FROM ("
            "SELECT {} AS dm_sequence_value FROM {} UNION ALL "
            "SELECT {} AS dm_sequence_value FROM {}"
            ") AS dm_sequence_values"
        ).format(aggregate, column, destination, column, staging)
    )
    row = cursor.fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _advance_owned_sequences(
    cursor,
    locator: PostgresTableLocator,
    staging_name: str,
    sequence_columns: list[str],
) -> None:
    """Reserve keys for explicitly loaded sequence-backed columns."""

    destination = sql.Identifier(locator.schema_name, locator.table)
    staging = sql.Identifier(locator.schema_name, staging_name)
    for column_name in sequence_columns:
        sequence_name, increment = _owned_sequence_settings(cursor, locator, column_name)
        aggregate = sql.SQL("MAX") if increment > 0 else sql.SQL("MIN")
        loaded_boundary = _sequence_boundary(cursor, aggregate, column_name, destination, staging)
        if loaded_boundary is None:
            continue
        cursor.execute("SELECT nextval(%s::regclass)", (sequence_name,))
        row = cursor.fetchone()
        next_value = int(row[0])
        if (increment > 0 and loaded_boundary <= next_value) or (
            increment < 0 and loaded_boundary >= next_value
        ):
            continue
        cursor.execute(
            "SELECT n.nspname, c.relname, pg_has_role(c.relowner, 'USAGE') "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.oid = %s::regclass",
            (sequence_name,),
        )
        sequence_row = cursor.fetchone()
        if not sequence_row or not sequence_row[2]:
            raise ConnectorError(
                TransferErrorCode.PERMISSION_DENIED,
                "Advancing this destination sequence safely requires sequence ownership. "
                "Ask its owner to run the transfer or choose a generated destination key.",
                retryable=False,
            )
        sequence_identifier = sql.Identifier(str(sequence_row[0]), str(sequence_row[1]))
        # Acquire the sequence lock without changing its value. A concurrent
        # nextval may have run since the preliminary check above, so the final
        # value must be read only after this lock has been acquired.
        cursor.execute(sql.SQL("ALTER SEQUENCE {} CACHE 1").format(sequence_identifier))
        cursor.execute(sql.SQL("SELECT last_value, is_called FROM {}").format(sequence_identifier))
        sequence_state = cursor.fetchone()
        if sequence_state is None:
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "The destination sequence state could not be read.",
                retryable=False,
            )
        next_available = int(sequence_state[0]) + (increment if sequence_state[1] else 0)
        # A writer may have completed while the lock was pending. Include its
        # row as well as any values reserved by nextval but not inserted yet.
        latest_boundary = _sequence_boundary(cursor, aggregate, column_name, destination, staging)
        if latest_boundary is None:
            latest_boundary = loaded_boundary
        restart_value = (
            max(latest_boundary + increment, next_available)
            if increment > 0
            else min(latest_boundary + increment, next_available)
        )
        if restart_value != next_available:
            cursor.execute(
                sql.SQL("ALTER SEQUENCE {} RESTART WITH {}").format(
                    sequence_identifier, sql.Literal(restart_value)
                )
            )


def _pg_type(data_type: str) -> str:
    folded = data_type.casefold()
    if folded.startswith("interval") or folded.startswith("duration"):
        return "INTERVAL"
    if folded == "bytea":
        return "BYTEA"
    decimal = _DECIMAL.fullmatch(folded)
    if decimal:
        precision_text = decimal.group("precision")
        scale_text = decimal.group("scale")
        if precision_text.casefold() == "none":
            return "NUMERIC"
        precision = int(precision_text)
        return (
            f"NUMERIC({precision}, {int(scale_text)})"
            if scale_text.casefold() != "none"
            else "NUMERIC"
        )
    if folded.startswith("datetime"):
        return (
            "TIMESTAMPTZ"
            if "time_zone=" in folded and "time_zone=none" not in folded
            else "TIMESTAMP"
        )
    if folded.startswith("timestamp"):
        return "TIMESTAMPTZ" if "with time zone" in folded else "TIMESTAMP"
    if folded == "time with time zone":
        return "TIMETZ"
    for dtype, mapped in _POLARS_TO_PG.items():
        if str(dtype).casefold() == folded:
            return mapped
    if "int" in folded:
        return "BIGINT"
    if "float" in folded or "double" in folded:
        return "DOUBLE PRECISION"
    if folded in {"real", "float4"}:
        return "REAL"
    if "decimal" in folded or folded in {"numeric", "money"}:
        return "NUMERIC"
    if "bool" in folded:
        return "BOOLEAN"
    if folded in {"date"}:
        return "DATE"
    if folded.startswith("time"):
        return "TIME"
    return "TEXT"


def _postgres_float_type(data_type: str) -> str | None:
    """Return the normalized PostgreSQL floating-point type when applicable."""

    folded = data_type.casefold()
    if folded in {"real", "float4"}:
        return "real"
    if folded in {"double precision", "float8"}:
        return "double precision"
    return None


def _is_exactly_representable_as_float(value: int | float, target_type: str) -> bool:
    """Check whether a PostgreSQL floating-point conversion preserves a numeric value."""

    try:
        if target_type == "real":
            converted = struct.unpack("!f", struct.pack("!f", value))[0]
        else:
            converted = float(value)
    except (OverflowError, ValueError, struct.error):
        return False
    return converted == value or (
        isinstance(value, float) and math.isnan(value) and math.isnan(converted)
    )


def _validate_float_batch(frame: pl.DataFrame, target_types: Mapping[str, str]) -> None:
    """Reject integer or Float64 values that a floating-point destination would round."""

    for name, target_type in target_types.items():
        dtype = frame.schema.get(name)
        if dtype not in _INTEGER_POLARS_TYPES and not (
            dtype == pl.Float64 and target_type == "real"
        ):
            continue
        if target_type not in {"real", "double precision"}:
            continue
        if any(
            value is not None and not _is_exactly_representable_as_float(value, target_type)
            for value in frame.get_column(name)
        ):
            float_name = "REAL" if target_type == "real" else "DOUBLE PRECISION"
            value_kind = "integer" if dtype in _INTEGER_POLARS_TYPES else "value"
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                f"Destination column '{name}' cannot store every source {value_kind} exactly as "
                f"{float_name}.",
                retryable=False,
                field_errors={
                    f"Destination column {name}": (
                        "At least one source value would be rounded. Choose a destination type "
                        "with sufficient precision, or set an explicit column type override if the "
                        "conversion is intentional."
                    )
                },
            )


def _validate_existing_decimal_columns(
    cursor, locator: PostgresTableLocator, schema: ObjectSchema
) -> None:
    """Reject existing destination columns that would round CSV decimals."""

    if not any(
        "decimal" in column.data_type.casefold()
        or column.data_type.casefold() in {"numeric", "decimal", "money"}
        for column in schema.columns
    ):
        return
    destination_columns = tuple(
        ColumnSchema(name=name, data_type=data_type)
        for name, data_type in _column_data_types(cursor, locator).items()
    )
    if not destination_columns:
        return
    validate_decimal_destination_schema(schema.columns, destination_columns)


def _lock_existing_destination(
    cursor, locator: PostgresTableLocator, *, exclusive: bool = False
) -> bool:
    """Block changes to an existing destination's columns until the load transaction ends.

    Without the lock, a column could be narrowed after validation and before the staging table
    copies its type. Returns whether the table exists.
    """

    cursor.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r', 'p', 'v', 'f'))",
        (locator.schema_name, locator.table),
    )
    if not cursor.fetchone()[0]:
        return False
    table = sql.Identifier(locator.schema_name, locator.table)
    if exclusive:
        # Dropping columns needs this lock later. Taking it now avoids a deadlock between two loads.
        cursor.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(table))
    else:
        # A query takes the ACCESS SHARE lock that column changes conflict with. Unlike LOCK TABLE,
        # it also accepts foreign tables. Other sessions can still read and write.
        cursor.execute(sql.SQL("SELECT FROM {} LIMIT 0").format(table))
    return True


def _exact_column_types(cursor, locator: PostgresTableLocator) -> dict[str, str]:
    """Return full column types with domains replaced by the types beneath them.

    Array elements and type modifiers are kept. Composites and custom ranges also list their
    member types, as in ``quote<text, numeric(10,2)>``.
    """

    cursor.execute(
        """
        SELECT a.attname, a.atttypid, a.atttypmod
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY a.attnum
        """,
        (locator.schema_name, locator.table),
    )
    known: dict[tuple[int, int], str] = {}
    return {
        str(name): _resolve_type(cursor, type_oid, modifier, known)
        for name, type_oid, modifier in cursor.fetchall()
    }


def _resolve_type(cursor, type_oid: int, modifier: int, known: dict[tuple[int, int], str]) -> str:
    """Describe one type for ``_exact_column_types``."""

    if (type_oid, modifier) in known:
        return known[type_oid, modifier]
    cursor.execute(
        """
        SELECT format_type(t.oid, %s), t.typtype::text, t.typbasetype, t.typtypmod, t.typrelid,
               CASE WHEN t.typlen = -1 THEN t.typelem ELSE 0 END,
               t.typnamespace = 'pg_catalog'::regnamespace
        FROM pg_type t WHERE t.oid = %s
        """,
        (modifier, type_oid),
    )
    name, kind, base_oid, base_modifier, relation_oid, element_oid, built_in = cursor.fetchone()
    members: list[tuple[int, int]] = []
    if kind == "d":
        name = _resolve_type(cursor, base_oid, base_modifier, known)
    elif element_oid:
        name = _resolve_type(cursor, element_oid, modifier, known) + "[]"
    elif kind == "c":
        cursor.execute(
            "SELECT atttypid, atttypmod FROM pg_attribute "
            "WHERE attrelid = %s AND attnum > 0 AND NOT attisdropped ORDER BY attnum",
            (relation_oid,),
        )
        members = cursor.fetchall()
    elif kind in {"r", "m"} and not built_in:
        cursor.execute(
            sql.SQL("SELECT rngsubtype, -1 FROM pg_range WHERE {} = %s").format(
                sql.Identifier("rngtypid" if kind == "r" else "rngmultitypid")
            ),
            (type_oid,),
        )
        members = cursor.fetchall()
    if members:
        resolved = (_resolve_type(cursor, oid, member, known) for oid, member in members)
        name = f"{name}<{', '.join(resolved)}>"
    known[type_oid, modifier] = str(name)
    return str(name)


def _resolve_nested_domain(data_type: str, exact_type: str) -> str:
    """Correct the catalog type of a domain over another domain.

    ``information_schema`` looks through one domain only and calls anything deeper USER-DEFINED.
    """

    if data_type != "USER-DEFINED":
        return data_type
    if exact_type.endswith("[]"):
        return "ARRAY"
    decimal = re.fullmatch(r"numeric\((\d+),(-?\d+)\)", exact_type)
    if decimal:
        return f"Decimal(precision={decimal[1]}, scale={decimal[2]})"
    base_type = _TYPE_MODIFIER.sub("", exact_type)
    return base_type if postgres_transfer_type(base_type) == base_type else data_type


def _column_data_types(cursor, locator: PostgresTableLocator) -> dict[str, str]:
    """Return destination column types in the form used for schema comparison."""

    cursor.execute(
        """
        SELECT column_name, data_type, numeric_precision, numeric_scale
        FROM information_schema.columns
        WHERE table_schema = %s AND table_name = %s
        """,
        (locator.schema_name, locator.table),
    )
    data_types = {
        str(name): (
            f"Decimal(precision={precision}, scale={scale if scale is not None else 0})"
            if data_type in {"numeric", "decimal"} and precision is not None
            else str(data_type)
        )
        for name, data_type, precision, scale in cursor.fetchall()
    }
    if "USER-DEFINED" not in data_types.values():
        return data_types
    exact_types = _exact_column_types(cursor, locator)
    return {
        name: _resolve_nested_domain(data_type, exact_types[name])
        for name, data_type in data_types.items()
    }


_TYPE_MODIFIER = re.compile(r"\(\d+(?:,-?\d+)?\)")
_MEMBER_OWNER = re.compile(r"[^<>,]+<")
# Input functions of these types round, truncate or drop a time zone without an error.
_ROUNDING_TYPE = re.compile(
    r"(?<![\w.\"])(?:numeric|real|double precision|money|date|time|timestamp|interval"
    r"|(?:num|ts|tstz|date)(?:multi)?range)(?![\w\"])"
)
_MONEY_TYPE = re.compile(r"(?<![\w.\"])money(?![\w\"])")


def _without_type_names(exact_type: str) -> str:
    """Drop composite and custom range names, leaving their member types to compare."""

    return _MEMBER_OWNER.sub("<", exact_type)


def _validate_native_text_columns(
    cursor, locator: PostgresTableLocator, source_schema: ObjectSchema
) -> None:
    """Reject existing columns that would silently change values carried as text."""

    if not source_schema.native_column_types:
        return
    destination_types = _exact_column_types(cursor, locator)
    for name, native_type in source_schema.native_column_types:
        destination_type = destination_types.get(name)
        if destination_type is None:
            continue
        destination_members = _without_type_names(destination_type)
        if not _ROUNDING_TYPE.search(destination_members):
            continue
        source_members = _without_type_names(native_type)
        if destination_members in {
            source_members,
            _TYPE_MODIFIER.sub("", source_members),
            "numeric",
            "numeric[]",
        }:
            continue
        message = (
            f"The destination type {destination_type} can change values of the source type "
            f"{native_type}. Use the same type or a text column."
        )
        raise ConnectorError(
            TransferErrorCode.SCHEMA_DRIFT,
            f"Destination column '{name}': {message}",
            retryable=False,
            field_errors={f"Destination column {name}": message},
        )


def _reject_nested_money(cursor, locator: PostgresTableLocator) -> None:
    """Reject money inside composites, custom ranges and arrays of array domains.

    Their text depends on lc_monetary. MONEY and MONEY[] are extracted as numbers instead.
    """

    names = [
        name
        for name, exact_type in _exact_column_types(cursor, locator).items()
        if exact_type not in {"money", "money[]"}
        and _MONEY_TYPE.search(_without_type_names(exact_type))
    ]
    if names:
        raise ConnectorError(
            TransferErrorCode.UNSUPPORTED_TYPE,
            "MONEY values inside composite types cannot be transferred safely: "
            + ", ".join(names)
            + ".",
            retryable=False,
        )


def _validate_staged_money(cursor, stage: sql.Composable, columns: Mapping[str, str]) -> None:
    """Confirm that the destination's MONEY type holds each staged amount exactly."""

    for name, staged_type in columns.items():
        money_type = "MONEY[]" if staged_type.endswith("[]") else "MONEY"
        cursor.execute(
            sql.SQL(
                "SELECT EXISTS (SELECT 1 FROM {0} WHERE {1}::{2}::{3} IS DISTINCT FROM {1})"
            ).format(
                stage,
                sql.Identifier(name),
                sql.SQL(money_type),
                sql.SQL(staged_type),  # type: ignore[arg-type]
            )
        )
        if cursor.fetchone()[0]:
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                f"Destination MONEY column '{name}' cannot store the source amounts "
                "without rounding.",
                retryable=False,
            )


def _validate_upsert_policy(
    cursor,
    locator: PostgresTableLocator,
    source_schema: ObjectSchema,
    policy: PostgresUpsertPolicy,
) -> None:
    """Recheck source columns and conflict constraints immediately before staging."""

    cursor.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = %s AND table_name = %s
        """,
        (locator.schema_name, locator.table),
    )
    destination_columns = {str(row[0]) for row in cursor.fetchall()}
    source_columns = {column.name for column in source_schema.columns}
    key = tuple(policy.conflict_columns)
    if not set(key).issubset(source_columns & destination_columns):
        raise ConnectorError(
            TransferErrorCode.SCHEMA_DRIFT,
            "The destination upsert key includes a column missing from the current schema.",
            retryable=False,
        )
    cursor.execute(
        """
        SELECT a.attname
        FROM pg_index i
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
        JOIN pg_class c ON c.oid = i.indrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s AND c.relname = %s AND i.indisprimary
        ORDER BY a.attnum
        """,
        (locator.schema_name, locator.table),
    )
    unique_keys: set[tuple[str, ...]] = {tuple(str(row[0]) for row in cursor.fetchall())}
    cursor.execute(
        """
        SELECT tc.constraint_name, kcu.column_name
        FROM information_schema.table_constraints AS tc
        JOIN information_schema.key_column_usage AS kcu
         ON tc.constraint_catalog = kcu.constraint_catalog
         AND tc.constraint_schema = kcu.constraint_schema
         AND tc.constraint_name = kcu.constraint_name
         AND tc.table_schema = kcu.table_schema
         AND tc.table_name = kcu.table_name
        WHERE tc.table_schema = %s AND tc.table_name = %s
          AND tc.constraint_type = 'UNIQUE'
        ORDER BY tc.constraint_name, kcu.ordinal_position
        """,
        (locator.schema_name, locator.table),
    )
    unique_constraints: dict[str, list[str]] = {}
    for constraint_name, column_name in cursor.fetchall():
        unique_constraints.setdefault(str(constraint_name), []).append(str(column_name))
    unique_keys.update(tuple(columns) for columns in unique_constraints.values())
    if frozenset(key) not in {frozenset(columns) for columns in unique_keys}:
        raise ConnectorError(
            TransferErrorCode.DESTINATION_CONFLICT,
            "The destination upsert key does not match a current unique constraint.",
            retryable=False,
            field_errors={
                "Write policy": "Choose conflict columns that match a destination primary or unique key."
            },
        )


def _validate_generated_key_policy(source_schema: ObjectSchema, policy: WritePolicy) -> None:
    """Check configured primary-key columns and generated-key collisions."""

    source_columns = {column.name for column in source_schema.columns}
    selected_keys = tuple(getattr(policy, "primary_key_columns", ()) or ())
    missing_keys = set(selected_keys) - source_columns
    if missing_keys:
        name = sorted(missing_keys)[0]
        raise ConnectorError(
            TransferErrorCode.SCHEMA_DRIFT,
            f"The selected destination key column '{name}' is missing from the source schema.",
            retryable=False,
            field_errors={
                "Write policy": f"The selected key column {name} is not present in the source."
            },
        )
    generated_name = str(getattr(policy, "auto_increment_primary_key", "") or "")
    if generated_name and generated_name in source_columns:
        raise ConnectorError(
            TransferErrorCode.SCHEMA_DRIFT,
            "The generated destination key already exists in the source schema.",
            retryable=False,
            field_errors={
                "Write policy": "Choose a generated key name that does not appear in the source columns."
            },
        )


def _validate_destination_column_casts(
    cursor, locator: PostgresTableLocator, source_schema: ObjectSchema
) -> None:
    """Ask PostgreSQL's planner to validate source-to-target column casts without writing."""

    _validate_native_text_columns(cursor, locator, source_schema)
    # COPY parses text values using the destination type's input function, so a schema-only
    # TEXT-to-target cast check would reject valid values before they can be inspected.
    cast_columns = tuple(
        column for column in source_schema.columns if _pg_type(column.data_type) != "TEXT"
    )
    if not cast_columns:
        return
    destination_types = _column_data_types(cursor, locator)
    timetz_columns = tuple(
        column.name for column in cast_columns if _pg_type(column.data_type) == "TIMETZ"
    )
    if timetz_columns:
        lossy_time_columns = [
            name
            for name in timetz_columns
            if destination_types.get(name) == "time without time zone"
        ]
        if lossy_time_columns:
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "Destination TIME columns cannot preserve the source time zone for: "
                + ", ".join(lossy_time_columns)
                + ".",
                retryable=False,
            )
    timestamp_columns = tuple(
        column
        for column in cast_columns
        if _pg_type(column.data_type) in {"TIMESTAMP", "TIMESTAMPTZ"}
    )
    if timestamp_columns:
        destination_timestamp_types = {
            column.name: destination_types[column.name]
            for column in timestamp_columns
            if destination_types.get(column.name)
            in {"timestamp with time zone", "timestamp without time zone"}
        }
        source_timestamp_types = {
            column.name: _pg_type(column.data_type) for column in timestamp_columns
        }
        timezone_mismatches = [
            name
            for name, destination_type in destination_timestamp_types.items()
            if (source_timestamp_types[name] == "TIMESTAMPTZ")
            != (destination_type == "timestamp with time zone")
        ]
        if timezone_mismatches:
            raise ConnectorError(
                TransferErrorCode.SCHEMA_DRIFT,
                "Source and destination timestamp columns must both preserve or both omit "
                "time zone semantics: "
                + ", ".join(timezone_mismatches)
                + ". Choose an explicit conversion before transferring these columns.",
                retryable=False,
            )
    target = sql.Identifier(locator.schema_name, locator.table)
    columns = sql.SQL(", ").join(sql.Identifier(column.name) for column in cast_columns)
    values = sql.SQL(", ").join(
        sql.SQL("NULL::{}").format(
            sql.SQL(_pg_type(column.data_type))  # type: ignore[arg-type]
        )
        for column in cast_columns
    )
    try:
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = %s AND table_name = %s
                  AND column_name = ANY(%s)
                  AND is_identity = 'YES' AND identity_generation = 'ALWAYS'
            )
            """,
            (locator.schema_name, locator.table, [column.name for column in cast_columns]),
        )
        uses_identity_override = bool(cursor.fetchone()[0])
        identity_override = (
            sql.SQL(" OVERRIDING SYSTEM VALUE") if uses_identity_override else sql.SQL("")
        )
        cursor.execute(
            sql.SQL("EXPLAIN (COSTS OFF) INSERT INTO {} ({}){} SELECT {} WHERE false").format(
                target, columns, identity_override, values
            )
        )
        cursor.fetchall()
    except psycopg.Error as exc:
        raise _postgres_connector_error(
            exc, operation="destination schema compatibility check"
        ) from exc


def _reject_removed_destination_keys(
    cursor, locator: PostgresTableLocator, removed_columns: tuple[str, ...]
) -> None:
    """Refuse to remove columns that keep an existing destination key unique."""

    if not removed_columns:
        return
    # indkey names direct index columns, but expressions use a zero entry
    # and partial-index predicates are absent. Their column dependencies live
    # in pg_depend; dropping one would silently drop the unique index as well.
    # Column drops also recurse through partitions and inheritance descendants,
    # including descendants in other schemas with their own local indexes.
    cursor.execute(
        """
        WITH RECURSIVE affected_relations(oid) AS (
            SELECT c.oid
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = %s
            UNION
            SELECT child.inhrelid
            FROM pg_inherits child
            JOIN affected_relations parent ON parent.oid = child.inhparent
        )
        SELECT DISTINCT a.attname
        FROM affected_relations relation
        JOIN pg_index i ON i.indrelid = relation.oid
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND (
            a.attnum = ANY(i.indkey)
            OR EXISTS (
                SELECT 1 FROM pg_depend d
                WHERE d.classid = 'pg_class'::regclass AND d.objid = i.indexrelid
                  AND d.refclassid = 'pg_class'::regclass AND d.refobjid = i.indrelid
                  AND d.refobjsubid = a.attnum AND a.attnum > 0
            )
        )
        WHERE i.indisunique
        """,
        (locator.schema_name, locator.table),
    )
    protected_columns = {str(row[0]) for row in cursor.fetchall()}
    blocked_columns = sorted(protected_columns.intersection(removed_columns))
    if blocked_columns:
        blocked = blocked_columns[0]
        raise ConnectorError(
            TransferErrorCode.SCHEMA_DRIFT,
            "A selected Remove action targets a required destination key.",
            retryable=False,
            field_errors={
                f"Destination column {blocked}": (
                    "A column that belongs to a primary or unique key cannot be removed."
                )
            },
        )


def _postgres_connector_error(exc: psycopg.Error, *, operation: str) -> ConnectorError:
    """Convert provider diagnostics to a safe, SQLSTATE-only transfer error."""

    sqlstate = getattr(exc, "sqlstate", None)
    safe_sqlstate = (
        sqlstate if isinstance(sqlstate, str) and re.fullmatch(r"[0-9A-Z]{5}", sqlstate) else ""
    )
    detail = f" (SQLSTATE {safe_sqlstate})" if safe_sqlstate else ""
    if safe_sqlstate.startswith(("08", "40")):
        code = TransferErrorCode.PROVIDER_UNAVAILABLE
    elif safe_sqlstate.startswith("22") or safe_sqlstate in {"42703", "42804", "42846"}:
        code = TransferErrorCode.SCHEMA_DRIFT
    elif safe_sqlstate.startswith("23"):
        code = TransferErrorCode.DESTINATION_CONFLICT
    else:
        code = TransferErrorCode.INTERNAL_ERROR
    return ConnectorError(
        code,
        f"PostgreSQL rejected the {operation}{detail}.",
        retryable=code == TransferErrorCode.PROVIDER_UNAVAILABLE,
        sqlstate=safe_sqlstate,
    )


def _log_postgres_cleanup_failure(message: str, exc: Exception) -> None:
    exception_type = type(exc).__name__
    log.warning(
        "%s (%s)",
        message,
        exception_type,
        extra={"exception_type": exception_type},
    )


def _polars_type(data_type: str):
    """Return a stable Polars dtype so all-null batches keep their schema."""

    folded = data_type.casefold()
    if "smallint" in folded:
        return pl.Int16
    if folded in {"integer", "int"}:
        return pl.Int32
    if "bigint" in folded:
        return pl.Int64
    if folded in {"real"}:
        return pl.Float32
    if "double" in folded or "float" in folded:
        return pl.Float64
    if folded in {"boolean", "bool"}:
        return pl.Boolean
    if folded == "date":
        return pl.Date
    if folded.startswith("timestamp"):
        return (
            pl.Datetime("us", time_zone="UTC") if "with time zone" in folded else pl.Datetime("us")
        )
    if folded == "time with time zone":
        return pl.String
    if folded.startswith("time"):
        return pl.Time
    if folded == "interval":
        # A fixed duration cannot preserve PostgreSQL calendar months/years.
        # Extract the server's interval text so staging can parse it natively.
        return pl.String
    if folded == "bytea":
        return pl.Binary
    decimal = _DECIMAL.fullmatch(folded)
    if decimal:
        precision_text = decimal.group("precision")
        scale_text = decimal.group("scale")
        if precision_text.casefold() == "none" or scale_text.casefold() == "none":
            # PostgreSQL's unconstrained NUMERIC permits scales beyond the
            # fixed-scale Decimal representation Polars can hold.
            return pl.String
        precision = int(precision_text)
        scale = int(scale_text)
        if not 1 <= precision <= 38 or not 0 <= scale <= precision:
            # PostgreSQL NUMERIC can exceed Decimal128's precision and scale.
            # Keep exact text rather than rounding values to fit Polars.
            return pl.String
        return pl.Decimal(precision=precision, scale=scale)
    if folded in {"numeric", "decimal"}:
        # PostgreSQL permits unconstrained NUMERIC columns. Preserve their full
        # value in text because Polars Decimal requires one fixed scale.
        return pl.String
    return pl.String


def _extract_expression(name: str, data_type: str, polars_type) -> sql.Composable:
    """Select a column in the form that its Polars dtype can hold exactly."""

    column = sql.Identifier(name)
    folded = data_type.casefold()
    if polars_type != pl.String or folded in {"text", "character varying", "character"}:
        return column
    if folded == "money":
        # Money text carries the server locale's currency symbol and separators.
        return sql.SQL("{}::numeric::text").format(column)
    if folded == "money[]":
        return sql.SQL("{}::numeric[]::text").format(column)
    return sql.SQL("{}::text").format(column)


def _reject_non_finite_decimals(
    rows: Sequence[Sequence[object]], decimal_columns: Sequence[tuple[int, str]]
) -> None:
    """Stop with a clear error before Polars panics on a NaN in a decimal column."""

    for index, name in decimal_columns:
        for row in rows:
            value = row[index]
            if isinstance(value, Decimal) and not value.is_finite():
                raise ConnectorError(
                    TransferErrorCode.UNSUPPORTED_TYPE,
                    f"Source column {name} contains NaN, which a decimal column cannot transfer.",
                    retryable=False,
                )


def drop_abandoned_staging(credentials: Mapping[str, str], *, keep: set[str] | None = None) -> int:
    """Drop leftover per-run staging tables that match the Data Mover prefix."""
    keep = keep or set()
    conn = connect(credentials)
    dropped = 0
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT table_schema, table_name
                FROM information_schema.tables
                -- Escape the underscore so LIKE matches the literal staging
                -- prefix instead of treating it as a one-character wildcard.
                WHERE table_name LIKE 'dm\\_stage\\_%' ESCAPE '\\'
                """
            )
            rows = list(cursor.fetchall())
            for schema_name, table_name in rows:
                if table_name in keep:
                    continue
                cursor.execute(
                    sql.SQL("DROP TABLE IF EXISTS {}").format(
                        sql.Identifier(schema_name, table_name)
                    )
                )
                dropped += 1
        conn.commit()
    finally:
        conn.close()
    return dropped


def register() -> None:
    register_connector(PostgresConnector)
