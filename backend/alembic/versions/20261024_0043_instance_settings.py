"""Singleton instance_settings with the irreversible self-host bootstrap marker (ADR-0024)."""

import sqlalchemy as sa

from alembic import op

revision = "20261024_0043"
down_revision = "20261023_0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "instance_settings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("bootstrap_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("id = 1", name="ck_instance_settings_singleton"),
    )
    # An instance that already has a platform admin has, by definition, finished its bootstrap.
    op.execute(
        "INSERT INTO instance_settings (id, bootstrap_completed_at) "
        "SELECT 1, now() WHERE EXISTS (SELECT 1 FROM platform_staff WHERE role = 'admin' AND is_active)"
    )


def downgrade() -> None:
    op.drop_table("instance_settings")
