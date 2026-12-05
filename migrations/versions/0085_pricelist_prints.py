"""A4 price list print history — every "Print A4" is remembered (title,
layout, text size, the items in their order) so a sheet can be opened and
printed again later, with today's prices.

Revision ID: 0085
Revises: 0084
Create Date: 2026-11-23
"""
from alembic import op
import sqlalchemy as sa

revision = "0085"
down_revision = "0084"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pricelist_prints",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("title", sa.String(120), nullable=True),
        sa.Column("layout", sa.String(10), nullable=False),          # columns x rows, e.g. "4x6"
        sa.Column("text_size", sa.String(10), nullable=False, server_default="1"),
        sa.Column("show_shop", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("product_ids", sa.Text(), nullable=False),         # JSON list, in paper order
        sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_pricelist_prints_created_at", "pricelist_prints", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_pricelist_prints_created_at", table_name="pricelist_prints")
    op.drop_table("pricelist_prints")
