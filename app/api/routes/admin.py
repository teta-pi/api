"""Back Office admin API (A2). Every endpoint requires admin/support role
and records an entry in the append-only admin_audit_log."""

import asyncio
import hashlib
import json
import secrets
import uuid
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.api.routes.blocks import block_allowance, block_usage
from app.core.config import settings
from app.core.database import get_db
from app.models.audit_log import AdminAuditLog
from app.models.block_entitlement import GRANT_SOURCES, BlockEntitlement
from app.models.business import Business, normalize_entity_type
from app.models.claim import Claim
from app.models.user import User
from app.models.verification_event import VerificationEvent
from app.services import media_files
from app.services.analytics import get_goatcounter_stats
from app.api.routes.businesses import _slugify

router = APIRouter(prefix="/admin", tags=["admin"])


async def _audit(
    db: AsyncSession,
    actor: User,
    action: str,
    target_type: str | None = None,
    target_id: str | None = None,
    detail: dict | None = None,
) -> None:
    db.add(
        AdminAuditLog(
            actor_id=actor.id,
            actor_email=actor.email,
            action=action,
            target_type=target_type,
            target_id=target_id,
            detail=detail,
        )
    )
    await db.commit()


# ── Stats ─────────────────────────────────────────────────────────────────────


@router.get("/stats")
async def admin_stats(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    users_total = (await db.execute(select(func.count(User.id)))).scalar_one()
    users_today = (
        await db.execute(
            select(func.count(User.id)).where(User.created_at > func.now() - text("interval '1 day'"))
        )
    ).scalar_one()
    users_week = (
        await db.execute(
            select(func.count(User.id)).where(User.created_at > func.now() - text("interval '7 days'"))
        )
    ).scalar_one()

    claims_total = (await db.execute(select(func.count(Claim.id)))).scalar_one()
    claims_pay_ready = (
        await db.execute(select(func.count(Claim.id)).where(Claim.ready_to_pay.is_(True)))
    ).scalar_one()

    entities_total = (await db.execute(select(func.count(Business.id)))).scalar_one()
    entities_by_level_rows = (
        await db.execute(
            select(Business.verification_level, func.count(Business.id)).group_by(
                Business.verification_level
            )
        )
    ).all()

    events_total = (await db.execute(select(func.count(VerificationEvent.id)))).scalar_one()

    await _audit(db, admin, "stats.view")
    return {
        "users": {"total": users_total, "today": users_today, "week": users_week},
        "claims": {
            "total": claims_total,
            "pay_ready": claims_pay_ready,
            "pay_ready_pct": round(100.0 * claims_pay_ready / claims_total, 1) if claims_total else 0.0,
        },
        "entities": {
            "total": entities_total,
            "by_level": {level: count for level, count in entities_by_level_rows},
        },
        "verification_events": events_total,
    }


# ── Site analytics (GoatCounter bridge) ───────────────────────────────────────


@router.get("/analytics")
async def analytics(
    days: int = Query(default=14, ge=1, le=90),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Real visitor traffic from the self-hosted GoatCounter instance
    (stats.tetapi.dev). Read-only — see docs/analytics.md."""
    stats = await get_goatcounter_stats(days)
    await _audit(db, admin, "analytics.view")
    return stats


# ── Product metrics (growth, funnel — distinct from site traffic above) ───────


@router.get("/product-metrics")
async def product_metrics(
    days: int = Query(default=30, ge=1, le=180),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Product-level metrics the /stats snapshot and GoatCounter traffic bridge
    don't cover: growth trends, entity_type mix, and the claim → verified
    funnel. Pure read-only aggregation over businesses/claims/verification_events
    — see docs/analytics.md."""
    entity_growth_rows = (
        await db.execute(
            text(
                """
                select date_trunc('day', created_at) as day, count(*) as total
                from businesses
                where created_at > now() - (interval '1 day' * :days)
                group by day order by day asc
                """
            ),
            {"days": days},
        )
    ).all()

    events_daily_rows = (
        await db.execute(
            text(
                """
                select date_trunc('day', created_at) as day, count(*) as total
                from verification_events
                where created_at > now() - (interval '1 day' * :days)
                group by day order by day asc
                """
            ),
            {"days": days},
        )
    ).all()

    entities_by_type_rows = (
        await db.execute(select(Business.entity_type, func.count(Business.id)).group_by(Business.entity_type))
    ).all()

    # Claim → verified funnel: waitlist claim → signed-up user (matched by
    # email) → user created an entity → that entity got verified.
    claims_total = (await db.execute(select(func.count(Claim.id)))).scalar_one()
    signed_up = (
        await db.execute(
            select(func.count(func.distinct(Claim.id))).select_from(Claim).join(User, User.email == Claim.email)
        )
    ).scalar_one()
    with_entity = (
        await db.execute(
            select(func.count(func.distinct(Claim.id)))
            .select_from(Claim)
            .join(User, User.email == Claim.email)
            .join(Business, Business.owner_id == User.id)
        )
    ).scalar_one()
    verified = (
        await db.execute(
            select(func.count(func.distinct(Claim.id)))
            .select_from(Claim)
            .join(User, User.email == Claim.email)
            .join(Business, Business.owner_id == User.id)
            .where(Business.verification_level != "none")
        )
    ).scalar_one()

    await _audit(db, admin, "product_metrics.view", detail={"days": days})
    return {
        "entity_growth": [{"day": r.day.date().isoformat(), "total": r.total} for r in entity_growth_rows],
        "verification_events_daily": [
            {"day": r.day.date().isoformat(), "total": r.total} for r in events_daily_rows
        ],
        "entities_by_type": {t: c for t, c in entities_by_type_rows},
        "funnel": {
            "claims": claims_total,
            "signed_up": signed_up,
            "created_entity": with_entity,
            "verified": verified,
        },
        "registry_search_health": {
            "available": False,
            "note": "No request logging exists for registry_search.py / the registry verifiers — "
            "add logging (e.g. an endpoint_probes-style table) before this can be built.",
        },
    }


# ── Service health (Owner Dashboard health row, roadmap 8.2) ──────────────────


async def _ping(url: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url)
        return {"ok": resp.status_code < 400, "status_code": resp.status_code}
    except httpx.HTTPError:
        return {"ok": False, "status_code": None}


@router.get("/health-check")
async def health_check(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Liveness for api.tetapi.dev, mcp.tetapi.dev, stats.tetapi.dev. Pinged
    server-side (not from the browser) because mcp.tetapi.dev's /health
    handler sends no CORS headers — a direct browser fetch would read as
    'down' even when the process is healthy. This endpoint responding at all
    proves the API itself is up."""
    mcp_result, stats_result = await asyncio.gather(
        _ping("https://mcp.tetapi.dev/health"),
        _ping("https://stats.tetapi.dev/"),
    )

    await _audit(db, admin, "health_check.view")
    return {
        "checked_at": datetime.utcnow().isoformat(),
        "api": {"ok": True, "status_code": 200},
        "mcp": mcp_result,
        "stats": stats_result,
    }


# ── Users ─────────────────────────────────────────────────────────────────────


class AdminUserRow(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str | None
    auth_provider: str
    role: str
    is_active: bool
    is_agent: bool
    created_at: datetime
    entities_count: int


@router.get("/users")
async def list_users(
    q: str | None = Query(default=None, max_length=200),
    role: str | None = Query(default=None),
    active: bool | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    stmt = select(User, func.count(Business.id).label("entities_count")).outerjoin(
        Business, Business.owner_id == User.id
    ).group_by(User.id)

    count_stmt = select(func.count(User.id))
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where((User.email.ilike(pattern)) | (User.full_name.ilike(pattern)))
        count_stmt = count_stmt.where((User.email.ilike(pattern)) | (User.full_name.ilike(pattern)))
    if role:
        stmt = stmt.where(User.role == role)
        count_stmt = count_stmt.where(User.role == role)
    if active is not None:
        stmt = stmt.where(User.is_active == active)
        count_stmt = count_stmt.where(User.is_active == active)

    total = (await db.execute(count_stmt)).scalar_one()
    rows = (
        await db.execute(stmt.order_by(User.created_at.desc()).limit(limit).offset(offset))
    ).all()

    await _audit(db, admin, "users.list", detail={"q": q, "role": role, "offset": offset})
    return {
        "total": total,
        "results": [
            AdminUserRow(
                id=u.id,
                email=u.email,
                full_name=u.full_name,
                auth_provider=u.auth_provider,
                role=u.role,
                is_active=u.is_active,
                is_agent=u.is_agent,
                created_at=u.created_at,
                entities_count=ec,
            )
            for u, ec in rows
        ],
    }


@router.get("/users/{user_id}")
async def get_user_detail(
    user_id: uuid.UUID,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    entities = (
        await db.execute(select(Business).where(Business.owner_id == user_id))
    ).scalars().all()
    entity_ids = [e.id for e in entities]
    events = []
    if entity_ids:
        events = (
            await db.execute(
                select(VerificationEvent)
                .where(VerificationEvent.entity_id.in_(entity_ids))
                .order_by(VerificationEvent.created_at.desc())
                .limit(50)
            )
        ).scalars().all()

    await _audit(db, admin, "users.view", target_type="user", target_id=str(user_id))
    return {
        "user": {
            "id": str(user.id),
            "email": user.email,
            "full_name": user.full_name,
            "auth_provider": user.auth_provider,
            "role": user.role,
            "is_active": user.is_active,
            "is_agent": user.is_agent,
            "created_at": user.created_at,
            "updated_at": user.updated_at,
        },
        "entities": [
            {
                "id": str(e.id),
                "name": e.name,
                "slug": e.slug,
                "entity_type": e.entity_type,
                "verification_level": e.verification_level,
                "registry_status": e.registry_status,
                "registry_id": e.registry_id,
                "country": e.country,
                "is_published": e.is_published,
                "is_public": e.is_public,
                "created_at": e.created_at,
            }
            for e in entities
        ],
        "verification_events": [
            {
                "id": str(ev.id),
                "entity_id": str(ev.entity_id),
                "event_type": ev.event_type,
                "level": ev.level,
                "source": ev.source,
                "ots_status": ev.ots_status,
                "btc_block": ev.btc_block,
                "created_at": ev.created_at,
            }
            for ev in events
        ],
    }


# ── Claims ────────────────────────────────────────────────────────────────────

# Outreach status set for the /admin Claims tab (roadmap 11.2). Distinct from
# the legacy `ready_to_pay` field (retired by 3.5 for new claims).
CLAIM_OPS_STATUSES = {"contacted", "converted", "rejected"}


def _claim_row(c: Claim) -> dict:
    return {
        "id": str(c.id),
        "position": c.position,
        "email": c.email,
        "entity_type": c.entity_type,
        "ready_to_pay": c.ready_to_pay,
        "ops_status": c.ops_status,
        "ops_status_updated_at": c.ops_status_updated_at,
        "source": c.source,
        "created_at": c.created_at,
    }


@router.get("/claims")
async def list_claims(
    ready_to_pay: bool | None = Query(default=None),
    ops_status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    stmt = select(Claim)
    count_stmt = select(func.count(Claim.id))
    if ready_to_pay is not None:
        stmt = stmt.where(Claim.ready_to_pay == ready_to_pay)
        count_stmt = count_stmt.where(Claim.ready_to_pay == ready_to_pay)
    if ops_status is not None:
        stmt = stmt.where(Claim.ops_status == ops_status)
        count_stmt = count_stmt.where(Claim.ops_status == ops_status)

    total = (await db.execute(count_stmt)).scalar_one()
    claims = (
        await db.execute(stmt.order_by(Claim.position.asc()).limit(limit).offset(offset))
    ).scalars().all()

    await _audit(db, admin, "claims.list", detail={"offset": offset})
    return {
        "total": total,
        "results": [_claim_row(c) for c in claims],
    }


class ClaimStatusUpdate(BaseModel):
    ops_status: str


@router.patch("/claims/{claim_id}")
async def update_claim_status(
    claim_id: uuid.UUID,
    body: ClaimStatusUpdate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Mark a waitlist claim's outreach status (contacted/converted/rejected)."""
    if body.ops_status not in CLAIM_OPS_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"ops_status must be one of {sorted(CLAIM_OPS_STATUSES)}",
        )

    claim = (await db.execute(select(Claim).where(Claim.id == claim_id))).scalar_one_or_none()
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")

    previous_status = claim.ops_status
    claim.ops_status = body.ops_status
    claim.ops_status_updated_at = datetime.utcnow()
    await db.commit()

    await _audit(
        db, admin, "claims.status_update", target_type="claim", target_id=str(claim_id),
        detail={"from": previous_status, "to": body.ops_status},
    )
    return _claim_row(claim)


@router.get("/claims/export")
async def export_claims(
    ops_status: str | None = Query(default=None),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """CSV export of the waitlist for outreach tooling outside the admin UI."""
    import csv
    import io

    from fastapi.responses import StreamingResponse

    stmt = select(Claim).order_by(Claim.position.asc())
    if ops_status is not None:
        stmt = stmt.where(Claim.ops_status == ops_status)
    claims = (await db.execute(stmt)).scalars().all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["position", "email", "entity_type", "ops_status", "ops_status_updated_at", "created_at"])
    for c in claims:
        writer.writerow([
            c.position, c.email, c.entity_type, c.ops_status or "",
            c.ops_status_updated_at.isoformat() if c.ops_status_updated_at else "",
            c.created_at.isoformat(),
        ])

    await _audit(db, admin, "claims.export", detail={"ops_status": ops_status, "count": len(claims)})
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=claims_export.csv"},
    )


# ── Entities ──────────────────────────────────────────────────────────────────


@router.get("/entities")
async def list_entities(
    q: str | None = Query(default=None, max_length=200),
    verification_level: str | None = Query(default=None),
    entity_type: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    stmt = select(Business, User.email).join(User, User.id == Business.owner_id)
    count_stmt = select(func.count(Business.id))
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(Business.name.ilike(pattern))
        count_stmt = count_stmt.where(Business.name.ilike(pattern))
    if verification_level:
        stmt = stmt.where(Business.verification_level == verification_level)
        count_stmt = count_stmt.where(Business.verification_level == verification_level)
    if entity_type:
        stmt = stmt.where(Business.entity_type == entity_type)
        count_stmt = count_stmt.where(Business.entity_type == entity_type)

    total = (await db.execute(count_stmt)).scalar_one()
    rows = (
        await db.execute(stmt.order_by(Business.created_at.desc()).limit(limit).offset(offset))
    ).all()

    await _audit(db, admin, "entities.list", detail={"q": q, "offset": offset})
    return {
        "total": total,
        "results": [
            {
                "id": str(e.id),
                "name": e.name,
                "slug": e.slug,
                "entity_type": e.entity_type,
                "segment": e.segment,
                "verification_level": e.verification_level,
                "registry_status": e.registry_status,
                "registry_id": e.registry_id,
                "country": e.country,
                "owner_email": owner_email,
                "is_published": e.is_published,
                "is_public": e.is_public,
                "t_score": e.t_score,
                "p_score": e.p_score,
                "created_at": e.created_at,
            }
            for e, owner_email in rows
        ],
    }


# ── Bulk pre-verification import (roadmap 1.11) ────────────────────────────────
#
# GTM Phase 2 hard blocker (docs/gtm.md): scripts/gtm/outreach_queue.py (infra
# repo) refuses to approve any outreach item until profile_url/opt_out_url/
# badge_url stop being placeholders. This endpoint turns public metadata (the
# same top-500 dataset scripts/gtm/pull_top500.py already pulls — GitHub org,
# domain, npm package) into real, live-linkable Business rows.
#
# These rows are deliberately NOT a normal entity creation: they're owned by
# a system account, flagged `claim_status="pre_verified_unclaimed"` (both in
# the DB and on the public /e/[slug] payload — see
# routes/businesses.py::public_profile_by_slug), and verification_level stays
# "none"/L0 — pre-verified means "we know this exists from public data", not
# a verification-chain result (docs/verification-rework.md). A real owner
# later proves it via routes/businesses.py's /claim/domain/start+check.

BULK_IMPORT_OWNER_EMAIL = "bulk-import@tetapi.dev"


class BulkPreverifyItem(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    entity_type: str = "mcp_server"
    country: str | None = None
    description: str | None = None
    domain: str | None = None

    @field_validator("entity_type")
    @classmethod
    def _entity_type(cls, v: str) -> str:
        return normalize_entity_type(v)  # 1.40 (6.8 QA 13)
    github_org: str | None = None
    npm_package: str | None = None


class BulkPreverifyRequest(BaseModel):
    items: list[BulkPreverifyItem] = Field(min_length=1, max_length=200)


async def _get_or_create_bulk_import_owner(db: AsyncSession) -> User:
    """System account that owns pre-verified-unclaimed rows until a real
    owner claims them (keeps `businesses.owner_id NOT NULL` intact — no
    schema change needed — and keeps admin-side owner-joined listings
    working instead of silently excluding these rows)."""
    owner = (
        await db.execute(select(User).where(User.email == BULK_IMPORT_OWNER_EMAIL))
    ).scalar_one_or_none()
    if owner:
        return owner
    owner = User(
        email=BULK_IMPORT_OWNER_EMAIL,
        auth_provider="system",
        role="user",
        is_active=True,
    )
    db.add(owner)
    await db.flush()
    # server-default columns (created_at/updated_at) are expired after flush;
    # reload so later attribute access in async code can't MissingGreenlet (1.43 class)
    await db.refresh(owner)
    return owner


@router.post("/entities/bulk-preverify")
async def bulk_preverify_entities(
    body: BulkPreverifyRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Bulk-create pre-verified, unclaimed entity profiles from public
    metadata. Each item needs at least one public anchor (domain, github_org,
    or npm_package) — this must never become a way to register an entity
    from a bare name alone."""
    owner = await _get_or_create_bulk_import_owner(db)

    created, skipped = [], []
    for item in body.items:
        if not (item.domain or item.github_org or item.npm_package):
            skipped.append({"name": item.name, "reason": "no public anchor (domain/github_org/npm_package)"})
            continue

        slug = _slugify(item.name)
        existing = (await db.execute(select(Business).where(Business.slug == slug))).scalar_one_or_none()
        if existing:
            skipped.append({
                "name": item.name, "reason": "slug already exists",
                "business_id": str(existing.id), "claim_status": existing.claim_status,
            })
            continue

        opt_out_token = secrets.token_urlsafe(24)
        business = Business(
            owner_id=owner.id,
            name=item.name,
            slug=slug,
            description=item.description,
            country=item.country,
            entity_type=item.entity_type,
            registry_status="unverified",
            verification_level="none",
            claim_status="pre_verified_unclaimed",
            is_published=True,
            is_public=True,
            pre_verified_source={
                "domain": item.domain,
                "github_org": item.github_org,
                "npm_package": item.npm_package,
                "pulled_from": "top500_dataset",
                "imported_at": datetime.now(timezone.utc).isoformat(),
                "opt_out_token": opt_out_token,
            },
        )
        db.add(business)
        await db.flush()

        payload = {"business_id": str(business.id), "imported_at": business.pre_verified_source["imported_at"]}
        db.add(
            VerificationEvent(
                entity_id=business.id,
                event_type="pre_verified_imported",
                level=0,
                source="admin_bulk_import",
                payload_hash=hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).digest(),
            )
        )

        created.append({
            "business_id": str(business.id),
            "slug": business.slug,
            "profile_url": f"{settings.app_url}/e/{business.slug}",
            "opt_out_url": f"{settings.app_url}/e/{business.slug}/opt-out?token={opt_out_token}",
            "badge_url": f"{settings.api_url}/badge/{business.slug}",
        })

    await db.commit()
    await _audit(
        db, admin, "entities.bulk_preverify",
        detail={"requested": len(body.items), "created": len(created), "skipped": len(skipped)},
    )
    return {"created": created, "skipped": skipped}


# ── GDPR: export + anonymize (A3) ─────────────────────────────────────────────


@router.get("/users/{user_id}/export")
async def export_user(
    user_id: uuid.UUID,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """GDPR Art. 20 — full machine-readable export of everything we hold."""
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    entities = (
        await db.execute(select(Business).where(Business.owner_id == user_id))
    ).scalars().all()
    entity_ids = [e.id for e in entities]
    events = []
    if entity_ids:
        events = (
            await db.execute(
                select(VerificationEvent).where(VerificationEvent.entity_id.in_(entity_ids))
            )
        ).scalars().all()
    claims = (
        await db.execute(select(Claim).where(Claim.email == user.email))
    ).scalars().all()

    await _audit(db, admin, "users.export", target_type="user", target_id=str(user_id))
    return {
        "exported_at": datetime.utcnow().isoformat() + "Z",
        "user": {
            "id": str(user.id),
            "email": user.email,
            "full_name": user.full_name,
            "auth_provider": user.auth_provider,
            "role": user.role,
            "is_active": user.is_active,
            "created_at": user.created_at.isoformat(),
        },
        "entities": [
            {
                "id": str(e.id), "name": e.name, "slug": e.slug,
                "entity_type": e.entity_type, "verification_level": e.verification_level,
                "registry_id": e.registry_id, "registry_status": e.registry_status,
                "registry_data": e.registry_data, "country": e.country,
                "created_at": e.created_at.isoformat(),
            }
            for e in entities
        ],
        "verification_events": [
            {
                "id": str(ev.id), "entity_id": str(ev.entity_id),
                "event_type": ev.event_type, "level": ev.level, "source": ev.source,
                "ots_status": ev.ots_status, "btc_block": ev.btc_block,
                "created_at": ev.created_at.isoformat(),
            }
            for ev in events
        ],
        "claims": [
            {
                "position": c.position, "entity_type": c.entity_type,
                "ready_to_pay": c.ready_to_pay, "created_at": c.created_at.isoformat(),
            }
            for c in claims
        ],
    }


@router.post("/users/{user_id}/anonymize")
async def anonymize_user(
    user_id: uuid.UUID,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """GDPR Art. 17 — right to erasure. PII is wiped; verification_events
    stay (append-only, Bitcoin-anchored — documented in the privacy policy)."""
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.role == "admin":
        raise HTTPException(status_code=400, detail="Cannot anonymize an admin account")

    old_email = user.email
    old_avatar = user.avatar_url
    user.email = f"deleted-{user.id.hex[:12]}@anon.tetapi.dev"
    user.full_name = None
    user.avatar_url = None  # the face is PII too (1.35 / S-36)
    user.hashed_password = None
    user.api_key = None
    user.is_active = False

    # Wipe waitlist claims tied to that email
    claims = (await db.execute(select(Claim).where(Claim.email == old_email))).scalars().all()
    for c in claims:
        c.email = user.email
        c.source = None

    # Unpublish their entities
    entities = (
        await db.execute(select(Business).where(Business.owner_id == user_id))
    ).scalars().all()
    for e in entities:
        e.is_published = False
        e.is_public = False

    await db.commit()
    await media_files.unlink_unreferenced(db, [old_avatar])
    await _audit(
        db, admin, "users.anonymize", target_type="user", target_id=str(user_id),
        detail={"entities_unpublished": len(entities), "claims_wiped": len(claims)},
    )
    return {"status": "anonymized", "user_id": str(user_id)}


# ── Registry validation (A5) ──────────────────────────────────────────────────

# Common disposable-email domains flagged at review time
DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com",
    "temp-mail.org", "throwaway.email", "yopmail.com", "sharklasers.com",
    "getnada.com", "trashmail.com", "fakeinbox.com", "dispostable.com",
}


@router.get("/users/{user_id}/flags")
async def user_flags(
    user_id: uuid.UUID,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Automatic suspicion flags for a registration."""
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    flags: list[str] = []
    domain = user.email.rsplit("@", 1)[-1].lower()
    if domain in DISPOSABLE_DOMAINS:
        flags.append("disposable_email")

    entities = (
        await db.execute(select(Business).where(Business.owner_id == user_id))
    ).scalars().all()
    for e in entities:
        if e.registry_id:
            dup = (
                await db.execute(
                    select(func.count(Business.id)).where(
                        Business.registry_id == e.registry_id, Business.id != e.id
                    )
                )
            ).scalar_one()
            if dup:
                flags.append(f"duplicate_registry_id:{e.registry_id}")
        reg_country = (e.registry_data or {}).get("country")
        if reg_country and e.country and reg_country.upper() != e.country.upper():
            flags.append(f"country_mismatch:{e.slug}")

    return {"user_id": str(user_id), "flags": flags}


@router.post("/entities/{entity_id}/validate")
async def validate_entity(
    entity_id: uuid.UUID,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Re-check the entity against official registries; result is recorded
    as an append-only verification_event."""
    import hashlib
    import json

    from app.services.registry import verify_business_in_registry

    entity = (
        await db.execute(select(Business).where(Business.id == entity_id))
    ).scalar_one_or_none()
    if not entity:
        raise HTTPException(status_code=404, detail="Entity not found")

    results = await verify_business_in_registry(entity.name, entity.country)
    found = [r for r in results if r.found]

    status = "confirmed" if found else "not_found"
    payload = {
        "entity_id": str(entity_id),
        "checked_at": datetime.utcnow().isoformat(),
        "status": status,
        "matches": len(found),
    }

    if found:
        entity.registry_status = "verified"
        best = found[0]
        entity.registry_data = {
            **(entity.registry_data or {}),
            "revalidated_at": payload["checked_at"],
            "registry": getattr(best, "registry", None),
            "legal_name": getattr(best, "legal_name", None),
        }
    else:
        entity.registry_status = "not_found"

    db.add(
        VerificationEvent(
            entity_id=entity_id,
            event_type="reverified",
            level=1,
            source="official_registry",
            payload_hash=hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).digest(),
        )
    )
    # 1.38: registry_status moved — store the canonical level with it.
    from app.services.trust_level import recompute_level_by_id

    await recompute_level_by_id(db, entity_id)
    await db.commit()
    await _audit(
        db, admin, "entities.validate", target_type="entity", target_id=str(entity_id),
        detail=payload,
    )
    return payload


# ── Audit log (read-only view for admins) ─────────────────────────────────────


@router.get("/audit-log")
async def list_audit_log(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    total = (await db.execute(select(func.count(AdminAuditLog.id)))).scalar_one()
    rows = (
        await db.execute(
            select(AdminAuditLog).order_by(AdminAuditLog.created_at.desc()).limit(limit).offset(offset)
        )
    ).scalars().all()
    return {
        "total": total,
        "results": [
            {
                "id": str(r.id),
                "actor_email": r.actor_email,
                "action": r.action,
                "target_type": r.target_type,
                "target_id": r.target_id,
                "detail": r.detail,
                "created_at": r.created_at,
            }
            for r in rows
        ],
    }


# ── Devices (Pi CAM) — kill switch (1.25) ─────────────────────────────────────


@router.delete("/devices/{device_id}")
async def admin_revoke_device(
    device_id: uuid.UUID,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Support kill switch for a paired Pi CAM whose owner can't reach the
    self-serve paths (lost phone *and* lost account access). Same effect as
    the owner's `DELETE /devices/{id}` — key erased, `revoked_at` stamped,
    `device_revoked` verification_event (source 'admin') — plus the
    mandatory admin_audit_log entry. Idempotent."""
    from app.api.routes.media import _revoke_device
    from app.models.device import Device

    device = (
        await db.execute(select(Device).where(Device.id == device_id))
    ).scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    did_revoke = _revoke_device(db, device, source="admin")
    await db.flush()
    await _audit(
        db, admin, "devices.revoke",
        target_type="device", target_id=str(device_id),
        detail={
            "business_id": str(device.business_id),
            "label": device.label,
            "already_revoked": not did_revoke,
            "revoked_at": device.revoked_at.isoformat() if device.revoked_at else None,
        },
    )
    return {
        "device_id": device.id,
        "revoked_at": device.revoked_at,
        "already_revoked": not did_revoke,
    }


# ── Block quota — admin grants (1.30) ──────────────────────────────────────────


class GrantBlocksRequest(BaseModel):
    granted_blocks: int = Field(gt=0)
    # 'included' | 'pack_10' | 'pack_100' | 'pack_1000' | 'admin' — see
    # app/models/block_entitlement.py. No Stripe here (session 1.31); this is
    # the manual/support path (comped packs, migration corrections).
    source: str = "admin"
    note: str | None = None


@router.post("/entities/{entity_id}/grant-blocks")
async def grant_blocks(
    entity_id: uuid.UUID,
    payload: GrantBlocksRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Grant extra block allowance to an entity. Writes an append-only
    block_entitlements row — never UPDATE/DELETE an existing grant; a
    correction is a new compensating row (negative-sum corrections aren't
    supported here, granted_blocks must be positive; zero out via a 0-sized
    grant with a note isn't meaningful either — see docs/database.md)."""
    if payload.source not in GRANT_SOURCES:
        raise HTTPException(status_code=422, detail=f"source must be one of {sorted(GRANT_SOURCES)}")

    entity = (
        await db.execute(select(Business).where(Business.id == entity_id))
    ).scalar_one_or_none()
    if not entity:
        raise HTTPException(status_code=404, detail="Entity not found")

    db.add(
        BlockEntitlement(
            business_id=entity_id,
            granted_blocks=payload.granted_blocks,
            source=payload.source,
            granted_by=admin.email,
            note=payload.note,
        )
    )
    await db.flush()
    await _audit(
        db, admin, "entities.grant_blocks", target_type="entity", target_id=str(entity_id),
        detail={"granted_blocks": payload.granted_blocks, "source": payload.source, "note": payload.note},
    )
    return {
        "business_id": entity_id,
        "granted_blocks": payload.granted_blocks,
        "source": payload.source,
        "blocks_used": await block_usage(db, entity_id),
        "blocks_allowance": await block_allowance(db, entity_id),
    }
