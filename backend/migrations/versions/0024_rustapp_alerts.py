"""Queue grouped RustApp alerts for current Telegram subscribers."""

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_rustapp_alerts",
        sa.Column(
            "chat_id",
            sa.BigInteger(),
            sa.ForeignKey("telegram_subscriptions.chat_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("project_id", sa.Integer(), primary_key=True),
        sa.Column("endpoint", sa.Text(), primary_key=True),
        sa.Column("problem", sa.Text(), primary_key=True),
        sa.Column("occurrences", sa.Integer(), nullable=False),
        sa.Column("last_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retry_seconds", sa.BigInteger()),
    )


def downgrade() -> None:
    op.drop_table("telegram_rustapp_alerts")
