"""One-use project invitations, immutable permissions and revocation history."""

from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE telegram_grants (
            id bigserial PRIMARY KEY,
            project_id integer NOT NULL,
            discord_id text NOT NULL,
            digest text UNIQUE,
            permissions text[] NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            expires_at timestamptz NOT NULL DEFAULT (clock_timestamp() + interval '24 hours'),
            chat_id bigint CHECK (chat_id > 0),
            activated_at timestamptz,
            revoked_at timestamptz,
            CHECK ((chat_id IS NULL) = (activated_at IS NULL)),
            CHECK ((digest IS NOT NULL) = (activated_at IS NULL AND revoked_at IS NULL))
        )
    """)
    op.execute("""CREATE UNIQUE INDEX uq_live_telegram_discord
        ON telegram_grants(project_id, discord_id) WHERE revoked_at IS NULL""")
    op.execute("""CREATE UNIQUE INDEX uq_live_telegram_chat
        ON telegram_grants(project_id, chat_id) WHERE revoked_at IS NULL""")


def downgrade() -> None:
    op.drop_table("telegram_grants")
