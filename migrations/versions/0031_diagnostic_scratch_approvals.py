"""Persist operator approvals, preview bindings, and scratch lifecycle evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0031_diag_scratch"
down_revision = "0030_dest_conn_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "live_diagnostic_runs",
        sa.Column("approval_snapshot_json", sa.Text(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "live_diagnostic_runs", sa.Column("approval_digest", sa.String(length=64), nullable=True)
    )
    op.add_column(
        "live_diagnostic_runs",
        sa.Column("credential_bindings_json", sa.Text(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "live_diagnostic_children", sa.Column("preview_id", sa.String(length=36), nullable=True)
    )
    op.add_column(
        "live_diagnostic_resources",
        sa.Column("approval_digest", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "live_diagnostic_resources", sa.Column("preview_id", sa.String(length=36), nullable=True)
    )
    op.add_column(
        "live_diagnostic_resources", sa.Column("remote_identity", sa.Text(), nullable=True)
    )
    op.add_column(
        "live_diagnostic_resources",
        sa.Column(
            "cleanup_status", sa.String(length=32), nullable=False, server_default="not_started"
        ),
    )
    op.create_table(
        "live_diagnostic_previews",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("approval_id", sa.String(length=64), nullable=False),
        sa.Column("approval_digest", sa.String(length=64), nullable=False),
        sa.Column("scenario_id", sa.String(length=64), nullable=False),
        sa.Column("submission_key", sa.String(length=64), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("bindings_json", sa.Text(), nullable=False),
        sa.Column("target_locator_json", sa.Text(), nullable=False),
        sa.Column("preview_digest", sa.String(length=64), nullable=False, unique=True),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="previewed"),
        sa.Column(
            "accepted_suite_id",
            sa.String(length=36),
            sa.ForeignKey("live_diagnostic_runs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "user_id", "submission_key", name="uq_live_diagnostic_preview_submission"
        ),
    )
    op.create_index(
        "ix_live_diagnostic_previews_owner_created",
        "live_diagnostic_previews",
        ["user_id", "created_at"],
    )
    op.create_index(
        "ix_live_diagnostic_previews_expiry", "live_diagnostic_previews", ["expires_at"]
    )
    op.add_column(
        "live_diagnostic_previews",
        sa.Column("request_digest", sa.String(length=64), nullable=False, server_default=""),
    )
    op.add_column(
        "live_diagnostic_previews",
        sa.Column("resource_identity", sa.String(length=64), nullable=False, server_default=""),
    )
    op.add_column(
        "live_diagnostic_previews",
        sa.Column("preflight_json", sa.Text(), nullable=False, server_default="{}"),
    )
    op.create_index(
        "ix_live_diagnostic_previews_resource_identity",
        "live_diagnostic_previews",
        ["resource_identity"],
    )
    op.create_index(
        "ix_live_diagnostic_previews_resource_hold",
        "live_diagnostic_previews",
        ["resource_identity", "status", "expires_at"],
    )
    op.create_index(
        "ix_live_diagnostic_resource_identity_state",
        "live_diagnostic_resources",
        ["resource_identity", "state"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_live_diagnostic_resource_identity_state", table_name="live_diagnostic_resources"
    )
    op.drop_index(
        "ix_live_diagnostic_previews_resource_hold", table_name="live_diagnostic_previews"
    )
    op.drop_index(
        "ix_live_diagnostic_previews_resource_identity", table_name="live_diagnostic_previews"
    )
    op.drop_column("live_diagnostic_previews", "preflight_json")
    op.drop_column("live_diagnostic_previews", "resource_identity")
    op.drop_column("live_diagnostic_previews", "request_digest")
    op.drop_index("ix_live_diagnostic_previews_expiry", table_name="live_diagnostic_previews")
    op.drop_index(
        "ix_live_diagnostic_previews_owner_created", table_name="live_diagnostic_previews"
    )
    op.drop_table("live_diagnostic_previews")
    op.drop_column("live_diagnostic_resources", "cleanup_status")
    op.drop_column("live_diagnostic_resources", "remote_identity")
    op.drop_column("live_diagnostic_resources", "preview_id")
    op.drop_column("live_diagnostic_resources", "approval_digest")
    op.drop_column("live_diagnostic_children", "preview_id")
    op.drop_column("live_diagnostic_runs", "credential_bindings_json")
    op.drop_column("live_diagnostic_runs", "approval_digest")
    op.drop_column("live_diagnostic_runs", "approval_snapshot_json")
