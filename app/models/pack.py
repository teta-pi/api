import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

ORDER_STATUSES = ("pending", "paid", "failed", "cancelled", "refunded")


class BlockPack(Base):
    """Purchasable one-time block pack (1.36 catalogue, seeded by migration 019).

    Data, not code: price or availability changes are a row change, never a
    route change. `id` doubles as the block_entitlements.source of the grant
    a paid order writes ('pack_10' | 'pack_100' | 'pack_1000').
    """

    __tablename__ = "block_packs"

    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    blocks: Mapped[int] = mapped_column(Integer, nullable=False)
    price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="USD")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sort: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class PackOrder(Base):
    """One purchase attempt of a BlockPack for one entity (1.36).

    Provider-agnostic: `provider` names the PaymentProvider that owns it
    ('manual' today; Stripe is 1.31) and `provider_ref` is that provider's id
    for the checkout. Lifecycle: pending → paid → refunded, or pending →
    cancelled | failed. blocks/amount/currency are snapshots of the pack at
    order time. Only `paid` writes to block_entitlements (one row, same
    transaction — see app/services/payments/orders.py).
    """

    __tablename__ = "pack_orders"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("businesses.id"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    pack_id: Mapped[str] = mapped_column(String(20), ForeignKey("block_packs.id"), nullable=False)
    blocks: Mapped[int] = mapped_column(Integer, nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    provider_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
