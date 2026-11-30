"""Add durable suite admission, child dispatch, and resource recovery state."""

import json
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from alembic import op

revision = "0029_durable_diagnostic_suites"
down_revision = "0028_live_diagnostic_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("uq_live_diagnostic_runs_one_active_per_user", table_name="live_diagnostic_runs")
    op.add_column(
        "live_diagnostic_runs",
        sa.Column("active_slot", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "live_diagnostic_runs",
        sa.Column("submission_key", sa.String(length=64), nullable=False, server_default=""),
    )
    op.add_column(
        "live_diagnostic_runs",
        sa.Column(
            "suite_version",
            sa.String(length=32),
            nullable=False,
            server_default="readiness-v1",
        ),
    )
    op.add_column(
        "live_diagnostic_runs",
        sa.Column("deadline_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "live_diagnostic_runs",
        sa.Column("cancel_requested_at", sa.DateTime(), nullable=True),
    )

    connection = op.get_bind()
    runs = (
        connection.execute(
            sa.text(
                "SELECT id, status, checks_json FROM live_diagnostic_runs "
                "WHERE status IN ('queued', 'running') ORDER BY created_at, id"
            )
        )
        .mappings()
        .all()
    )
    active_kept = False
    for run in runs:
        connection.execute(
            sa.text("UPDATE live_diagnostic_runs SET submission_key = :key WHERE id = :id"),
            {"key": run["id"], "id": run["id"]},
        )
        if not active_kept:
            connection.execute(
                sa.text(
                    "UPDATE live_diagnostic_runs SET active_slot = 'deployment', "
                    "deadline_at = :deadline WHERE id = :id"
                ),
                {
                    "id": run["id"],
                    "deadline": datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=30),
                },
            )
            active_kept = True
            continue

        try:
            checks = json.loads(run["checks_json"])
        except (TypeError, ValueError):
            checks = []
        for check in checks:
            if check.get("status") in {"pending", "running"}:
                check.update(status="skipped", code="diagnostic_interrupted")
        connection.execute(
            sa.text(
                "UPDATE live_diagnostic_runs SET status = 'interrupted', "
                "checks_json = :checks, finished_at = CURRENT_TIMESTAMP WHERE id = :id"
            ),
            {"checks": json.dumps(checks, separators=(",", ":")), "id": run["id"]},
        )

    connection.execute(
        sa.text("UPDATE live_diagnostic_runs SET submission_key = id WHERE submission_key = ''")
    )
    op.create_index(
        "uq_live_diagnostic_runs_one_active_per_user",
        "live_diagnostic_runs",
        ["active_slot"],
        unique=True,
        sqlite_where=sa.text("active_slot IS NOT NULL"),
        postgresql_where=sa.text("active_slot IS NOT NULL"),
    )
    op.create_index(
        "uq_live_diagnostic_submission",
        "live_diagnostic_runs",
        ["user_id", "submission_key"],
        unique=True,
    )
    op.add_column(
        "pipeline_definitions",
        sa.Column("diagnostic_suite_id", sa.String(length=36), nullable=True),
    )
    op.add_column(
        "pipeline_definitions",
        sa.Column("diagnostic_check_key", sa.String(length=120), nullable=True),
    )
    with op.batch_alter_table("pipeline_definitions") as batch:
        batch.create_foreign_key(
            "fk_pipeline_definitions_diagnostic_suite",
            "live_diagnostic_runs",
            ["diagnostic_suite_id"],
            ["id"],
            ondelete="CASCADE",
        )
    op.create_index(
        "ix_pipeline_definitions_diagnostic_suite_id",
        "pipeline_definitions",
        ["diagnostic_suite_id"],
    )

    op.create_table(
        "live_diagnostic_children",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("run_id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("check_key", sa.String(length=120), nullable=False),
        sa.Column("pipeline_definition_id", sa.String(length=36), nullable=True),
        sa.Column("pipeline_run_id", sa.String(length=36), nullable=True),
        sa.Column("idempotency_token", sa.String(length=64), nullable=False),
        sa.Column(
            "dispatch_state", sa.String(length=24), nullable=False, server_default="prepared"
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["live_diagnostic_runs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["pipeline_definition_id"], ["pipeline_definitions.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["pipeline_run_id"], ["pipeline_runs.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "check_key", name="uq_live_diagnostic_child_check"),
        sa.UniqueConstraint("user_id", "idempotency_token", name="uq_live_diagnostic_child_token"),
    )
    op.create_index("ix_live_diagnostic_children_run_id", "live_diagnostic_children", ["run_id"])
    op.create_index("ix_live_diagnostic_children_user_id", "live_diagnostic_children", ["user_id"])
    op.create_index(
        "uq_live_diagnostic_child_active_suite",
        "live_diagnostic_children",
        ["run_id"],
        unique=True,
        sqlite_where=sa.text(
            "dispatch_state IN ('prepared', 'dispatching', 'linked', 'uncertain')"
        ),
        postgresql_where=sa.text(
            "dispatch_state IN ('prepared', 'dispatching', 'linked', 'uncertain')"
        ),
    )

    op.create_table(
        "live_diagnostic_resources",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("run_id", sa.String(length=36), nullable=False),
        sa.Column("check_key", sa.String(length=120), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("resource_kind", sa.String(length=32), nullable=False),
        sa.Column("resource_intent", sa.Text(), nullable=False),
        sa.Column("resource_identity", sa.Text(), nullable=True),
        sa.Column("state", sa.String(length=24), nullable=False, server_default="planned"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["live_diagnostic_runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_live_diagnostic_resources_run_id", "live_diagnostic_resources", ["run_id"])
    op.create_index("ix_live_diagnostic_resources_state", "live_diagnostic_resources", ["state"])

    # A committed suite must wake an already-idle PostgreSQL supervisor. Keep
    # lease heartbeats and check snapshots quiet; deadlines and startup scans
    # provide recovery for those updates without generating notification churn.
    if connection.dialect.name == "postgresql":
        op.execute(
            "CREATE TRIGGER dm_queue_diagnostic_insert AFTER INSERT ON live_diagnostic_runs "
            "FOR EACH ROW EXECUTE FUNCTION datamover_queue_notify()"
        )
        op.execute(
            "CREATE TRIGGER dm_queue_diagnostic_update "
            "AFTER UPDATE OF status, active_slot, cancel_requested_at ON live_diagnostic_runs "
            "FOR EACH ROW WHEN (ROW(OLD.status, OLD.active_slot, OLD.cancel_requested_at) "
            "IS DISTINCT FROM ROW(NEW.status, NEW.active_slot, NEW.cancel_requested_at)) "
            "EXECUTE FUNCTION datamover_queue_notify()"
        )
        op.execute(
            "CREATE TRIGGER dm_queue_diagnostic_delete AFTER DELETE ON live_diagnostic_runs "
            "FOR EACH ROW WHEN (OLD.active_slot IS NOT NULL) "
            "EXECUTE FUNCTION datamover_queue_notify()"
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        for suffix in ("insert", "update", "delete"):
            op.execute(f"DROP TRIGGER dm_queue_diagnostic_{suffix} ON live_diagnostic_runs")
    op.drop_index(
        "ix_pipeline_definitions_diagnostic_suite_id",
        table_name="pipeline_definitions",
    )
    with op.batch_alter_table("pipeline_definitions") as batch:
        batch.drop_constraint("fk_pipeline_definitions_diagnostic_suite", type_="foreignkey")
        batch.drop_column("diagnostic_check_key")
        batch.drop_column("diagnostic_suite_id")
    op.drop_index("ix_live_diagnostic_resources_state", table_name="live_diagnostic_resources")
    op.drop_index("ix_live_diagnostic_resources_run_id", table_name="live_diagnostic_resources")
    op.drop_table("live_diagnostic_resources")
    op.drop_index("uq_live_diagnostic_child_active_suite", table_name="live_diagnostic_children")
    op.drop_index("ix_live_diagnostic_children_user_id", table_name="live_diagnostic_children")
    op.drop_index("ix_live_diagnostic_children_run_id", table_name="live_diagnostic_children")
    op.drop_table("live_diagnostic_children")
    op.drop_index("uq_live_diagnostic_submission", table_name="live_diagnostic_runs")
    op.drop_index("uq_live_diagnostic_runs_one_active_per_user", table_name="live_diagnostic_runs")
    op.drop_column("live_diagnostic_runs", "cancel_requested_at")
    op.drop_column("live_diagnostic_runs", "deadline_at")
    op.drop_column("live_diagnostic_runs", "suite_version")
    op.drop_column("live_diagnostic_runs", "submission_key")
    op.drop_column("live_diagnostic_runs", "active_slot")
    op.create_index(
        "uq_live_diagnostic_runs_one_active_per_user",
        "live_diagnostic_runs",
        ["user_id"],
        unique=True,
        sqlite_where=sa.text("status IN ('queued', 'running')"),
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
