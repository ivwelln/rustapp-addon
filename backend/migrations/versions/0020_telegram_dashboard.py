"""Expose active Telegram subscriptions in the dashboard."""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

TABLE = "telegram_subscriptions"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("dashboard_id", sa.BigInteger(), sa.Identity(), nullable=False))
    op.create_unique_constraint("uq_telegram_subscription_dashboard_id", TABLE, ["dashboard_id"])
    op.add_column(TABLE, sa.Column("display_name", sa.Text()))
    op.execute(
        f"CREATE TRIGGER notify_dashboard AFTER INSERT OR UPDATE OR DELETE ON {TABLE} "
        "FOR EACH STATEMENT EXECUTE FUNCTION rustapp_notify_dashboard()"
    )


def downgrade() -> None:
    op.execute(f"DROP TRIGGER notify_dashboard ON {TABLE}")
    op.drop_column(TABLE, "display_name")
    op.drop_constraint("uq_telegram_subscription_dashboard_id", TABLE, type_="unique")
    op.drop_column(TABLE, "dashboard_id")
