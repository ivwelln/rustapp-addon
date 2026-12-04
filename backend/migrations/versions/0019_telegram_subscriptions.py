"""Store Telegram subscriptions and queue deliveries per chat."""

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

QUEUE = "telegram_ban_notifications"
PK = "pk_telegram_ban_notifications"
PENDING = "ix_telegram_ban_pending"


def upgrade() -> None:
    op.create_table(
        "telegram_subscriptions",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column(
            "subscribed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.clock_timestamp(),
            nullable=False,
        ),
    )
    op.add_column(QUEUE, sa.Column("subscription_at", sa.DateTime(timezone=True)))
    op.drop_constraint(PK, QUEUE, type_="primary")
    op.create_primary_key(PK, QUEUE, ["decision_id", "chat_id"])
    op.drop_index(PENDING, table_name=QUEUE)
    op.create_index(
        PENDING,
        QUEUE,
        ["decision_id", "chat_id"],
        postgresql_where=sa.text("message_id IS NULL AND subscription_at IS NOT NULL"),
    )


def downgrade() -> None:
    # Only the original single-chat deliveries fit the old schema.
    op.execute(f"DELETE FROM {QUEUE} WHERE subscription_at IS NOT NULL")
    op.drop_index(PENDING, table_name=QUEUE)
    op.drop_constraint(PK, QUEUE, type_="primary")
    op.create_primary_key(PK, QUEUE, ["decision_id"])
    op.create_index(
        PENDING, QUEUE, ["chat_id", "decision_id"], postgresql_where=sa.text("message_id IS NULL")
    )
    op.drop_column(QUEUE, "subscription_at")
    op.drop_table("telegram_subscriptions")
