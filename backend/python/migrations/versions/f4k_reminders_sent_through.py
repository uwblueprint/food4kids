"""Track how far the route-reminder job has sent."""

import sqlalchemy as sa
from alembic import op

revision = "f4k_reminders_sent_through"
down_revision = "f4krp300"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "system_settings",
        sa.Column("reminders_sent_through", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("system_settings", "reminders_sent_through")
