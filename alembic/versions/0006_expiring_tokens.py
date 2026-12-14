"""Expiring offline access tokens: expiry and refresh token on stores and installations.

Revision ID: 0006
Revises: 0005
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

TABLES = ("stores", "installations")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("access_token_expires_at", sa.DateTime(timezone=True)))
        op.add_column(table, sa.Column("refresh_token_enc", sa.Text()))
        op.add_column(table, sa.Column("refresh_token_expires_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    # Drops nothing: the columns may hold live refresh tokens.
    pass
