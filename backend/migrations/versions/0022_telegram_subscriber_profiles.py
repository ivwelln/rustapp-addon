"""Keep Telegram usernames and track subscriber profile refreshes."""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

TABLE = "telegram_subscriptions"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("username", sa.String(32)))
    op.add_column(TABLE, sa.Column("profile_checked_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column(TABLE, "profile_checked_at")
    op.drop_column(TABLE, "username")
