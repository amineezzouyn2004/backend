"""Sequential customer-facing order numbers.

Revision ID: 20261213_0005
Revises: 20261028_0004
Create Date: 2026-12-13
"""
from typing import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "20261213_0005"
down_revision: str | Sequence[str] | None = "20261028_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE SEQUENCE IF NOT EXISTS order_customer_number_seq START WITH 10001")
    op.add_column("orders", sa.Column("customer_number", sa.Integer(), nullable=True))
    op.execute(
        """
        UPDATE orders
        SET customer_number = nextval('order_customer_number_seq')
        WHERE customer_number IS NULL
        """
    )
    op.create_index("ix_orders_customer_number", "orders", ["customer_number"], unique=True)
    op.alter_column("orders", "customer_number", nullable=False)


def downgrade() -> None:
    op.drop_index("ix_orders_customer_number", table_name="orders")
    op.drop_column("orders", "customer_number")
    op.execute("DROP SEQUENCE IF EXISTS order_customer_number_seq")
