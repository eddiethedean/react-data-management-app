"""Persist a non-secret destination connection fingerprint on pipeline runs."""

import sqlalchemy as sa
from alembic import op

revision = "0030_dest_conn_identity"
down_revision = "0029_durable_diagnostic_suites"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "pipeline_runs",
        sa.Column("destination_connection_identity", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("pipeline_runs", "destination_connection_identity")
