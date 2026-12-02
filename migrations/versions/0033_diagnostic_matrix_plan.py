"""Store immutable route-matrix plan and confirmation membership."""

import sqlalchemy as sa
from alembic import op

revision = "0033_diag_matrix_plan"
down_revision = "0032_diag_run_origin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "live_diagnostic_resources",
        sa.Column("matrix_evidence_json", sa.Text(), nullable=False, server_default="{}"),
    )
    op.create_table(
        "live_diagnostic_matrix_plans",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("submission_key", sa.String(36), nullable=False),
        sa.Column("plan_json", sa.Text(), nullable=False),
        sa.Column("plan_digest", sa.String(64), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column(
            "accepted_suite_id",
            sa.String(36),
            sa.ForeignKey("live_diagnostic_runs.id", ondelete="SET NULL"),
        ),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("user_id", "submission_key", name="uq_diag_matrix_submission"),
    )
    op.create_index(
        "ix_live_diagnostic_matrix_plans_user_id", "live_diagnostic_matrix_plans", ["user_id"]
    )
    op.create_index("ix_diag_matrix_expiry", "live_diagnostic_matrix_plans", ["expires_at"])


def downgrade() -> None:
    op.drop_table("live_diagnostic_matrix_plans")
    with op.batch_alter_table("live_diagnostic_resources") as batch:
        batch.drop_column("matrix_evidence_json")
