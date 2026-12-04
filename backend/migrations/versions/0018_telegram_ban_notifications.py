"""Queue Telegram notifications for newly confirmed autobans."""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_ban_notifications",
        sa.Column(
            "decision_id",
            sa.BigInteger(),
            sa.ForeignKey("moderation_decisions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger()),
    )
    op.create_index(
        "ix_telegram_ban_pending",
        "telegram_ban_notifications",
        ["chat_id", "decision_id"],
        postgresql_where=sa.text("message_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("telegram_ban_notifications")
