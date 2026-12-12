"""Pack-order state machine + the only code that writes pack ledger rows (1.36).

    pending ──mark_order_paid──▶ paid ──refund_order──▶ refunded
       │
       ├──cancel_order──▶ cancelled
       └──(provider)────▶ failed

Ledger rule: `paid` writes exactly ONE block_entitlements row
(+order.blocks, source = pack id, order_id = order.id) and `refunded` writes
exactly ONE compensating row (-order.blocks, source 'refund', same order_id),
each in the same transaction as the status change. The order row is locked
(SELECT … FOR UPDATE) for the transition; the partial UNIQUE index from
migration 019 is the backstop if two transactions race anyway.

Refund rule (decided 1.36, docs/api.md): a refund may never leave an entity
with total allowance below the blocks it already uses. It is rejected (409)
and the owner deletes blocks first. No "force" — published blocks are never
silently over-cap.

Functions flush, never commit: the caller commits (the admin routes do it
through _audit, so status change + ledger row + audit row are one commit).
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.blocks import block_allowance, block_usage, packs_url  # noqa: F401 — re-exported
from app.core.config import settings
from app.models.block_entitlement import BlockEntitlement
from app.models.business import Business
from app.models.pack import BlockPack, PackOrder
from app.models.user import User
from app.services.payments import CheckoutResult, get_provider


class OrderError(Exception):
    """A request the order state machine refuses. `status_code` is the HTTP
    code the route should answer with; `detail` is the response body."""

    def __init__(self, status_code: int, detail: str | dict) -> None:
        super().__init__(detail if isinstance(detail, str) else detail.get("message", ""))
        self.status_code = status_code
        self.detail = detail


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── Allowance ────────────────────────────────────────────────────────────────


async def allowance_breakdown(db: AsyncSession, business_id: uuid.UUID) -> dict:
    """{included, purchased, refunded, total, used, remaining} for one entity.

    `purchased` is every positive grant (packs and admin comps), `refunded`
    the absolute sum of negative compensating rows. total = included +
    purchased - refunded, the same number block_allowance() returns."""
    row = (
        await db.execute(
            select(
                func.coalesce(
                    func.sum(case((BlockEntitlement.granted_blocks > 0, BlockEntitlement.granted_blocks), else_=0)),
                    0,
                ),
                func.coalesce(
                    func.sum(case((BlockEntitlement.granted_blocks < 0, -BlockEntitlement.granted_blocks), else_=0)),
                    0,
                ),
            ).where(BlockEntitlement.business_id == business_id)
        )
    ).one()
    purchased, refunded = int(row[0]), int(row[1])
    used = await block_usage(db, business_id)
    included = settings.included_block_allowance
    total = included + purchased - refunded
    return {
        "included": included,
        "purchased": purchased,
        "refunded": refunded,
        "total": total,
        "used": used,
        "remaining": max(total - used, 0),
    }


# ── Orders ───────────────────────────────────────────────────────────────────


async def create_order(
    db: AsyncSession,
    business: Business,
    user: User,
    pack_id: str,
    idempotency_key: str | None = None,
) -> tuple[PackOrder, CheckoutResult | None, bool]:
    """Create a pending order for an *owned* entity (ownership is checked by
    the route). Returns (order, checkout, created). The same
    idempotency_key from the same user returns the existing order with
    created=False and no new checkout — a double-click or a retried request
    never makes two orders."""
    if idempotency_key:
        existing = (
            await db.execute(
                select(PackOrder).where(
                    PackOrder.user_id == user.id, PackOrder.idempotency_key == idempotency_key
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing.business_id != business.id or existing.pack_id != pack_id:
                raise OrderError(409, "idempotency_key already used for a different order")
            return existing, None, False

    pack = (await db.execute(select(BlockPack).where(BlockPack.id == pack_id))).scalar_one_or_none()
    if pack is None:
        raise OrderError(404, "Pack not found")
    if not pack.active:
        # 1.36b: a retired pack is a known id that can't be bought any more —
        # 409, not 404, so a client holding a stale catalogue can tell.
        raise OrderError(409, {"message": "This pack is no longer available", "pack_id": pack.id})

    # 1.36b: cap open pending orders per entity. The business row is locked
    # first so two concurrent requests can't both pass the count; this also
    # bounds how many rows the manual provider can accumulate per entity
    # even if the Redis rate limiter is down (it fails open).
    await db.execute(select(Business.id).where(Business.id == business.id).with_for_update())
    pending = (
        await db.execute(
            select(func.count(PackOrder.id)).where(
                PackOrder.business_id == business.id, PackOrder.status == "pending"
            )
        )
    ).scalar_one()
    limit = settings.max_pending_orders_per_entity
    if pending >= limit:
        raise OrderError(
            409,
            {
                "message": f"This entity already has {pending} pending orders. "
                "Cancel one or wait for it to be confirmed.",
                "pending": pending,
                "limit": limit,
            },
        )

    provider = get_provider()
    order = PackOrder(
        id=uuid.uuid4(),
        business_id=business.id,
        user_id=user.id,
        pack_id=pack.id,
        blocks=pack.blocks,
        amount_cents=pack.price_cents,
        currency=pack.currency,
        status="pending",
        provider=provider.name,
        idempotency_key=idempotency_key,
        # Set client-side so the response can read them without a refresh
        # (server_default columns are expired after INSERT under asyncio).
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(order)
    checkout = await provider.create_checkout(order)
    order.provider_ref = checkout.provider_ref
    try:
        await db.flush()
    except IntegrityError:
        # Concurrent request with the same idempotency_key won the insert.
        await db.rollback()
        raise OrderError(409, "Duplicate order request — retry to get the existing order") from None
    return order, checkout, True


async def _locked_order(db: AsyncSession, order_id: uuid.UUID) -> PackOrder:
    order = (
        await db.execute(select(PackOrder).where(PackOrder.id == order_id).with_for_update())
    ).scalar_one_or_none()
    if order is None:
        raise OrderError(404, "Order not found")
    return order


async def mark_order_paid(db: AsyncSession, order_id: uuid.UUID, granted_by: str) -> PackOrder:
    """pending → paid + ONE ledger grant. Paying an order twice is a 409,
    never a second grant."""
    order = await _locked_order(db, order_id)
    if order.status == "paid":
        raise OrderError(409, {"message": "Order is already paid", "status": order.status})
    if order.status != "pending":
        raise OrderError(409, {"message": f"Only a pending order can be paid (this one is {order.status})", "status": order.status})

    order.status = "paid"
    order.paid_at = order.updated_at = _now()
    db.add(
        BlockEntitlement(
            business_id=order.business_id,
            granted_blocks=order.blocks,
            source=order.pack_id,
            granted_by=granted_by,
            note=f"pack order {order.id} via {order.provider}",
            order_id=order.id,
        )
    )
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise OrderError(409, {"message": "Order already granted", "status": "paid"}) from None
    return order


async def refund_order(db: AsyncSession, order_id: uuid.UUID, granted_by: str) -> PackOrder:
    """paid → refunded + ONE compensating ledger row. Rejected if the entity
    would end up with fewer allowed blocks than it already uses."""
    order = await _locked_order(db, order_id)
    if order.status != "paid":
        raise OrderError(409, {"message": f"Only a paid order can be refunded (this one is {order.status})", "status": order.status})

    used = await block_usage(db, order.business_id)
    total_after = await block_allowance(db, order.business_id) - order.blocks
    if total_after < used:
        raise OrderError(
            409,
            {
                "message": "Refund would leave the entity below the blocks it already uses. "
                "The owner must delete blocks first.",
                "used": used,
                "total_after": total_after,
                "blocks_to_remove": used - total_after,
            },
        )

    await get_provider(order.provider).refund(order)
    order.status = "refunded"
    order.refunded_at = order.updated_at = _now()
    db.add(
        BlockEntitlement(
            business_id=order.business_id,
            granted_blocks=-order.blocks,
            source="refund",
            granted_by=granted_by,
            note=f"refund of pack order {order.id}",
            order_id=order.id,
        )
    )
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise OrderError(409, {"message": "Order already refunded", "status": "refunded"}) from None
    return order


async def cancel_order(db: AsyncSession, order_id: uuid.UUID, user: User | None = None) -> PackOrder:
    """pending → cancelled. With `user`, only that user's own order (owner
    path); without, any order (admin path). Never touches the ledger."""
    order = await _locked_order(db, order_id)
    if user is not None and order.user_id != user.id:
        raise OrderError(404, "Order not found")
    if order.status != "pending":
        raise OrderError(409, {"message": f"Only a pending order can be cancelled (this one is {order.status})", "status": order.status})
    order.status = "cancelled"
    order.updated_at = _now()
    await db.flush()
    return order
