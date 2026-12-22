"""Index incidents by creation time: every list in the API and the web page sorts by it."""

from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_incidents_created_at", "incidents", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_incidents_created_at", table_name="incidents")
