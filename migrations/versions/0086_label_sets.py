"""Saved label lists for the Print labels page — "💾 Save" keeps the
labels on the page (items in order, ticks, custom labels) under a name, to
open and print again later.

Revision ID: 0086
Revises: 0085
Create Date: 2026-12-05
"""
from alembic import op
import sqlalchemy as sa

revision = "0086"
down_revision = "0085"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "label_sets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),           # JSON list, in page order
        sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_label_sets_updated_at", "label_sets", ["updated_at"])


def downgrade() -> None:
    op.drop_index("ix_label_sets_updated_at", table_name="label_sets")
    op.drop_table("label_sets")
