"""Follow the computer's color setting until a new user chooses a theme."""

import sqlalchemy as sa
from alembic import op

revision = "0035_system_color_mode"
down_revision = "0034_repair_uncertain_publish"
branch_labels = None
depends_on = None


def _set_default(value: str) -> None:
    with op.batch_alter_table("users") as batch:
        batch.alter_column(
            "preferred_color_mode",
            existing_type=sa.String(length=10),
            existing_nullable=False,
            server_default=value,
        )


def upgrade() -> None:
    # A stored "dark" may be a person's own choice, so existing accounts keep it.
    _set_default("system")


def downgrade() -> None:
    op.execute(
        "UPDATE users SET preferred_color_mode = 'dark' WHERE preferred_color_mode = 'system'"
    )
    _set_default("dark")
