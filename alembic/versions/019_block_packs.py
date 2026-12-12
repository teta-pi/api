"""block packs — catalogue + orders, provider-agnostic (1.36)

Builds on 017 (block_entitlements), does not fork it. The effective allowance
stays settings.included_block_allowance + SUM(block_entitlements.granted_blocks).

- block_packs: the purchasable packs as data (owner, 2026-10-15: +10 $7,
  +100 $49, +1000 $149, one-time, permanent). Seeded here; routes read the
  table, nothing hardcoded in a route.
- pack_orders: one row per purchase attempt. Provider-agnostic (provider +
  provider_ref); the only provider today is 'manual' (an admin marks it paid).
  Stripe (1.31) becomes one more provider value, no schema change.
- block_entitlements.order_id: links a ledger row to the order that produced
  it. A partial UNIQUE index on (order_id, granted_blocks > 0) lets each order
  write at most ONE grant (positive) and ONE reversal (negative, a refund) —
  "never twice" is enforced by Postgres, not only by the route. The ledger
  stays append-only (017's trigger is untouched; ADD COLUMN is DDL, not a row
  UPDATE).

Revision ID: 019
Revises: 018
Create Date: 2026-12-12
"""

import sqlalchemy as sa

from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "019"
down_revision = "018"
branch_labels = None
depends_on = None

ORDER_STATUSES = ("pending", "paid", "failed", "cancelled", "refunded")


def upgrade() -> None:
    packs = op.create_table(
        "block_packs",
        sa.Column("id", sa.String(20), primary_key=True),
        sa.Column("blocks", sa.Integer(), nullable=False),
        sa.Column("price_cents", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="USD"),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("sort", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("blocks > 0", name="ck_block_packs_blocks_positive"),
        sa.CheckConstraint("price_cents >= 0", name="ck_block_packs_price_nonneg"),
    )
    op.bulk_insert(
        packs,
        [
            {"id": "pack_10", "blocks": 10, "price_cents": 700, "currency": "USD", "active": True, "sort": 1},
            {"id": "pack_100", "blocks": 100, "price_cents": 4900, "currency": "USD", "active": True, "sort": 2},
            {"id": "pack_1000", "blocks": 1000, "price_cents": 14900, "currency": "USD", "active": True, "sort": 3},
        ],
    )

    op.create_table(
        "pack_orders",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("business_id", UUID(as_uuid=True), sa.ForeignKey("businesses.id"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("pack_id", sa.String(20), sa.ForeignKey("block_packs.id"), nullable=False),
        # Snapshots: a later catalogue price change never rewrites an order.
        sa.Column("blocks", sa.Integer(), nullable=False),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("provider_ref", sa.String(255), nullable=True),
        sa.Column("idempotency_key", sa.String(100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refunded_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in ORDER_STATUSES) + ")",
            name="ck_pack_orders_status",
        ),
        sa.UniqueConstraint("provider", "provider_ref", name="uq_pack_orders_provider_ref"),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_pack_orders_user_idem"),
    )
    op.create_index("ix_pack_orders_business", "pack_orders", ["business_id"])
    op.create_index("ix_pack_orders_user", "pack_orders", ["user_id"])
    op.create_index("ix_pack_orders_status", "pack_orders", ["status"])

    op.add_column(
        "block_entitlements",
        sa.Column("order_id", UUID(as_uuid=True), sa.ForeignKey("pack_orders.id"), nullable=True),
    )
    # At most one grant (>0) and one reversal (<0) per order.
    op.execute(
        "CREATE UNIQUE INDEX uq_block_entitlements_order_direction "
        "ON block_entitlements (order_id, (granted_blocks > 0)) "
        "WHERE order_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_block_entitlements_order_direction")
    # Ledger rows that came from an order keep their granted_blocks; only the
    # link column goes (the allowance sum is unchanged by a downgrade).
    op.drop_column("block_entitlements", "order_id")
    op.drop_index("ix_pack_orders_status", table_name="pack_orders")
    op.drop_index("ix_pack_orders_user", table_name="pack_orders")
    op.drop_index("ix_pack_orders_business", table_name="pack_orders")
    op.drop_table("pack_orders")
    op.drop_table("block_packs")
