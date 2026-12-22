"""Persist private K/D cards, their delivery receipts and requested actions."""

import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_kd_notices",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("server_id", sa.Integer(), nullable=False),
        sa.Column("steam_id", sa.Text(), nullable=False),
        sa.Column("connected_at", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column(
            "chat_id",
            sa.BigInteger(),
            sa.ForeignKey("telegram_subscriptions.chat_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("card", sa.Text(), nullable=False),
        sa.Column("message_id", sa.BigInteger()),
        sa.Column("action", sa.Text()),
        sa.Column("reply", sa.Text()),
    )
    op.create_index(
        "uq_kd_session",
        "telegram_kd_notices",
        ["project_id", "steam_id", "server_id", "connected_at", "chat_id"],
        unique=True,
    )
    op.create_index(
        "ix_kd_dispatch",
        "telegram_kd_notices",
        ["id"],
        postgresql_where=sa.text("message_id IS NULL OR reply IS NOT NULL"),
    )
    op.create_index(
        "ix_kd_actions",
        "telegram_kd_notices",
        ["id"],
        postgresql_where=sa.text("action IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_table("telegram_kd_notices")
