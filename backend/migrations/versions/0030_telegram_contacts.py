"""Project-scoped private bot contacts independent of grants and subscriptions."""

from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE telegram_contacts (
            project_id integer NOT NULL,
            chat_id bigint NOT NULL
                CONSTRAINT ck_telegram_contacts_private_chat CHECK (chat_id > 0),
            display_name text,
            username varchar(32),
            first_seen_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            last_seen_at timestamptz NOT NULL DEFAULT statement_timestamp(),
            PRIMARY KEY (project_id, chat_id)
        )
    """)
    op.execute("""
        CREATE INDEX ix_telegram_contacts_recent
        ON telegram_contacts(project_id, last_seen_at DESC, chat_id DESC)
    """)
    # Only an activated key links an old private chat to a specific project.
    # The global subscriptions table by itself cannot establish project ownership.
    op.execute("""
        INSERT INTO telegram_contacts
            (project_id, chat_id, display_name, username, first_seen_at, last_seen_at)
        SELECT g.project_id, g.chat_id, s.display_name, s.username,
               min(g.activated_at), max(g.activated_at)
        FROM telegram_grants g
        LEFT JOIN telegram_subscriptions s ON s.chat_id = g.chat_id
        WHERE g.chat_id > 0 AND g.activated_at IS NOT NULL
        GROUP BY g.project_id, g.chat_id, s.display_name, s.username
    """)


def downgrade() -> None:
    op.drop_table("telegram_contacts")
