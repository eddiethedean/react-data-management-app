"""Retain diagnostic child authorization after its suite history expires."""

import sqlalchemy as sa
from alembic import op

revision = "0032_diag_run_origin"
down_revision = "0031_diag_scratch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "pipeline_runs",
        sa.Column("is_diagnostic", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.execute(
        sa.text(
            """
            UPDATE pipeline_runs SET is_diagnostic = TRUE
            WHERE EXISTS (
                SELECT 1 FROM live_diagnostic_children c
                WHERE c.pipeline_run_id = pipeline_runs.id
                  AND c.user_id = pipeline_runs.user_id
            ) OR EXISTS (
                SELECT 1 FROM pipeline_definitions d
                WHERE d.id = pipeline_runs.pipeline_definition_id
                  AND d.diagnostic_suite_id IS NOT NULL
                  AND d.user_id = pipeline_runs.user_id
            )
            """
        )
    )


def downgrade() -> None:
    with op.batch_alter_table("pipeline_runs") as batch:
        batch.drop_column("is_diagnostic")
