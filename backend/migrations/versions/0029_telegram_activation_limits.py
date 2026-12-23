"""Persist failed Telegram key attempts across worker restarts."""

import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_activation_limits",
        sa.Column("project_id", sa.Integer(), primary_key=True),
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_telegram_activation_expiry", "telegram_activation_limits", ["expires_at"])


def downgrade() -> None:
    op.drop_table("telegram_activation_limits")
