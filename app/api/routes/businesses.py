import hashlib
import json
import logging
import re
import secrets
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_optional_user
from app.api.routes.blocks import block_allowance, block_usage
from app.core.config import settings
from app.core.database import get_db, AsyncSessionLocal
from app.models.business import Business
from app.models.block import Block
from app.models.media import Media
from app.models.user import User
from app.models.verification_event import VerificationEvent
from app.services.bitcoin import ots_proof_url
from app.twira.provenance import current_btc_height
from app.schemas.business import (
    AgentBusinessProfile,
    BusinessCreate,
    BusinessOut,
    BusinessUpdate,
)
from app.services.registry import verify_business_in_registry
from app.services.verification import domain_ownership, email_control

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/businesses", tags=["businesses"])

# Independent, optional verification methods (docs/verification-rework.md §2).
# Each writes its own append-only verification_events row on success.
_METHOD_EVENT_TYPES = {"email_verified", "domain_verified"}


class EmailVerifyStartRequest(BaseModel):
    email: EmailStr


class EmailVerifyConfirmRequest(BaseModel):
    email: EmailStr
    code: str


class DomainVerifyRequest(BaseModel):
    domain: str


class LegalEntityLinkRequest(BaseModel):
    legal_entity_id: uuid.UUID


def _event_payload_hash(payload: dict) -> bytes:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).digest()


async def _get_owned_business(
    db: AsyncSession, business_id: uuid.UUID, current_user: User
) -> Business:
    # blocks/media eager-loaded so callers can pass this straight into
    # _compute_verification_level (its docstring requires them pre-loaded —
    # async SQLAlchemy can't lazy-load outside an awaited context).
    result = await db.execute(
        select(Business)
        .where(Business.id == business_id)
        .options(selectinload(Business.blocks).selectinload(Block.media))
    )
    business = result.scalar_one_or_none()
    if not business:
        raise HTTPException(status_code=404, detail="Business not found")
    if business.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not your business")
    return business


async def _get_visible_business(
    db: AsyncSession, business_id: uuid.UUID, current_user: User | None
) -> tuple[Business, bool]:
    """Owner-or-public gate for the by-UUID reads (GET /{id}, /preview, /proof).

    S-17: an entity with is_public=false or is_published=false must not be
    readable by anyone except its owner — same rule S-8 applied to private
    blocks. Non-owners (including anonymous) get 404, not 403, so a guessed
    UUID never confirms that a private entity exists. Returns the entity plus
    whether the caller owns it, so callers can also hide private blocks.
    """
    result = await db.execute(
        select(Business)
        .where(Business.id == business_id)
        .options(selectinload(Business.blocks).selectinload(Block.media))
    )
    business = result.scalar_one_or_none()
    if not business:
        raise HTTPException(status_code=404, detail="Business not found")
    is_owner = current_user is not None and business.owner_id == current_user.id
    if not is_owner and not (business.is_public and business.is_published):
        raise HTTPException(status_code=404, detail="Business not found")
    return business, is_owner


def _slugify(name: str) -> str:
    slug = name.lower().strip()
    slug = re.sub(r"[^\w\s-]", "", slug)
    slug = re.sub(r"[\s_-]+", "-", slug)
    return slug[:80]


async def _compute_verification_level(db: AsyncSession, business: Business) -> str:
    """Derived, not stored: reflects whichever independent method (registry,
    email, domain) — or media provenance — currently holds for this entity.
    `business.blocks`/`.media` must already be loaded by the caller."""
    # Gated on the config flag, not just the stored column: real C2PA
    # verification isn't implemented yet (known-issues §6.8) — see
    # app/core/config.py::c2pa_verification_enabled.
    has_c2pa = settings.c2pa_verification_enabled and any(
        m.c2pa_verified
        for block in business.blocks
        for m in block.media
    )
    has_btc = any(
        m.bitcoin_confirmed
        for block in business.blocks
        for m in block.media
    )
    if has_c2pa and has_btc:
        return "full"
    if has_btc:
        return "partial"

    if business.registry_status == "verified":
        return "registry"

    result = await db.execute(
        select(VerificationEvent.event_type)
        .where(
            VerificationEvent.entity_id == business.id,
            VerificationEvent.event_type.in_(_METHOD_EVENT_TYPES),
        )
        .limit(1)
    )
    verified_via = result.scalar_one_or_none()
    if verified_via:
        return verified_via.removesuffix("_verified")  # "email" | "domain"

    return "none"


async def _run_registry_verification(business_id: str, name: str, country: str | None) -> None:
    """Run registry verification inline (no Celery needed)."""
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Business).where(Business.id == business_id))
        business = result.scalar_one_or_none()
        if not business:
            return
        try:
            matches = await verify_business_in_registry(name, country)
            if matches:
                best = matches[0]
                business.registry_status = "verified"
                business.registry_id = best.registration_number
                business.registry_data = {
                    "legal_name": best.legal_name,
                    "registry": best.registry,
                    "status": best.status,
                    "founded": best.founded,
                    "address": best.address,
                    "country": (best.raw or {}).get("country") or country or "",
                }
                business.verification_level = "registry"
            else:
                business.registry_status = "not_found"
        except Exception as e:
            logger.warning("Registry verification failed for %s: %s", business_id, e)
            business.registry_status = "not_found"
        await session.commit()


@router.post("", response_model=BusinessOut, status_code=status.HTTP_201_CREATED)
async def create_business(
    payload: BusinessCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Business:
    """Creation is decoupled from registry matching (docs/verification-rework.md
    §1): any name is creatable immediately, free, unverified (L0) — no
    registry call here. Registry match is now an explicit, optional
    verification method (POST /{business_id}/verify/registry)."""
    slug = _slugify(payload.name)
    existing_biz = (await db.execute(select(Business).where(Business.slug == slug))).scalar_one_or_none()
    if existing_biz:
        # Roadmap 1.11: don't silently create a duplicate next to a
        # bulk-imported pre-verified row for the same name — point the real
        # owner at the claim flow instead (reuses existing slug logic, no
        # new name-matching heuristics).
        if existing_biz.claim_status == "pre_verified_unclaimed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": "A pre-verified, unclaimed profile already exists for this name. "
                    "Claim it instead of creating a duplicate.",
                    "business_id": str(existing_biz.id),
                    "slug": existing_biz.slug,
                    "claim_url": f"/businesses/{existing_biz.id}/claim/domain/start",
                },
            )
        slug = f"{slug}-{uuid.uuid4().hex[:6]}"

    business = Business(
        owner_id=current_user.id,
        name=payload.name,
        slug=slug,
        description=payload.description,
        country=payload.country,
        entity_type=payload.entity_type,
        registry_status="unverified",
        verification_level="none",
        claim_status="self_registered",
        is_published=True,
        is_public=True,
    )
    db.add(business)
    await db.flush()
    await db.refresh(business)
    return business


@router.get("", response_model=list[BusinessOut])
async def list_businesses(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[BusinessOut]:
    """List businesses owned by the current user."""
    result = await db.execute(
        select(Business)
        .where(Business.owner_id == current_user.id)
        .options(selectinload(Business.blocks).selectinload(Block.media))
        .order_by(Business.created_at.desc())
    )
    businesses = list(result.scalars().all())
    # 1.8: compute for the response only — do not assign onto the tracked
    # ORM instance, or get_db's unconditional end-of-request commit turns
    # this read into a write (stale reads were the symptom; writing on every
    # GET was the actual bug). The stored column is kept current by the
    # write paths that can change it instead (see update_business above).
    out = []
    for b in businesses:
        item = BusinessOut.model_validate(b)
        item.verification_level = await _compute_verification_level(db, b)
        out.append(item)
    return out


@router.post("/{business_id}/publish", response_model=BusinessOut)
async def publish_business(
    business_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Business:
    """Publishing no longer requires registry verification (docs/verification-
    rework.md §1) — entities are already published at creation; this endpoint
    just re-publishes one that was manually unpublished."""
    business = await _get_owned_business(db, business_id, current_user)
    business.is_published = True
    business.is_public = True
    await db.flush()
    return business


@router.get("/{business_id}", response_model=BusinessOut)
async def get_business(
    business_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
) -> BusinessOut:
    business, is_owner = await _get_visible_business(db, business_id, current_user)

    # 1.8: same as list_businesses — compute for the response, don't assign
    # onto the tracked instance (that turns this GET into a DB write).
    out = BusinessOut.model_validate(business)
    out.verification_level = await _compute_verification_level(db, business)
    # 1.30: quota is owner-only — never leaked to a public/non-owner read of
    # this same endpoint (see test_block_quota.py for the absence check).
    if is_owner:
        out.blocks_used = await block_usage(db, business.id)
        out.blocks_allowance = await block_allowance(db, business.id)
    return out


@router.patch("/{business_id}", response_model=BusinessOut)
async def update_business(
    business_id: uuid.UUID,
    payload: BusinessUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Business:
    """Renaming no longer auto-triggers a registry check — registry match is
    an explicit, optional method now (POST /{business_id}/verify/registry)."""
    business = await _get_owned_business(db, business_id, current_user)

    updates = payload.model_dump(exclude_none=True)

    # A verified badge is a claim about a specific value (this name, this
    # endpoint) — changing the value invalidates it. Blind setattr below
    # used to leave both flags true after the value moved out from under
    # them (1.5 / 1.7, S-7 in docs/security.md). Compare before setattr
    # applies the new value.
    if "name" in updates and updates["name"] != business.name:
        business.registry_status = "unverified"
    if "agent_endpoint" in updates and updates["agent_endpoint"] != business.agent_endpoint:
        business.agent_endpoint_verified = False

    for field, value in updates.items():
        setattr(business, field, value)

    # 1.8: persist the derived level reactively on the write that can change
    # it, instead of relying on the next incidental GET to recompute it (the
    # old behavior also meant GET requests wrote to the DB — see get_business
    # below).
    business.verification_level = await _compute_verification_level(db, business)

    await db.flush()
    await db.refresh(business)
    return business


@router.post("/{business_id}/verify/registry")
async def start_registry_verification(
    business_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """Official Registry Match — one optional verification method (was
    automatic at creation; now explicit, owner-triggered)."""
    business = await _get_owned_business(db, business_id, current_user)
    background_tasks.add_task(
        _run_registry_verification, str(business.id), business.name, business.country
    )
    return {"message": "Registry verification started"}


@router.post("/{business_id}/verify/email/start")
async def start_email_verification_endpoint(
    business_id: uuid.UUID,
    payload: EmailVerifyStartRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """Business Email Control, step 1 — send a 6-digit code to an address on
    the brand's own domain."""
    await _get_owned_business(db, business_id, current_user)
    await email_control.start_email_verification(payload.email, background_tasks)
    return {"message": "Verification code sent — check the inbox."}


@router.post("/{business_id}/verify/email/confirm")
async def confirm_email_verification_endpoint(
    business_id: uuid.UUID,
    payload: EmailVerifyConfirmRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """Business Email Control, step 2 — verify the code and record the
    (append-only) verification event."""
    business = await _get_owned_business(db, business_id, current_user)
    ok = await email_control.confirm_email_verification(payload.email, payload.code)
    if not ok:
        raise HTTPException(status_code=400, detail="Invalid or expired code")

    db.add(
        VerificationEvent(
            entity_id=business.id,
            event_type="email_verified",
            level=1,
            source="business_email",
            payload_hash=_event_payload_hash({
                "email": payload.email,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }),
        )
    )
    # 1.8: this is one of the writes that can actually raise the level
    # (none -> email) — persist it here rather than waiting for a GET to.
    business.verification_level = await _compute_verification_level(db, business)
    await db.commit()
    return {"verified": True, "email": payload.email}


@router.post("/{business_id}/verify/domain/start")
async def start_domain_verification_endpoint(
    business_id: uuid.UUID,
    payload: DomainVerifyRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """Domain Ownership, step 1 — get a token + DNS TXT record / well-known
    file instructions (same mechanism as the WordPress plugin)."""
    await _get_owned_business(db, business_id, current_user)
    return await domain_ownership.start_domain_verification(str(business_id), payload.domain)


@router.post("/{business_id}/verify/domain/check")
async def check_domain_verification_endpoint(
    business_id: uuid.UUID,
    payload: DomainVerifyRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """Domain Ownership, step 2 — check the DNS TXT record or well-known file
    and record the (append-only) verification event on success.

    Deliberately NOT anchor-bound, unlike /claim/domain/check (S-22): here the
    caller already owns the entity, so there is no takeover — only possible
    trust-inflation (marking your entity "domain_verified" against an unrelated
    domain you hold). Binding it needs something to bind *to*: `businesses` has
    no declared-domain column, and the public payload only says
    `verification_level=domain` without saying which domain — so the real fix
    is "entity declares its domain + we disclose the verified one", a schema +
    payload task, not a check bolted on here. Multi-domain owners (example.com
    and example.de) are legitimate, so guessing an anchor would reject honest
    proofs. Tracked in docs/security.md S-22 as a conscious deferral."""
    business = await _get_owned_business(db, business_id, current_user)
    verified, method = await domain_ownership.check_domain_verification(
        str(business_id), payload.domain
    )
    if not verified:
        return {"verified": False}

    db.add(
        VerificationEvent(
            entity_id=business.id,
            event_type="domain_verified",
            level=1,
            source=method,
            payload_hash=_event_payload_hash({
                "domain": payload.domain,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }),
        )
    )
    # 1.8: same as email confirm above — persist the level here, it's a real
    # write that can raise it (none -> domain).
    business.verification_level = await _compute_verification_level(db, business)
    await db.commit()
    return {"verified": True, "domain": payload.domain, "method": method}


@router.post("/{business_id}/legal-entity")
async def link_legal_entity(
    business_id: uuid.UUID,
    payload: LegalEntityLinkRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """Link a brand to a verified legal entity (e.g. "Google" brand ->
    "Alphabet Inc." legal entity) instead of forcing a registry name-match.
    Publicly disclosed on the profile, not hidden (see public_profile_by_slug)."""
    business = await _get_owned_business(db, business_id, current_user)

    if payload.legal_entity_id == business.id:
        raise HTTPException(status_code=400, detail="An entity cannot link to itself")

    result = await db.execute(select(Business).where(Business.id == payload.legal_entity_id))
    legal_entity = result.scalar_one_or_none()
    if not legal_entity:
        raise HTTPException(status_code=404, detail="Legal entity not found")
    if legal_entity.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="You must own the legal entity too")
    if legal_entity.registry_status != "verified":
        raise HTTPException(status_code=400, detail="Legal entity must be registry-verified first")

    business.legal_entity_id = legal_entity.id
    await db.flush()
    return {"legal_entity_id": str(legal_entity.id), "legal_entity_name": legal_entity.name}


@router.delete("/{business_id}/legal-entity")
async def unlink_legal_entity(
    business_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    business = await _get_owned_business(db, business_id, current_user)
    business.legal_entity_id = None
    await db.flush()
    return {"legal_entity_id": None}


async def _get_claimable_business(db: AsyncSession, business_id: uuid.UUID) -> Business:
    """Unlike _get_owned_business: no owner check — the whole point of the
    claim flow is that the current owner is the system bulk-import account,
    not the real one. Gated instead on claim_status."""
    business = (
        await db.execute(select(Business).where(Business.id == business_id))
    ).scalar_one_or_none()
    if not business:
        raise HTTPException(status_code=404, detail="Business not found")
    if business.claim_status != "pre_verified_unclaimed":
        raise HTTPException(
            status_code=400,
            detail=f"Business is not pre-verified-unclaimed (claim_status={business.claim_status})",
        )
    return business


def _assert_claim_domain_matches_anchor(business: Business, domain: str) -> str:
    """S-22: a claim must prove control of the domain the entity is *anchored*
    to (the one bulk-import recorded from public data), not of whatever domain
    the caller happens to own — otherwise any signed-up user takes over any
    `pre_verified_unclaimed` profile by proving a throwaway domain of their
    own, and the `claim_status` gate buys us nothing.

    Exact match on the normalized host. A subdomain is deliberately NOT
    accepted in either direction: accepting `sub.anchor` would let any tenant
    of a shared host (`*.github.io`, `*.vercel.app`, a university's
    departments) claim the apex's entity, and accepting a parent would let
    that host's operator claim every tenant — and telling the two apart needs
    a public-suffix list we don't carry. `www.` and case/port/scheme noise is
    already folded by `normalize_domain`, so the honest owner isn't tripped by
    it. Returns the normalized anchor."""
    anchor = domain_ownership.anchor_domain(business.pre_verified_source)
    if not anchor:
        raise HTTPException(
            status_code=403,
            detail=(
                "This profile has no domain anchor — it was imported from a GitHub "
                "organisation or npm package only, so control of a domain proves "
                "nothing about it and it cannot be claimed this way. Contact "
                "hello@tetapi.dev to claim it."
            ),
        )
    if domain_ownership.normalize_domain(domain) != anchor:
        raise HTTPException(
            status_code=403,
            detail=(
                f"This profile is anchored to {anchor} — prove control of {anchor} "
                f"itself (not a subdomain, not another domain) to claim it. If the "
                f"anchor is wrong, contact hello@tetapi.dev."
            ),
        )
    return anchor


@router.post("/{business_id}/claim/domain/start")
async def start_claim_domain_verification(
    business_id: uuid.UUID,
    payload: DomainVerifyRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """Real-owner claim path for a pre-verified-unclaimed profile (roadmap
    1.11): prove domain ownership the same way a normal entity does
    (docs/verification-rework.md's Domain Ownership method), then transfer
    ownership on success (see /claim/domain/check). Deliberately reuses the
    existing domain_ownership service rather than inventing new merge logic —
    a real, cross-checkable ownership proof, not a name/metadata heuristic.

    The anchor match (S-22) is enforced here too, not only at /check: no point
    minting DNS instructions for a domain that can never complete the claim,
    and the caller gets the honest 403 before touching their DNS."""
    business = await _get_claimable_business(db, business_id)
    _assert_claim_domain_matches_anchor(business, payload.domain)
    return await domain_ownership.start_domain_verification(str(business_id), payload.domain)


@router.post("/{business_id}/claim/domain/check")
async def check_claim_domain_verification(
    business_id: uuid.UUID,
    payload: DomainVerifyRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """Transfers ownership on a successful proof — so the proven domain must be
    the entity's anchor, checked *before* the proof is even looked at (S-22)."""
    business = await _get_claimable_business(db, business_id)
    _assert_claim_domain_matches_anchor(business, payload.domain)
    verified, method = await domain_ownership.check_domain_verification(
        str(business_id), payload.domain
    )
    if not verified:
        return {"verified": False}

    business.owner_id = current_user.id
    business.claim_status = "claimed"
    db.add(
        VerificationEvent(
            entity_id=business.id,
            event_type="domain_verified",
            level=1,
            source=method,
            payload_hash=_event_payload_hash({
                "domain": payload.domain,
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }),
        )
    )
    db.add(
        VerificationEvent(
            entity_id=business.id,
            event_type="claimed",
            level=1,
            source=method,
            payload_hash=_event_payload_hash({
                "new_owner_id": str(current_user.id),
                "claimed_at": datetime.now(timezone.utc).isoformat(),
            }),
        )
    )
    business.verification_level = await _compute_verification_level(db, business)
    await db.commit()
    return {"verified": True, "domain": payload.domain, "method": method, "claim_status": business.claim_status}


@router.post("/{business_id}/opt-out")
async def opt_out_pre_verified(
    business_id: uuid.UUID,
    token: str,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """One-click, unauthenticated opt-out for a bulk-imported pre-verified
    profile (GTM Phase 2 guardrail, docs/gtm.md: "instant opt-out/removal,
    no form, no waiting"). Gated by the per-entity token minted at import
    time (see routes/admin.py::bulk_preverify_entities) rather than login,
    since the point is a real site owner who has never signed up can remove
    their own snapshot in one click. Unpublishes rather than deletes — keeps
    the audit trail, matches the append-only discipline used elsewhere."""
    business = (
        await db.execute(select(Business).where(Business.id == business_id))
    ).scalar_one_or_none()
    if not business:
        raise HTTPException(status_code=404, detail="Business not found")
    if business.claim_status != "pre_verified_unclaimed":
        raise HTTPException(status_code=400, detail="Not an opt-out-eligible profile")

    expected_token = (business.pre_verified_source or {}).get("opt_out_token")
    # 1.37b: constant-time compare (was `!=`).
    if not expected_token or not secrets.compare_digest(token.encode(), str(expected_token).encode()):
        raise HTTPException(status_code=403, detail="Invalid opt-out token")

    business.claim_status = "opted_out"
    business.is_published = False
    business.is_public = False
    db.add(
        VerificationEvent(
            entity_id=business.id,
            event_type="opted_out",
            level=0,
            source="opt_out_link",
            payload_hash=_event_payload_hash({"opted_out_at": datetime.now(timezone.utc).isoformat()}),
        )
    )
    await db.commit()
    return {"status": "opted_out"}


@router.get("/by-slug/{slug}/public")
async def public_profile_by_slug(
    slug: str,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Public entity page — only published & public entities, public blocks only."""
    result = await db.execute(
        select(Business)
        .where(Business.slug == slug, Business.is_published == True, Business.is_public == True)  # noqa: E712
        .options(selectinload(Business.blocks).selectinload(Block.media))
    )
    business = result.scalar_one_or_none()
    if not business:
        raise HTTPException(status_code=404, detail="Entity not found")

    trust_level = await _compute_verification_level(db, business)

    legal_entity = None
    if business.legal_entity_id:
        le = (
            await db.execute(select(Business).where(Business.id == business.legal_entity_id))
        ).scalar_one_or_none()
        if le:
            legal_entity = {
                "id": str(le.id),
                "name": le.name,
                "slug": le.slug,
                "registry_status": le.registry_status,
            }

    blocks = []
    for block in sorted(business.blocks, key=lambda b: b.order):
        if not block.is_public:
            continue
        media_list = [
            {
                "type": m.type,
                "media_url": m.storage_url,
                "content_hash": m.original_hash,
                # Gated on the flag, not just the stored column (known-issues
                # §6.8) — c2pa_verified never proved anything, see
                # app/core/config.py::c2pa_verification_enabled.
                "c2pa_verified": bool(m.c2pa_verified) and settings.c2pa_verification_enabled,
                "device_upload": block.title == "Pi CAM Captures",
                # 1.29 — real signal: the device's own ECDSA key signed this
                # file's content. Independent of the still-fake c2pa_verified.
                "device_signature_verified": m.device_signature_verified,
                "captured_at": m.captured_at.isoformat() if m.captured_at else None,
                "bitcoin_confirmed": m.bitcoin_confirmed,
                "bitcoin_block": m.bitcoin_block,
            }
            for m in block.media
        ]
        blocks.append({"title": block.title, "description": block.description, "media": media_list})

    rd = business.registry_data or {}
    return {
        # 3.24: the /e/[slug]/opt-out page (and any id-keyed follow-up like
        # /claim/domain/*) needs the entity id, and this is the only public
        # slug→entity lookup. Not a new exposure — /search already returns
        # `id` for every public entity, and this route is already gated on
        # is_published+is_public.
        "id": str(business.id),
        "name": business.name,
        "slug": business.slug,
        "entity_type": business.entity_type,
        "description": business.description,
        "country": business.country,
        "trust_level": trust_level,
        "registry": {
            "registry": rd.get("registry"),
            "status": business.registry_status,
            "registry_id": business.registry_id,
        },
        # Brand -> verified legal entity link, publicly disclosed, not hidden
        # (docs/verification-rework.md §3).
        "legal_entity": legal_entity,
        "agent_endpoint": business.agent_endpoint,
        "agent_endpoint_verified": business.agent_endpoint_verified,
        # Roadmap 1.11 — explicit, can't-miss-it flag so a visiting agent or
        # human never mistakes a bulk-imported public-data snapshot for a
        # real self-claim. Not to be confused with `trust_level`/registry
        # verification, which is unaffected (still L0 until claimed).
        "claim_status": business.claim_status,
        "pre_verified_unclaimed": business.claim_status == "pre_verified_unclaimed",
        "blocks": blocks,
        "created_at": business.created_at.isoformat(),
    }


@router.get("/{business_id}/preview", response_model=AgentBusinessProfile)
async def agent_preview(
    business_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
) -> dict:
    """What AI agents see — structured JSON. 404 for private entities unless owner."""
    business, is_owner = await _get_visible_business(db, business_id, current_user)

    trust_level = await _compute_verification_level(db, business)

    blocks = []
    for block in business.blocks:
        # Same S-8 rule as /blocks and by-slug: private blocks are owner-only.
        if not block.is_public and not is_owner:
            continue
        media_list = []
        for m in block.media:
            media_list.append({
                "type": m.type,
                "media_url": m.storage_url,
                "content_hash": m.original_hash,
                # Gated on the flag, not just the stored column (known-issues
                # §6.8) — c2pa_verified never proved anything, see
                # app/core/config.py::c2pa_verification_enabled.
                "c2pa_verified": bool(m.c2pa_verified) and settings.c2pa_verification_enabled,
                "c2pa_signer": m.c2pa_signer if settings.c2pa_verification_enabled else None,
                "device_upload": block.title == "Pi CAM Captures",
                "device_signature_verified": m.device_signature_verified,
                "captured_at": m.captured_at.isoformat() if m.captured_at else None,
                "bitcoin_confirmed": m.bitcoin_confirmed,
                "bitcoin_block": m.bitcoin_block,
            })
        blocks.append({
            "title": block.title,
            "description": block.description,
            "media": media_list,
        })

    return {
        "id": business.id,
        "entity_type": business.entity_type,
        "name": business.name,
        "description": business.description,
        "registry": business.registry_data,
        "trust_level": trust_level,
        "agent_endpoint": business.agent_endpoint,
        "agent_endpoint_verified": business.agent_endpoint_verified,
        "claim_status": business.claim_status,
        "blocks": blocks,
    }


@router.get("/{business_id}/proof")
async def get_proof(
    business_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
) -> dict:
    """Cryptographic proofs for independent verification. 404 for private entities unless owner."""
    business, is_owner = await _get_visible_business(db, business_id, current_user)

    registry_data = business.registry_data or {}
    c2pa_proofs = []
    device_signature_proofs = []
    bitcoin_proofs = []

    for block in business.blocks:
        # Media ids of private blocks are owner-only (S-8 rule).
        if not block.is_public and not is_owner:
            continue
        for m in block.media:
            # A stored manifest alone proves nothing — it's a client-supplied
            # form field, not a verified signature (known-issues §6.8). Only
            # list it as a proof once c2pa_verification_enabled is True and
            # the row itself passed verification.
            if m.c2pa_manifest and m.c2pa_verified and settings.c2pa_verification_enabled:
                import hashlib, json
                c2pa_proofs.append({
                    "media_id": str(m.id),
                    "manifest_hash": "sha256:" + hashlib.sha256(
                        json.dumps(m.c2pa_manifest).encode()
                    ).hexdigest(),
                    "signer": m.c2pa_signer,
                })
            # 1.29 — real, independently verified today (unlike c2pa_proofs
            # above): the device's own ECDSA key signed this file's content,
            # checked server-side against devices.device_public_key.
            if m.device_signature_verified:
                device_signature_proofs.append({
                    "media_id": str(m.id),
                    "content_hash": "sha256:" + m.original_hash if m.original_hash else None,
                })
            if m.bitcoin_confirmed:
                bitcoin_proofs.append({
                    "media_id": str(m.id),
                    "bitcoin_block": m.bitcoin_block,
                    "ots_proof_url": ots_proof_url(m),
                })

    # Proof depth — read the Temporal Moat chronology (verification_events) so
    # agents can set their own trust threshold from OTS lifecycle state, Bitcoin
    # confirmation depth and C2PA chain length. Read-only; no new tables/workers.
    events = (
        await db.execute(
            select(VerificationEvent.ots_status, VerificationEvent.btc_block).where(
                VerificationEvent.entity_id == business_id
            )
        )
    ).all()

    status_rank = {"pending": 0, "anchored": 1, "confirmed": 2}
    ots_status = None
    if events:
        ots_status = max(
            (e.ots_status for e in events), key=lambda s: status_rank.get(s, -1)
        )

    # Deepest Bitcoin confirmation = oldest anchored event; more blocks = harder to forge.
    height = await current_btc_height()
    depths = [
        height - e.btc_block
        for e in events
        if e.ots_status == "confirmed" and e.btc_block is not None
    ]
    btc_timestamp_depth = max(depths) if depths and height else None

    return {
        "registry_proof": {
            "source": registry_data.get("registry", ""),
            "verified_at": registry_data.get("verified_at", ""),
            "data_hash": "sha256:" + __import__("hashlib").sha256(
                __import__("json").dumps(registry_data).encode()
            ).hexdigest() if registry_data else None,
        },
        "c2pa_proofs": c2pa_proofs,
        "device_signature_proofs": device_signature_proofs,
        "bitcoin_proofs": bitcoin_proofs,
        "proof_depth": {
            "ots_status": ots_status,
            "btc_timestamp_depth": btc_timestamp_depth,
            "c2pa_chain_length": len(c2pa_proofs),
            "device_signature_count": len(device_signature_proofs),
            "event_count": len(events),
        },
    }
