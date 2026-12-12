"""1.36 — block-pack purchase infrastructure (catalogue, orders, manual provider).

Same unit style as test_block_quota.py: route/service functions are called
directly with a stub session (no Postgres on the CI runner). The two DB-level
guarantees — the partial UNIQUE index on block_entitlements(order_id,
granted_blocks > 0) and the 017 append-only trigger — are asserted here on
the migration source and proven against Postgres on prod after deploy
(docs/database.md).
"""

import importlib.util
import pathlib
import uuid

import pytest
from fastapi import HTTPException, Response
from sqlalchemy.exc import IntegrityError

from app.api.routes import blocks as blocks_route
from app.api.routes import packs as packs_route
from app.core.config import settings
from app.models.audit_log import AdminAuditLog
from app.models.block_entitlement import GRANT_SOURCES, BlockEntitlement
from app.models.business import Business
from app.models.pack import BlockPack, PackOrder
from app.services import payments
from app.services.payments import orders as order_svc
from app.services.payments.base import ProviderNotSupported

VERSIONS = pathlib.Path(__file__).resolve().parent.parent / "alembic" / "versions"


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value

    def scalar_one_or_none(self):
        return self._value

    def one(self):
        return self._value

    def scalars(self):
        return self

    def all(self):
        return self._value or []


class _Session:
    """Queued results per execute() call, in call order. `flush_error`
    makes the next flush raise (to model the DB unique index firing)."""

    def __init__(self, *rows, flush_error: Exception | None = None) -> None:
        self.rows = list(rows)
        self.added: list = []
        self.flush_error = flush_error
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, _stmt):
        return _Result(self.rows.pop(0) if self.rows else None)

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        if self.flush_error is not None:
            err, self.flush_error = self.flush_error, None
            raise err

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    def ledger(self) -> list[BlockEntitlement]:
        return [o for o in self.added if isinstance(o, BlockEntitlement)]


class _User:
    def __init__(self, role: str = "user") -> None:
        self.id = uuid.uuid4()
        self.email = f"{self.id.hex[:8]}@example.test"
        self.role = role


def _pack(pack_id: str = "pack_10", blocks: int = 10, price: int = 700) -> BlockPack:
    return BlockPack(id=pack_id, blocks=blocks, price_cents=price, currency="USD", active=True, sort=1)


def _order(status: str = "pending", blocks: int = 10, user_id=None) -> PackOrder:
    return PackOrder(
        id=uuid.uuid4(),
        business_id=uuid.uuid4(),
        user_id=user_id or uuid.uuid4(),
        pack_id="pack_10",
        blocks=blocks,
        amount_cents=700,
        currency="USD",
        status=status,
        provider="manual",
    )


@pytest.fixture
def no_ratelimit(monkeypatch: pytest.MonkeyPatch) -> list:
    """Record ratelimit.enforce calls instead of hitting Redis."""
    calls: list = []

    async def _enforce(key, **kwargs):
        calls.append((key, kwargs))

    monkeypatch.setattr(packs_route.ratelimit, "enforce", _enforce)
    return calls


def _integrity() -> IntegrityError:
    return IntegrityError("INSERT", {}, Exception("duplicate key"))


# ── Allowance math ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_allowance_breakdown_counts_grants_and_refunds() -> None:
    # (sum of positive rows, abs sum of negative rows), then block_usage.
    db = _Session((110, 10), 7)
    out = await order_svc.allowance_breakdown(db, uuid.uuid4())
    inc = settings.included_block_allowance
    assert out == {
        "included": inc,
        "purchased": 110,
        "refunded": 10,
        "total": inc + 100,
        "used": 7,
        "remaining": inc + 100 - 7,
    }


@pytest.mark.asyncio
async def test_allowance_remaining_never_negative() -> None:
    # An admin-era entity above its cap (e.g. refunded before 1.36's rule)
    # reports 0 remaining, not a negative number.
    db = _Session((0, 0), settings.included_block_allowance + 3)
    out = await order_svc.allowance_breakdown(db, uuid.uuid4())
    assert out["remaining"] == 0


@pytest.mark.asyncio
async def test_block_allowance_sum_includes_refund_rows() -> None:
    # block_allowance() is a plain SUM — a -10 refund row against a +10
    # grant nets to zero, i.e. back to the included allowance.
    db = _Session(0)
    assert await blocks_route.block_allowance(db, uuid.uuid4()) == settings.included_block_allowance


@pytest.mark.asyncio
async def test_402_carries_remaining_zero_and_packs_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.schemas.block import BlockCreate

    async def _owned(*_a, **_k):
        return object()

    monkeypatch.setattr(blocks_route, "_get_owned_business", _owned)
    business_id = uuid.uuid4()
    db = _Session(10, 0)  # used=10, grants=0 → allowance 10
    with pytest.raises(HTTPException) as exc:
        await blocks_route.add_block(
            business_id=business_id,
            payload=BlockCreate(title="block 11"),
            db=db,  # type: ignore[arg-type]
            current_user=object(),  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 402
    body = exc.value.detail
    assert body["remaining"] == 0
    assert body["packs_url"] == f"{settings.app_url}/profile/packs?entity={business_id}"
    # 1.30 keys are kept for existing clients.
    assert body["used"] == 10 and body["allowance"] == 10 and "next_pack" in body


# ── Catalogue ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_packs_returns_rows_from_table() -> None:
    rows = [_pack(), _pack("pack_100", 100, 4900), _pack("pack_1000", 1000, 14900)]
    out = await packs_route.list_packs(db=_Session(rows))  # type: ignore[arg-type]
    assert [p.id for p in out] == ["pack_10", "pack_100", "pack_1000"]


def test_packs_route_is_public_and_allowance_is_not() -> None:
    from app.api.deps import get_current_user, require_admin
    from app.main import app

    mounted = app.openapi()["paths"]
    for path in (
        "/api/v1/packs",
        "/api/v1/businesses/{business_id}/allowance",
        "/api/v1/businesses/{business_id}/orders",
        "/api/v1/me/orders",
        "/api/v1/admin/orders",
        "/api/v1/admin/orders/{order_id}/mark-paid",
        "/api/v1/admin/orders/{order_id}/refund",
    ):
        assert path in mounted, f"{path} not mounted"

    def deps(router, path: str, method: str) -> set:
        for r in router.routes:
            if r.path == path and method in r.methods:
                return {d.call for d in r.dependant.dependencies}
        raise AssertionError(f"{method} {path} not on router")

    assert get_current_user not in deps(packs_route.router, "/packs", "GET")
    assert get_current_user in deps(packs_route.router, "/businesses/{business_id}/allowance", "GET")
    assert get_current_user in deps(packs_route.router, "/businesses/{business_id}/orders", "POST")
    assert get_current_user in deps(packs_route.router, "/me/orders", "GET")
    for path in ("/admin/orders", "/admin/orders/{order_id}/mark-paid", "/admin/orders/{order_id}/refund"):
        method = "GET" if path == "/admin/orders" else "POST"
        assert require_admin in deps(packs_route.admin_router, path, method)


# ── Create order ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_non_owner_cannot_order_or_read_allowance() -> None:
    from app.api.routes.packs import OrderCreate

    owner, stranger = _User(), _User()
    business = Business(id=uuid.uuid4(), owner_id=owner.id)

    with pytest.raises(HTTPException) as exc:
        await packs_route.create_order(
            business_id=business.id,
            payload=OrderCreate(pack_id="pack_10"),
            response=Response(),
            db=_Session(business),  # type: ignore[arg-type]
            current_user=stranger,  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 403

    with pytest.raises(HTTPException) as exc:
        await packs_route.get_allowance(
            business_id=business.id,
            db=_Session(business),  # type: ignore[arg-type]
            current_user=stranger,  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_create_order_is_pending_manual_with_price_snapshot(no_ratelimit: list) -> None:
    from app.api.routes.packs import OrderCreate

    owner = _User()
    business = Business(id=uuid.uuid4(), owner_id=owner.id)
    # business lookup, pack lookup, business row lock, pending count, then
    # allowance (sums, usage).
    db = _Session(business, _pack("pack_100", 100, 4900), None, 0, (0, 0), 3)
    resp = Response()
    out = await packs_route.create_order(
        business_id=business.id,
        payload=OrderCreate(pack_id="pack_100"),
        response=resp,
        db=db,  # type: ignore[arg-type]
        current_user=owner,  # type: ignore[arg-type]
    )
    assert out.order.status == "pending"
    assert out.order.provider == "manual"
    assert out.order.blocks == 100 and out.order.amount_cents == 4900 and out.order.currency == "USD"
    assert out.checkout is not None and out.checkout.redirect_url is None
    (order,) = [o for o in db.added if isinstance(o, PackOrder)]
    assert order.provider_ref == f"manual:{order.id}"
    assert order.user_id == owner.id
    # A pending order grants nothing.
    assert db.ledger() == []
    assert out.allowance.total == settings.included_block_allowance
    assert db.commits == 1


@pytest.mark.asyncio
async def test_create_order_same_idempotency_key_returns_same_order(no_ratelimit: list) -> None:
    from app.api.routes.packs import OrderCreate

    owner = _User()
    business = Business(id=uuid.uuid4(), owner_id=owner.id)
    existing = _order(user_id=owner.id)
    existing.business_id = business.id
    existing.idempotency_key = "click-abcdef12"
    db = _Session(business, existing, (0, 0), 0)
    resp = Response()
    out = await packs_route.create_order(
        business_id=business.id,
        payload=OrderCreate(pack_id="pack_10", idempotency_key="click-abcdef12"),
        response=resp,
        db=db,  # type: ignore[arg-type]
        current_user=owner,  # type: ignore[arg-type]
    )
    assert out.order.id == existing.id
    assert resp.status_code == 200
    assert out.checkout is None
    assert not [o for o in db.added if isinstance(o, PackOrder)]


@pytest.mark.asyncio
async def test_idempotency_key_reused_for_other_pack_is_409() -> None:
    owner = _User()
    business = Business(id=uuid.uuid4(), owner_id=owner.id)
    existing = _order(user_id=owner.id)
    existing.business_id = business.id
    with pytest.raises(order_svc.OrderError) as exc:
        await order_svc.create_order(_Session(existing), business, owner, "pack_100", "click-abcdef12")
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_create_order_unknown_pack_is_404() -> None:
    owner = _User()
    business = Business(id=uuid.uuid4(), owner_id=owner.id)
    with pytest.raises(order_svc.OrderError) as exc:
        await order_svc.create_order(_Session(None), business, owner, "pack_7")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_create_order_concurrent_duplicate_key_is_409() -> None:
    owner = _User()
    business = Business(id=uuid.uuid4(), owner_id=owner.id)
    db = _Session(None, _pack(), None, 0, flush_error=_integrity())
    with pytest.raises(order_svc.OrderError) as exc:
        await order_svc.create_order(db, business, owner, "pack_10", "click-abcdef12")
    assert exc.value.status_code == 409
    assert db.rollbacks == 1


@pytest.mark.asyncio
async def test_create_order_inactive_pack_is_409() -> None:
    owner = _User()
    business = Business(id=uuid.uuid4(), owner_id=owner.id)
    retired = _pack()
    retired.active = False
    db = _Session(retired)
    with pytest.raises(order_svc.OrderError) as exc:
        await order_svc.create_order(db, business, owner, "pack_10")
    assert exc.value.status_code == 409
    assert exc.value.detail["pack_id"] == "pack_10"
    assert not [o for o in db.added if isinstance(o, PackOrder)]


@pytest.mark.asyncio
async def test_pending_cap_blocks_fourth_open_order() -> None:
    owner = _User()
    business = Business(id=uuid.uuid4(), owner_id=owner.id)
    limit = settings.max_pending_orders_per_entity
    assert limit == 3
    db = _Session(_pack(), None, limit)  # pack, row lock, pending count = 3
    with pytest.raises(order_svc.OrderError) as exc:
        await order_svc.create_order(db, business, owner, "pack_10")
    assert exc.value.status_code == 409
    assert exc.value.detail["pending"] == limit and exc.value.detail["limit"] == limit
    assert not [o for o in db.added if isinstance(o, PackOrder)]


@pytest.mark.asyncio
async def test_pending_cap_allows_third_open_order() -> None:
    owner = _User()
    business = Business(id=uuid.uuid4(), owner_id=owner.id)
    db = _Session(_pack(), None, settings.max_pending_orders_per_entity - 1)
    order, _checkout, created = await order_svc.create_order(db, business, owner, "pack_10")
    assert created and order.status == "pending"


@pytest.mark.asyncio
async def test_idempotent_retry_is_not_blocked_by_pending_cap() -> None:
    # The idempotency lookup returns before the cap is counted, so retrying
    # the request that created the 3rd pending order still answers 200.
    owner = _User()
    business = Business(id=uuid.uuid4(), owner_id=owner.id)
    existing = _order(user_id=owner.id)
    existing.business_id = business.id
    db = _Session(existing)  # nothing else queued: no pack lookup, no count
    order, checkout, created = await order_svc.create_order(db, business, owner, "pack_10", "click-abcdef12")
    assert order is existing and created is False and checkout is None


@pytest.mark.asyncio
async def test_create_order_is_rate_limited_per_user(no_ratelimit: list) -> None:
    from app.api.routes.packs import OrderCreate

    owner = _User()
    business = Business(id=uuid.uuid4(), owner_id=owner.id)
    db = _Session(business, _pack(), None, 0, (0, 0), 0)
    await packs_route.create_order(
        business_id=business.id,
        payload=OrderCreate(pack_id="pack_10"),
        response=Response(),
        db=db,  # type: ignore[arg-type]
        current_user=owner,  # type: ignore[arg-type]
    )
    ((key, kwargs),) = no_ratelimit
    assert key == f"ratelimit:pack_orders:user:{owner.id}"
    assert kwargs["limit"] == settings.rate_limit_pack_orders
    assert kwargs["window_seconds"] == settings.rate_limit_pack_orders_window_seconds
    # Fails open: the per-entity pending cap is the hard bound.
    assert kwargs["fail_open"] is True


@pytest.mark.asyncio
async def test_rate_limited_order_is_429_before_any_db_write(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.routes.packs import OrderCreate

    async def _blocked(key, **kwargs):
        raise HTTPException(status_code=429, detail="Rate limit exceeded")

    monkeypatch.setattr(packs_route.ratelimit, "enforce", _blocked)
    owner = _User()
    business = Business(id=uuid.uuid4(), owner_id=owner.id)
    db = _Session(business)
    with pytest.raises(HTTPException) as exc:
        await packs_route.create_order(
            business_id=business.id,
            payload=OrderCreate(pack_id="pack_10"),
            response=Response(),
            db=db,  # type: ignore[arg-type]
            current_user=owner,  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 429
    assert db.added == [] and db.commits == 0


# ── Pay ──────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_mark_paid_writes_exactly_one_grant() -> None:
    order = _order()
    db = _Session(order)
    out = await order_svc.mark_order_paid(db, order.id, granted_by="admin@example.test")
    assert out.status == "paid" and out.paid_at is not None
    (grant,) = db.ledger()
    assert grant.granted_blocks == 10
    assert grant.source == "pack_10"
    assert grant.order_id == order.id
    assert grant.business_id == order.business_id
    assert grant.granted_by == "admin@example.test"


@pytest.mark.asyncio
async def test_double_pay_is_rejected_without_second_grant() -> None:
    order = _order(status="paid")
    db = _Session(order)
    with pytest.raises(order_svc.OrderError) as exc:
        await order_svc.mark_order_paid(db, order.id, granted_by="a@example.test")
    assert exc.value.status_code == 409
    assert db.ledger() == []


@pytest.mark.asyncio
async def test_pay_race_caught_by_unique_index_is_409() -> None:
    # Both transactions saw 'pending'; the DB index rejects the second grant.
    order = _order()
    db = _Session(order, flush_error=_integrity())
    with pytest.raises(order_svc.OrderError) as exc:
        await order_svc.mark_order_paid(db, order.id, granted_by="a@example.test")
    assert exc.value.status_code == 409
    assert db.rollbacks == 1


@pytest.mark.parametrize("status", ["cancelled", "failed", "refunded"])
@pytest.mark.asyncio
async def test_only_pending_can_be_paid(status: str) -> None:
    db = _Session(_order(status=status))
    with pytest.raises(order_svc.OrderError) as exc:
        await order_svc.mark_order_paid(db, uuid.uuid4(), granted_by="a@example.test")
    assert exc.value.status_code == 409
    assert db.ledger() == []


@pytest.mark.asyncio
async def test_pay_unknown_order_is_404() -> None:
    with pytest.raises(order_svc.OrderError) as exc:
        await order_svc.mark_order_paid(_Session(None), uuid.uuid4(), granted_by="a@example.test")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_admin_mark_paid_route_audits_and_commits_once() -> None:
    admin = _User(role="admin")
    order = _order()
    # locked order, then allowance (sums, usage) for the response.
    db = _Session(order, (10, 0), 10)
    out = await packs_route.admin_mark_paid(
        order_id=order.id, admin=admin, db=db  # type: ignore[arg-type]
    )
    (audit,) = [o for o in db.added if isinstance(o, AdminAuditLog)]
    assert audit.action == "orders.mark_paid"
    assert audit.target_id == str(order.id)
    assert len(db.ledger()) == 1
    assert db.commits == 1  # status + ledger + audit in one commit
    assert out["allowance"].total == settings.included_block_allowance + 10


@pytest.mark.asyncio
async def test_admin_mark_paid_twice_route_is_409() -> None:
    admin = _User(role="admin")
    with pytest.raises(HTTPException) as exc:
        await packs_route.admin_mark_paid(
            order_id=uuid.uuid4(), admin=admin, db=_Session(_order(status="paid"))  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 409


# ── Refund ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_refund_writes_one_compensating_row() -> None:
    order = _order(status="paid", blocks=10)
    # locked order, block_usage=5, block_allowance grants sum=10 (→ 20 total)
    db = _Session(order, 5, 10)
    out = await order_svc.refund_order(db, order.id, granted_by="a@example.test")
    assert out.status == "refunded" and out.refunded_at is not None
    (row,) = db.ledger()
    assert row.granted_blocks == -10
    assert row.source == "refund"
    assert row.order_id == order.id


@pytest.mark.asyncio
async def test_refund_below_used_is_rejected() -> None:
    order = _order(status="paid", blocks=10)
    used = settings.included_block_allowance + 4  # uses 4 of the pack's 10
    db = _Session(order, used, 10)
    with pytest.raises(order_svc.OrderError) as exc:
        await order_svc.refund_order(db, order.id, granted_by="a@example.test")
    assert exc.value.status_code == 409
    assert exc.value.detail["blocks_to_remove"] == 4
    assert exc.value.detail["total_after"] == settings.included_block_allowance
    assert db.ledger() == []
    assert order.status == "paid"


@pytest.mark.asyncio
async def test_refund_exactly_at_used_is_allowed() -> None:
    order = _order(status="paid", blocks=10)
    db = _Session(order, settings.included_block_allowance, 10)
    out = await order_svc.refund_order(db, order.id, granted_by="a@example.test")
    assert out.status == "refunded"


@pytest.mark.parametrize("status", ["pending", "cancelled", "failed", "refunded"])
@pytest.mark.asyncio
async def test_only_paid_can_be_refunded(status: str) -> None:
    db = _Session(_order(status=status))
    with pytest.raises(order_svc.OrderError) as exc:
        await order_svc.refund_order(db, uuid.uuid4(), granted_by="a@example.test")
    assert exc.value.status_code == 409
    assert db.ledger() == []


@pytest.mark.asyncio
async def test_refund_twice_caught_by_unique_index_is_409() -> None:
    order = _order(status="paid")
    db = _Session(order, 0, 10, flush_error=_integrity())
    with pytest.raises(order_svc.OrderError) as exc:
        await order_svc.refund_order(db, order.id, granted_by="a@example.test")
    assert exc.value.status_code == 409


# ── Cancel ───────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_owner_cancels_own_pending_order_without_ledger_write() -> None:
    owner = _User()
    order = _order(user_id=owner.id)
    db = _Session(order)
    out = await packs_route.cancel_my_order(order_id=order.id, db=db, current_user=owner)  # type: ignore[arg-type]
    assert out.status == "cancelled"
    assert db.ledger() == []


@pytest.mark.asyncio
async def test_cannot_cancel_someone_elses_order() -> None:
    with pytest.raises(HTTPException) as exc:
        await packs_route.cancel_my_order(
            order_id=uuid.uuid4(), db=_Session(_order()), current_user=_User()  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_cannot_cancel_paid_order() -> None:
    owner = _User()
    with pytest.raises(HTTPException) as exc:
        await packs_route.cancel_my_order(
            order_id=uuid.uuid4(), db=_Session(_order(status="paid", user_id=owner.id)), current_user=owner  # type: ignore[arg-type]
        )
    assert exc.value.status_code == 409


# ── Provider ─────────────────────────────────────────────────────────────────


def test_default_provider_is_manual_and_unknown_is_rejected() -> None:
    assert payments.get_provider().name == "manual"
    with pytest.raises(ProviderNotSupported):
        payments.get_provider("stripe")


@pytest.mark.asyncio
async def test_manual_provider_has_no_webhooks() -> None:
    with pytest.raises(ProviderNotSupported):
        await payments.get_provider().handle_webhook({}, b"{}")


def test_admin_grant_route_cannot_write_refund_rows() -> None:
    assert "refund" not in GRANT_SOURCES


# ── Migration 019 ────────────────────────────────────────────────────────────


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, VERSIONS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_migration_chain_is_linear_and_019_follows_018() -> None:
    files = sorted(p.stem for p in VERSIONS.glob("[0-9][0-9][0-9]_*.py"))
    mods = [_load(f) for f in files]
    for prev, cur in zip(mods, mods[1:]):
        assert cur.down_revision == prev.revision, f"{cur.revision} must revise {prev.revision}"
    m019 = _load("019_block_packs")
    assert (m019.revision, m019.down_revision) == ("019", "018")


def test_migration_019_seeds_owner_prices_and_guards_double_grant() -> None:
    src = (VERSIONS / "019_block_packs.py").read_text()
    for pack_id, blocks, cents in (("pack_10", 10, 700), ("pack_100", 100, 4900), ("pack_1000", 1000, 14900)):
        assert f'"id": "{pack_id}", "blocks": {blocks}, "price_cents": {cents}' in src
    assert "ON block_entitlements (order_id, (granted_blocks > 0))" in src
    assert "WHERE order_id IS NOT NULL" in src
    # Reversible: downgrade drops everything upgrade created.
    for stmt in (
        "DROP INDEX IF EXISTS uq_block_entitlements_order_direction",
        'drop_column("block_entitlements", "order_id")',
        'drop_table("pack_orders")',
        'drop_table("block_packs")',
    ):
        assert stmt in src
    m019 = _load("019_block_packs")
    assert m019.ORDER_STATUSES == ("pending", "paid", "failed", "cancelled", "refunded")
