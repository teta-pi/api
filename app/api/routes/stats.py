"""3.29 — public counters for the web home page (6.8 QA #11).

`GET /api/v1/stats/public` → `{entities, blocks, media_anchored}`.

Counts only what an anonymous caller can already see, by the same rule as
`/search` and the public by-slug/proof reads:
  * entities — `is_published AND is_public`;
  * blocks   — `Block.is_public` on such an entity (6.4: a private block's
    existence is the owner's business);
  * media_anchored — `Media.bitcoin_confirmed` on such a block (the same
    media `/proof` lists under `bitcoin_proofs`).

No auth, no per-caller data. The result is cached in-process for
`CACHE_TTL_SECONDS` so the home page can't turn into three COUNT(*) queries
per visitor, and `Cache-Control` lets Cloudflare and browsers reuse it too.
With N uvicorn workers each holds its own copy: at most N recounts a minute.
"""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models.block import Block
from app.models.business import Business
from app.models.media import Media

router = APIRouter(prefix="/stats", tags=["stats"])

CACHE_TTL_SECONDS = 60


class PublicStats(BaseModel):
    entities: int
    blocks: int
    media_anchored: int


_cache: tuple[float, PublicStats] | None = None
_lock = asyncio.Lock()


def _public_entity_filter():  # noqa: ANN202
    return (
        Business.is_published == True,  # noqa: E712
        Business.is_public == True,  # noqa: E712
    )


def public_count_statements() -> dict[str, object]:
    """The three COUNT statements, separate so a test can read their SQL."""
    entities = select(func.count(Business.id)).where(*_public_entity_filter())
    blocks = (
        select(func.count(Block.id))
        .join(Business, Block.business_id == Business.id)
        .where(*_public_entity_filter())
        .where(Block.is_public == True)  # noqa: E712
    )
    media_anchored = (
        select(func.count(Media.id))
        .join(Block, Media.block_id == Block.id)
        .join(Business, Block.business_id == Business.id)
        .where(*_public_entity_filter())
        .where(Block.is_public == True)  # noqa: E712
        .where(Media.bitcoin_confirmed == True)  # noqa: E712
    )
    return {"entities": entities, "blocks": blocks, "media_anchored": media_anchored}


async def _count(db: AsyncSession) -> PublicStats:
    counts = {}
    for key, stmt in public_count_statements().items():
        counts[key] = int((await db.execute(stmt)).scalar_one() or 0)
    return PublicStats(**counts)


@router.get("/public", response_model=PublicStats)
async def public_stats(response: Response, db: AsyncSession = Depends(get_db)) -> PublicStats:
    """Public totals shown on the web home page. Cached ≥ 60 s."""
    global _cache
    now = time.monotonic()
    if _cache is None or now - _cache[0] >= CACHE_TTL_SECONDS:
        async with _lock:
            # Re-check: another request may have refreshed while we waited.
            if _cache is None or time.monotonic() - _cache[0] >= CACHE_TTL_SECONDS:
                _cache = (time.monotonic(), await _count(db))
    response.headers["Cache-Control"] = f"public, max-age={CACHE_TTL_SECONDS}"
    return _cache[1]
