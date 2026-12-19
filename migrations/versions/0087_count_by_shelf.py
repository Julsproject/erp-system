"""Count by shelf — one stock count split into a form per shelf, each counted
by its own person (a Counter helper or staff). An item counted on two shelves
is added together; review flags on each line let a manager send an item back
for a recount or accept its short/over before finishing.

Revision ID: 0087
Revises: 0086
Create Date: 2026-12-19
"""
from alembic import op
import sqlalchemy as sa

revision = "0087"
down_revision = "0086"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("stock_counts", sa.Column("by_shelf", sa.Boolean(), nullable=False, server_default=sa.false()))

    op.add_column("stock_count_lines", sa.Column("review_status", sa.String(10), nullable=True))
    op.add_column("stock_count_lines", sa.Column("reviewed_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True))
    op.add_column("stock_count_lines", sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "stock_count_forms",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("stock_count_id", sa.Integer(), sa.ForeignKey("stock_counts.id"), nullable=False),
        sa.Column("shelf_id", sa.Integer(), sa.ForeignKey("shelves.id"), nullable=True),
        sa.Column("part", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("assigned_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("status", sa.String(10), nullable=False, server_default="open"),
        sa.Column("done_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("done_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_stock_count_forms_stock_count_id", "stock_count_forms", ["stock_count_id"])

    op.create_table(
        "stock_count_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("stock_count_id", sa.Integer(), sa.ForeignKey("stock_counts.id"), nullable=False),
        sa.Column("form_id", sa.Integer(), sa.ForeignKey("stock_count_forms.id"), nullable=False),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id"), nullable=False),
        sa.Column("counted_qty", sa.Numeric(18, 6), nullable=False, server_default="0"),
        sa.Column("unit_breakdown", sa.Text(), nullable=True),
        sa.Column("counted_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("counted_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("form_id", "product_id", name="uq_stock_count_entry_form_product"),
    )
    op.create_index("ix_stock_count_entries_stock_count_id", "stock_count_entries", ["stock_count_id"])
    op.create_index("ix_stock_count_entries_form_id", "stock_count_entries", ["form_id"])
    op.create_index("ix_stock_count_entries_product_id", "stock_count_entries", ["product_id"])


def downgrade() -> None:
    op.drop_index("ix_stock_count_entries_product_id", table_name="stock_count_entries")
    op.drop_index("ix_stock_count_entries_form_id", table_name="stock_count_entries")
    op.drop_index("ix_stock_count_entries_stock_count_id", table_name="stock_count_entries")
    op.drop_table("stock_count_entries")
    op.drop_index("ix_stock_count_forms_stock_count_id", table_name="stock_count_forms")
    op.drop_table("stock_count_forms")
    op.drop_column("stock_count_lines", "reviewed_at")
    op.drop_column("stock_count_lines", "reviewed_by")
    op.drop_column("stock_count_lines", "review_status")
    op.drop_column("stock_counts", "by_shelf")
