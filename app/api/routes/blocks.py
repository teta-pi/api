import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_optional_user
from app.core.config import settings
from app.core.database import get_db
from app.models.business import Business
from app.models.block import BLOCK_KIND_DEVICE, Block
from app.models.block_entitlement import PACK_SIZES, BlockEntitlement
from app.models.media import Media
from app.models.user import User
from app.schemas.block import BlockCreate, BlockOut, BlockReorder, BlockUpdate, MediaOut
from app.services import media_files
from app.services.ai import block_embedding_text, generate_embedding
from app.services.trust_level import recompute_level_by_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/businesses/{business_id}/blocks", tags=["blocks"])
blocks_router = APIRouter(prefix="/blocks", tags=["blocks"])


async def block_allowance(db: AsyncSession, business_id: uuid.UUID) -> int:
    """settings.included_block_allowance + sum of every grant ever made.
    Grants are append-only and never expire — this is a plain sum, no
    expiry/renewal logic anywhere in it."""
    granted = (
        await db.execute(
            select(func.coalesce(func.sum(BlockEntitlement.granted_blocks), 0)).where(
                BlockEntitlement.business_id == business_id
            )
        )
    ).scalar_one()
    return settings.included_block_allowance + int(granted)


async def block_usage(db: AsyncSession, business_id: uuid.UUID) -> int:
    return (
        await db.execute(
            select(func.count(Block.id)).where(Block.business_id == business_id)
        )
    ).scalar_one()


def packs_url(business_id: uuid.UUID) -> str:
    """The cabinet's packs page for one entity (web 1.36). The 402 below and
    GET /businesses/{id}/allowance both point here."""
    return f"{settings.app_url}/profile/packs?entity={business_id}"


async def ensure_block_capacity(db: AsyncSession, business_id: uuid.UUID) -> None:
    """402 if the entity has no block left in its allowance.

    The one gate every block-creating path goes through: POST /blocks and,
    since 1.39, the device path's first creation of the Pi CAM block."""
    used = await block_usage(db, business_id)
    allowance = await block_allowance(db, business_id)
    if used >= allowance:
        raise HTTPException(
            status_code=402,
            detail={
                "message": "Block allowance reached. Buy a pack to add more blocks.",
                "used": used,
                "allowance": allowance,
                # 1.36: explicit zero + where to buy (cabinet packs page).
                "remaining": 0,
                "packs_url": packs_url(business_id),
                "next_pack": {"source": "pack_10", "blocks": PACK_SIZES["pack_10"]},
            },
        )


def _block_out(block: Block, owner_view: bool = False) -> BlockOut:
    """Gate c2pa_verified/c2pa_signer on the config flag, not just the stored
    column (known-issues §6.8, security.md S-27): real C2PA verification
    isn't implemented yet, so a stored True must never be served as fact.
    `device_upload` is the honest, trust-free alternative — it only says the
    media arrived via a paired device's upload endpoint.

    `owner_view`: the caller owns the entity, so each file link is signed
    (1.40) — the file route serves private files only to the owner, and the
    web's <img src> carries no bearer token."""
    return BlockOut(
        id=block.id,
        business_id=block.business_id,
        title=block.title,
        description=block.description,
        order=block.order,
        is_public=block.is_public,
        verification_status=block.verification_status,
        created_at=block.created_at,
        media=[
            MediaOut(
                id=m.id,
                type=m.type,
                storage_url=media_files.sign_url(m.storage_url) if owner_view else m.storage_url,
                original_hash=m.original_hash,
                c2pa_verified=bool(m.c2pa_verified) and settings.c2pa_verification_enabled,
                c2pa_signer=m.c2pa_signer if settings.c2pa_verification_enabled else None,
                device_upload=block.kind == BLOCK_KIND_DEVICE,
                device_signature_verified=m.device_signature_verified,
                bitcoin_confirmed=m.bitcoin_confirmed,
                bitcoin_block=m.bitcoin_block,
                uploaded_at=m.uploaded_at,
            )
            for m in block.media
        ],
    )


async def _get_owned_business(
    business_id: uuid.UUID,
    current_user: User,
    db: AsyncSession,
) -> Business:
    result = await db.execute(select(Business).where(Business.id == business_id))
    business = result.scalar_one_or_none()
    if not business:
        raise HTTPException(status_code=404, detail="Business not found")
    if business.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not your business")
    return business


@router.post("", response_model=BlockOut, status_code=201)
async def add_block(
    business_id: uuid.UUID,
    payload: BlockCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Block:
    await _get_owned_business(business_id, current_user, db)

    await ensure_block_capacity(db, business_id)

    block = Block(
        business_id=business_id,
        title=payload.title,
        description=payload.description,
        order=payload.order,
        # 1.22: honour the caller's visibility at creation (was always public).
        is_public=payload.is_public,
    )
    # Semantic vector for TWIRA I / pgvector search; no-op when no embedding key.
    # Embedding is best-effort: a provider outage/quota error must not block block creation.
    try:
        emb = await generate_embedding(block_embedding_text(payload.title, payload.description))
    except Exception as e:
        logger.warning("Embedding generation failed for new block on %s: %s", business_id, e)
        emb = None
    if emb:
        block.embedding = emb
    db.add(block)
    await db.flush()
    await db.refresh(block, ["media"])
    return block


@router.get("", response_model=list[BlockOut])
async def list_blocks(
    business_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
) -> list[BlockOut]:
    # The owner sees every block (the profile edit page needs all of them);
    # non-owners and anonymous callers only see is_public blocks.
    result = await db.execute(select(Business).where(Business.id == business_id))
    business = result.scalar_one_or_none()
    is_owner = (
        business is not None
        and current_user is not None
        and business.owner_id == current_user.id
    )
    # S-17: a private/unpublished entity's blocks are not listable by anyone
    # but the owner — 404 (not 403) so the UUID doesn't confirm existence.
    if (
        business is not None
        and not is_owner
        and not (business.is_public and business.is_published)
    ):
        raise HTTPException(status_code=404, detail="Business not found")

    query = (
        select(Block)
        .where(Block.business_id == business_id)
        .options(selectinload(Block.media))
        .order_by(Block.order)
    )
    if not is_owner:
        query = query.where(Block.is_public.is_(True))
    result = await db.execute(query)
    return [_block_out(b, owner_view=is_owner) for b in result.scalars().all()]


@blocks_router.get("/{block_id}", response_model=BlockOut)
async def get_block(
    block_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
) -> BlockOut:
    """Public per-block permalink — addressable independent of the parent entity.

    Non-public blocks (S-8) and any block of a private/unpublished entity
    (S-17) 404 for everyone except their owner, so this can't be used to
    enumerate private content by guessing IDs.
    """
    result = await db.execute(
        select(Block).where(Block.id == block_id).options(selectinload(Block.media))
    )
    block = result.scalar_one_or_none()
    if not block:
        raise HTTPException(status_code=404, detail="Block not found")

    business = (
        await db.execute(select(Business).where(Business.id == block.business_id))
    ).scalar_one_or_none()
    is_owner = (
        business is not None
        and current_user is not None
        and business.owner_id == current_user.id
    )
    entity_visible = business is not None and business.is_public and business.is_published
    if not is_owner and not (block.is_public and entity_visible):
        raise HTTPException(status_code=404, detail="Block not found")

    return _block_out(block, owner_view=is_owner)


@blocks_router.patch("/reorder", status_code=200)
async def reorder_blocks(
    payload: BlockReorder,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    for i, block_id in enumerate(payload.block_ids):
        result = await db.execute(select(Block).where(Block.id == block_id))
        block = result.scalar_one_or_none()
        if not block:
            continue
        await _get_owned_business(block.business_id, current_user, db)
        block.order = i
    return {"ok": True}


@blocks_router.patch("/{block_id}", response_model=BlockOut)
async def update_block(
    block_id: uuid.UUID,
    payload: BlockUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> BlockOut:
    result = await db.execute(
        select(Block).where(Block.id == block_id).options(selectinload(Block.media))
    )
    block = result.scalar_one_or_none()
    if not block:
        raise HTTPException(status_code=404, detail="Block not found")

    await _get_owned_business(block.business_id, current_user, db)
    fields = payload.model_dump(exclude_none=True)
    for field, value in fields.items():
        setattr(block, field, value)
    # Re-embed when the semantic text changed; no-op when no embedding key.
    # Embedding is best-effort: a provider outage/quota error must not block the update.
    if "title" in fields or "description" in fields:
        try:
            emb = await generate_embedding(block_embedding_text(block.title, block.description))
        except Exception as e:
            logger.warning("Embedding generation failed for block %s: %s", block_id, e)
            emb = None
        if emb:
            block.embedding = emb
    # Owner-only route: same shape and signed links as the owner's GET.
    return _block_out(block, owner_view=True)


@blocks_router.delete("/{block_id}", status_code=204)
async def delete_block(
    block_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    result = await db.execute(select(Block).where(Block.id == block_id))
    block = result.scalar_one_or_none()
    if not block:
        raise HTTPException(status_code=404, detail="Block not found")
    await _get_owned_business(block.business_id, current_user, db)
    # The ORM cascade (Block.media, delete-orphan) drops the media rows; their
    # files must go too (S-36). Collect the URLs first, unlink after commit.
    storage_urls = (
        await db.execute(select(Media.storage_url).where(Media.block_id == block_id))
    ).scalars().all()
    business_id = block.business_id
    await db.delete(block)
    # 1.38: the block's media may have been what held the level up.
    await recompute_level_by_id(db, business_id)
    await db.commit()
    await media_files.unlink_unreferenced(db, storage_urls)
