"""Restore reconciliation for ambiguous commits previously reported as rolled back."""

import json
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "0034_repair_uncertain_publish"
down_revision = "0033_diag_matrix_plan"
branch_labels = None
depends_on = None


def _read_object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def upgrade() -> None:
    runs = sa.table(
        "pipeline_runs",
        sa.column("id", sa.String()),
        sa.column("status", sa.String()),
        sa.column("stage", sa.String()),
        sa.column("error_code", sa.String()),
        sa.column("data_impact", sa.String()),
        sa.column("retryable", sa.Boolean()),
        sa.column("reconciliation_required", sa.Boolean()),
        sa.column("verification_json", sa.Text()),
        sa.column("guardrail_json", sa.Text()),
    )
    misclassified = sa.and_(
        runs.c.status == "failed",
        runs.c.error_code == "publish_uncertain",
        runs.c.data_impact == "rolled_back",
    )
    connection = op.get_bind()
    rows = (
        connection.execute(
            sa.select(runs.c.id, runs.c.verification_json, runs.c.guardrail_json).where(
                misclassified
            )
        )
        .mappings()
        .all()
    )
    for row in rows:
        verification = _read_object(row["verification_json"])
        verification.update(
            failure_code="publish_uncertain",
            data_impact="uncertain",
            reconciliation_required=True,
        )
        statement = (
            runs.update()
            .where(runs.c.id == row["id"], misclassified)
            .values(
                status="failed_needs_reconciliation",
                stage="reconcile",
                data_impact="uncertain",
                retryable=False,
                reconciliation_required=True,
                verification_json=json.dumps(verification, separators=(",", ":")),
            )
        )
        guardrail = _read_object(row["guardrail_json"])
        if guardrail.get("destination_outcome") == "rolled_back":
            guardrail["destination_outcome"] = "reconciliation_required"
            if guardrail.get("outcome") == "failed":
                guardrail["outcome"] = "reconciliation_required"
            statement = statement.values(
                guardrail_json=json.dumps(guardrail, separators=(",", ":"))
            )
        connection.execute(statement)


def downgrade() -> None:
    """Keep the corrected outcomes when downgrading the schema."""
