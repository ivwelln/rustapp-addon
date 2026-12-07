"""Store one daily RustApp player count per project."""

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

TABLE = "rustapp_project_player_counts"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("players", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("project_id", "day"),
        sa.CheckConstraint("players >= 0", name="ck_rustapp_project_player_count_nonnegative"),
    )
    op.execute(
        f"CREATE TRIGGER notify_dashboard AFTER INSERT ON {TABLE} "
        "FOR EACH STATEMENT EXECUTE FUNCTION rustapp_notify_dashboard()"
    )


def downgrade() -> None:
    op.drop_table(TABLE)
