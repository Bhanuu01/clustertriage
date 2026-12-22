"""Index incidents by source and reference: a new report is compared with earlier ones of the same thing."""

from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_incidents_source_ref", "incidents", ["source", "external_ref"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_incidents_source_ref", table_name="incidents")
