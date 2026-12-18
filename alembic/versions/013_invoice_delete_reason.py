"""invoice delete reason and deleted_at index

Revision ID: 013
Revises: 012
Create Date: 2026-12-17

Adds optional ``delete_reason`` and an index on ``deleted_at`` to ``invoices``
so staff can soft-delete mistaken/trial invoices and inspect/restore them.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "013"
down_revision: str | None = "012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("invoices", sa.Column("delete_reason", sa.String(500), nullable=True))
    op.create_index("ix_invoices_deleted_at", "invoices", ["deleted_at"])


def downgrade() -> None:
    op.drop_index("ix_invoices_deleted_at", table_name="invoices")
    op.drop_column("invoices", "delete_reason")
