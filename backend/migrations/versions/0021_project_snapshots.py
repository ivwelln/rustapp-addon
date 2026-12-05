"""Store project and tariff summaries for the dashboard."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

TABLE = "rustapp_project_snapshots"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.PrimaryKeyConstraint("project_id", "source"),
    )
    op.execute(
        f"CREATE TRIGGER notify_dashboard AFTER INSERT OR UPDATE ON {TABLE} "
        "FOR EACH STATEMENT EXECUTE FUNCTION rustapp_notify_dashboard()"
    )


def downgrade() -> None:
    op.drop_table(TABLE)
