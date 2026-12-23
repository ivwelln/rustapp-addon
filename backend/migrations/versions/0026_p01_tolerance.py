"""Allow each project to override the Steam registration tolerance at runtime."""

import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("moderation_control", sa.Column("p01_tolerance_seconds", sa.Integer()))
    op.create_check_constraint(
        "ck_p01_tolerance", "moderation_control", "p01_tolerance_seconds BETWEEN 0 AND 259200"
    )


def downgrade() -> None:
    op.drop_column("moderation_control", "p01_tolerance_seconds")
