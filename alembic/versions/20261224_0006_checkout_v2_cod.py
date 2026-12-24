"""Checkout v2: delivery address, payment method/status, fees, payment ledger.

Additive only. Existing rows keep NULL in every new column, which the new
constraints treat as "legacy order".

Revision ID: 20261224_0006
Revises: 20261213_0005
Create Date: 2026-12-24
"""
from typing import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "20261224_0006"
down_revision: str | Sequence[str] | None = "20261213_0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LEGACY_TOTAL = "subtotal_minor - discount_minor = total_minor"
_CHECKOUT_TOTAL = (
    "subtotal_minor - discount_minor + coalesce(shipping_minor, 0) "
    "+ coalesce(payment_fee_minor, 0) = total_minor"
)


def upgrade() -> None:
    op.add_column("orders", sa.Column("delivery_address", sa.String(length=200), nullable=True))
    op.add_column("orders", sa.Column("payment_method", sa.String(length=20), nullable=True))
    op.add_column("orders", sa.Column("payment_status", sa.String(length=20), nullable=True))
    op.add_column("orders", sa.Column("payment_fee_minor", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_orders_payment_fee_nonnegative",
        "orders",
        "payment_fee_minor IS NULL OR payment_fee_minor >= 0",
    )
    op.create_check_constraint(
        "ck_orders_payment_method",
        "orders",
        "payment_method IS NULL OR payment_method IN ('cod', 'card')",
    )
    op.create_check_constraint(
        "ck_orders_payment_status",
        "orders",
        "payment_status IS NULL OR payment_status IN "
        "('due_on_delivery', 'collected', 'pending', 'paid', 'failed', 'cancelled')",
    )
    # Legacy rows (payment_method IS NULL) keep the original merchandise-only rule.
    op.drop_constraint("ck_orders_merchandise_total", "orders", type_="check")
    op.create_check_constraint(
        "ck_orders_merchandise_total",
        "orders",
        f"(payment_method IS NULL AND {_LEGACY_TOTAL}) "
        f"OR (payment_method IS NOT NULL AND {_CHECKOUT_TOTAL})",
    )

    op.create_table(
        "order_payments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("order_id", sa.Uuid(), sa.ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("method", sa.String(length=20), nullable=False),
        sa.Column("provider", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("provider_reference", sa.String(length=120), nullable=True),
        sa.Column("collected_minor", sa.Integer(), nullable=True),
        sa.Column("collected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("collected_by", sa.String(length=100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("amount_minor >= 0", name="ck_order_payments_amount_nonnegative"),
        sa.CheckConstraint(
            "collected_minor IS NULL OR collected_minor >= 0",
            name="ck_order_payments_collected_nonnegative",
        ),
        sa.CheckConstraint("currency = 'MAD'", name="ck_order_payments_currency_mad"),
        sa.UniqueConstraint("order_id", name="uq_order_payments_order"),
    )
    op.create_index("ix_order_payments_order_id", "order_payments", ["order_id"])
    op.create_index("ix_order_payments_status", "order_payments", ["status"])


def downgrade() -> None:
    op.drop_index("ix_order_payments_status", table_name="order_payments")
    op.drop_index("ix_order_payments_order_id", table_name="order_payments")
    op.drop_table("order_payments")
    op.drop_constraint("ck_orders_merchandise_total", "orders", type_="check")
    op.create_check_constraint("ck_orders_merchandise_total", "orders", _LEGACY_TOTAL)
    op.drop_constraint("ck_orders_payment_status", "orders", type_="check")
    op.drop_constraint("ck_orders_payment_method", "orders", type_="check")
    op.drop_constraint("ck_orders_payment_fee_nonnegative", "orders", type_="check")
    op.drop_column("orders", "payment_fee_minor")
    op.drop_column("orders", "payment_status")
    op.drop_column("orders", "payment_method")
    op.drop_column("orders", "delivery_address")
