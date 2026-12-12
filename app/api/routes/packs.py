"""Block packs — catalogue, allowance, orders (1.36).

Provider-agnostic purchase flow on top of the 1.30 block_entitlements ledger.
All state transitions live in app/services/payments/orders.py; this module is
only HTTP: auth, ownership, response shapes, audit rows for admin actions.

Public:  GET  /packs
Owner:   GET  /businesses/{id}/allowance
         POST /businesses/{id}/orders
         GET  /me/orders
         POST /me/orders/{id}/cancel
Admin:   GET  /admin/orders
         POST /admin/orders/{id}/mark-paid
         POST /admin/orders/{id}/refund
         POST /admin/orders/{id}/cancel
"""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_admin
from app.api.routes.admin import _audit
from app.api.routes.blocks import _get_owned_business, packs_url
from app.core import ratelimit
from app.core.config import settings
from app.core.database import get_db
from app.models.business import Business
from app.models.pack import ORDER_STATUSES, BlockPack, PackOrder
from app.models.user import User
from app.services.payments import orders as order_svc

router = APIRouter(tags=["packs"])
admin_router = APIRouter(prefix="/admin", tags=["admin"])


# ── Schemas ──────────────────────────────────────────────────────────────────


class PackOut(BaseModel):
    model_config = {"from_attributes": True}

    id: str
    blocks: int
    price_cents: int
    currency: str


class AllowanceOut(BaseModel):
    business_id: uuid.UUID
    included: int
    purchased: int
    refunded: int
    total: int
    used: int
    remaining: int
    packs_url: str


class OrderCreate(BaseModel):
    pack_id: str = Field(min_length=1, max_length=20)
    # Optional client-generated key: the same key from the same user returns
    # the same order instead of creating a second one.
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=100)


class OrderOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    business_id: uuid.UUID
    pack_id: str
    blocks: int
    amount_cents: int
    currency: str
    status: str
    provider: str
    created_at: datetime | None = None
    paid_at: datetime | None = None
    refunded_at: datetime | None = None


class CheckoutOut(BaseModel):
    # None for the manual provider: no hosted checkout, the order waits for
    # an admin to confirm payment.
    redirect_url: str | None


class OrderCreated(BaseModel):
    order: OrderOut
    checkout: CheckoutOut | None
    allowance: AllowanceOut


class AdminOrderOut(OrderOut):
    user_id: uuid.UUID
    provider_ref: str | None
    business_name: str | None = None
    user_email: str | None = None


def _raise(err: order_svc.OrderError) -> None:
    raise HTTPException(status_code=err.status_code, detail=err.detail) from err


async def _allowance(db: AsyncSession, business_id: uuid.UUID) -> AllowanceOut:
    return AllowanceOut(
        business_id=business_id,
        packs_url=packs_url(business_id),
        **(await order_svc.allowance_breakdown(db, business_id)),
    )


# ── Public / owner ───────────────────────────────────────────────────────────


@router.get("/packs", response_model=list[PackOut])
async def list_packs(db: AsyncSession = Depends(get_db)) -> list[BlockPack]:
    """Active packs, cheapest first. Public — prices are not a secret."""
    return list(
        (
            await db.execute(
                select(BlockPack).where(BlockPack.active.is_(True)).order_by(BlockPack.sort, BlockPack.blocks)
            )
        )
        .scalars()
        .all()
    )


@router.get("/businesses/{business_id}/allowance", response_model=AllowanceOut)
async def get_allowance(
    business_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AllowanceOut:
    await _get_owned_business(business_id, current_user, db)
    return await _allowance(db, business_id)


@router.post("/businesses/{business_id}/orders", response_model=OrderCreated, status_code=201)
async def create_order(
    business_id: uuid.UUID,
    payload: OrderCreate,
    response: Response,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> OrderCreated:
    """Owner of the entity only (403 otherwise). With the manual provider the
    order is created `pending` and `checkout.redirect_url` is null.

    Guards (1.36b): per-user Redis limit (429; fails open on a Redis outage,
    since the per-entity pending cap in the service is the hard bound), then
    at most settings.max_pending_orders_per_entity pending orders (409)."""
    business = await _get_owned_business(business_id, current_user, db)
    await ratelimit.enforce(
        f"ratelimit:pack_orders:user:{current_user.id}",
        limit=settings.rate_limit_pack_orders,
        window_seconds=settings.rate_limit_pack_orders_window_seconds,
        fail_open=True,
    )
    try:
        order, checkout, created = await order_svc.create_order(
            db, business, current_user, payload.pack_id, payload.idempotency_key
        )
    except order_svc.OrderError as err:
        _raise(err)
    await db.commit()
    if not created:
        response.status_code = 200
    return OrderCreated(
        order=OrderOut.model_validate(order),
        checkout=CheckoutOut(redirect_url=checkout.redirect_url) if checkout else None,
        allowance=await _allowance(db, business_id),
    )


@router.get("/me/orders", response_model=list[OrderOut])
async def my_orders(
    business_id: uuid.UUID | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[PackOrder]:
    q = select(PackOrder).where(PackOrder.user_id == current_user.id)
    if business_id is not None:
        q = q.where(PackOrder.business_id == business_id)
    return list((await db.execute(q.order_by(PackOrder.created_at.desc()).limit(200))).scalars().all())


@router.post("/me/orders/{order_id}/cancel", response_model=OrderOut)
async def cancel_my_order(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> PackOrder:
    try:
        order = await order_svc.cancel_order(db, order_id, user=current_user)
    except order_svc.OrderError as err:
        _raise(err)
    await db.commit()
    return order


# ── Admin ────────────────────────────────────────────────────────────────────


@admin_router.get("/orders", response_model=list[AdminOrderOut])
async def admin_list_orders(
    status: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> list[AdminOrderOut]:
    if status is not None and status not in ORDER_STATUSES:
        raise HTTPException(status_code=422, detail=f"status must be one of {list(ORDER_STATUSES)}")
    q = (
        select(PackOrder, Business.name, User.email)
        .join(Business, Business.id == PackOrder.business_id)
        .join(User, User.id == PackOrder.user_id)
    )
    if status is not None:
        q = q.where(PackOrder.status == status)
    rows = (await db.execute(q.order_by(PackOrder.created_at.desc()).limit(limit))).all()
    out = []
    for order, business_name, user_email in rows:
        item = AdminOrderOut.model_validate(order)
        item.business_name = business_name
        item.user_email = user_email
        out.append(item)
    return out


async def _admin_transition(db: AsyncSession, admin: User, order_id: uuid.UUID, action: str) -> dict:
    try:
        if action == "mark_paid":
            order = await order_svc.mark_order_paid(db, order_id, granted_by=admin.email)
        elif action == "refund":
            order = await order_svc.refund_order(db, order_id, granted_by=admin.email)
        else:
            order = await order_svc.cancel_order(db, order_id)
    except order_svc.OrderError as err:
        _raise(err)
    # _audit commits: status change + ledger row + audit row land together.
    await _audit(
        db, admin, f"orders.{action}", target_type="pack_order", target_id=str(order.id),
        detail={
            "business_id": str(order.business_id),
            "pack_id": order.pack_id,
            "blocks": order.blocks,
            "amount_cents": order.amount_cents,
            "currency": order.currency,
            "provider": order.provider,
        },
    )
    return {
        "order": OrderOut.model_validate(order),
        "allowance": await _allowance(db, order.business_id),
    }


@admin_router.post("/orders/{order_id}/mark-paid")
async def admin_mark_paid(
    order_id: uuid.UUID,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Manual provider: confirm the money arrived. Writes one ledger grant."""
    return await _admin_transition(db, admin, order_id, "mark_paid")


@admin_router.post("/orders/{order_id}/refund")
async def admin_refund(
    order_id: uuid.UUID,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Paid → refunded. 409 if it would drop the entity below its used blocks."""
    return await _admin_transition(db, admin, order_id, "refund")


@admin_router.post("/orders/{order_id}/cancel")
async def admin_cancel(
    order_id: uuid.UUID,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await _admin_transition(db, admin, order_id, "cancel")
