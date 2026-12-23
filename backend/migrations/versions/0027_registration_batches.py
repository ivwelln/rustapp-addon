"""P19 registration intervals and the P20 Telegram inbox."""

from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE telegram_kd_notices ADD COLUMN kind text NOT NULL DEFAULT 'kd'")
    op.drop_index("uq_kd_session", table_name="telegram_kd_notices")
    op.create_index(
        "uq_kd_session",
        "telegram_kd_notices",
        ["project_id", "steam_id", "server_id", "connected_at", "chat_id", "kind"],
        unique=True,
    )
    op.execute("""
        CREATE TABLE registration_batches (
            id bigserial PRIMARY KEY, project_id integer NOT NULL,
            start_s bigint NOT NULL, end_s bigint NOT NULL, mode text NOT NULL,
            revision integer NOT NULL DEFAULT 1, stats jsonb,
            CONSTRAINT ck_batch_span CHECK (start_s <= end_s AND end_s - start_s < 259200),
            CONSTRAINT ck_batch_mode CHECK
                (mode IN ('review','observe','suggested','ignored','expired'))
        )
    """)
    op.create_index("ix_batch_project", "registration_batches", ["project_id", "mode"])
    op.execute("""
        CREATE TABLE telegram_batch_notices (
            batch_id bigint REFERENCES registration_batches(id) ON DELETE CASCADE,
            chat_id bigint REFERENCES telegram_subscriptions(chat_id) ON DELETE CASCADE,
            message_id bigint, PRIMARY KEY(batch_id,chat_id)
        )
    """)
    # These are observations from this specific project, not defaults for other servers.
    op.execute("""
        INSERT INTO registration_batches(project_id,start_s,end_s,mode)
        SELECT 9867, extract(epoch FROM (d || ' ' || a || '+03')::timestamptz),
                     extract(epoch FROM (d || ' ' || b || '+03')::timestamptz), m
        FROM (VALUES
            ('2026-11-13','11:54:06','11:56:11','review'),
            ('2026-10-23','10:19:32','10:21:36','review'),
            ('2026-11-19','12:01:00','12:03:16','observe'),
            ('2026-10-18','20:31:19','20:34:59','observe'),
            ('2026-11-17','19:27:04','19:30:29','observe'),
            ('2026-11-23','08:30:57','08:34:39','observe')
        ) v(d,a,b,m)
    """)


def downgrade() -> None:
    op.execute("DELETE FROM telegram_kd_notices WHERE kind <> 'kd'")
    op.drop_column("telegram_kd_notices", "kind")
    op.create_index(
        "uq_kd_session",
        "telegram_kd_notices",
        ["project_id", "steam_id", "server_id", "connected_at", "chat_id"],
        unique=True,
    )
    op.drop_table("telegram_batch_notices")
    op.drop_table("registration_batches")
