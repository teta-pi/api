"""The ONE canonical trust / verification level of an entity (1.38).

Before 1.38 the level was split three ways (6.8 QA 🟠4): routes computed
`_compute_verification_level` for some reads (/e, /preview, tag.js) while
`businesses.verification_level` was only written by a few writers, so /search,
the badge SVG, TWIRA and resolve-intent read a stale `none` for an entity
whose profile said L4; and web /search derived a third value of its own.

Design: the level is **stored** (`businesses.verification_level`) because
/search, TWIRA and resolve-intent filter and rank on it in SQL under
LIMIT/OFFSET — computing it on read would mean filtering after pagination.
It is kept current by calling `recompute_level()` on every event that can
change it (email/domain proof, claim, registry match/reverify, PATCH, bitcoin
confirmation, media/block delete), plus an hourly reconcile sweep
(app/workers/tasks/trust_level.py) as a safety net for any writer missed.
Every read path returns the stored column; nothing else computes a level.
"""

import re
import uuid

from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.models.block import Block
from app.models.business import Business
from app.models.verification_event import VerificationEvent

# Ascending. The web shows `L<index>` (none=L0 … live=L6), so this order is
# part of the public contract — web/src and mcp read the same names.
LEVEL_ORDER: tuple[str, ...] = ("none", "registry", "email", "domain", "partial", "full", "live")

# Ranking weight in /search and resolve-intent. email/domain were missing
# before 1.38 (a domain-verified entity weighed the same as an unverified one).
LEVEL_WEIGHTS: dict[str, float] = {
    "none": 0.0,
    "registry": 0.3,
    "email": 0.4,
    "domain": 0.5,
    "partial": 0.6,
    "full": 0.9,
    "live": 1.0,
}

# Independent, optional verification methods (docs/verification-rework.md §2);
# each writes its own append-only verification_events row on success.
METHOD_EVENT_TYPES = frozenset({"email_verified", "domain_verified"})

# A registry hit only attests the entity when the registry's legal name IS the
# entity's name. The matchers accept fuzzy scores down to 45 (they rank search
# candidates), which let "Pi CAM Test" match "TEST DA" and "bob" match
# "BOB-CLUB Fürth/Odenwald e.V." on prod — neither is a verification.
REGISTRY_NAME_MIN_SCORE = 85
_LEGAL_FORMS = re.compile(
    r"\b(ltd|limited|llc|inc|corp|corporation|co|company|gmbh|mbh|ag|aktiengesellschaft"
    r"|ug|kg|ohg|eg|ev|e v|se|sa|sarl|srl|spa|nv|bv|kft|oy|as|asa|da|ab|plc|tov|pp|fop)\b"
)


def rank(level: str | None) -> int:
    try:
        return LEVEL_ORDER.index(level or "none")
    except ValueError:
        return 0


def levels_at_least(level: str) -> list[str]:
    """`level` and every level above it — for a minimum-level SQL filter."""
    return list(LEVEL_ORDER[rank(level):])


def _normalize_name(name: str) -> str:
    name = re.sub(r"[^\w\s]", " ", (name or "").lower())
    name = _LEGAL_FORMS.sub(" ", name)
    return " ".join(name.split())


def registry_match_counts(business: Business) -> bool:
    """True only for a registry match whose legal name is the entity's name."""
    if business.registry_status != "verified":
        return False
    legal_name = (business.registry_data or {}).get("legal_name")
    if not legal_name:
        return False
    a, b = _normalize_name(business.name), _normalize_name(legal_name)
    if not a or not b:
        return False
    return fuzz.token_sort_ratio(a, b) >= REGISTRY_NAME_MIN_SCORE


def _media(business: Business):
    return (m for block in business.blocks for m in block.media)


def compute_level_from(business: Business, method_events: set[str]) -> str:
    """Pure formula. `business.blocks[].media` must be loaded; `method_events`
    is the set of METHOD_EVENT_TYPES recorded for this entity."""
    # Gated on the config flag, not just the stored column: real C2PA
    # verification isn't implemented yet (known-issues §6.8) — see
    # app/core/config.py::c2pa_verification_enabled.
    has_c2pa = settings.c2pa_verification_enabled and any(m.c2pa_verified for m in _media(business))
    has_btc = any(m.bitcoin_confirmed for m in _media(business))
    # Every level the entity has earned; the answer is the highest by
    # LEVEL_ORDER (1.40, 6.8 QA finding 15). Before, a fixed if-chain
    # returned "registry" before looking at domain/email, so a
    # registry-matched entity that also proved its domain showed L1, not L3.
    earned = {"none"}
    if has_c2pa and has_btc:
        earned.add("full")
    if has_btc:
        earned.add("partial")
    if registry_match_counts(business):
        earned.add("registry")
    if "domain_verified" in method_events:
        earned.add("domain")
    if "email_verified" in method_events:
        earned.add("email")
    return max(earned, key=rank)


def explain_level(business: Business, method_events: set[str]) -> str:
    """Human-readable reason for compute_level_from's answer — for the backfill
    dry run, so a reviewer sees WHY an entity moves (ids/slugs/facts only)."""
    media = list(_media(business))
    btc = sum(1 for m in media if m.bitcoin_confirmed)
    c2pa = sum(1 for m in media if m.c2pa_verified)
    parts = [f"btc_confirmed_media={btc}"]
    parts.append(f"c2pa_media={c2pa}" + ("" if settings.c2pa_verification_enabled else " (c2pa disabled)"))
    if business.registry_status == "verified":
        legal = (business.registry_data or {}).get("legal_name")
        score = (
            round(fuzz.token_sort_ratio(_normalize_name(business.name), _normalize_name(legal)))
            if legal else None
        )
        verdict = "counts" if registry_match_counts(business) else f"ignored (<{REGISTRY_NAME_MIN_SCORE})"
        parts.append(f"registry verified, legal_name={legal!r} score={score} {verdict}")
    else:
        parts.append(f"registry_status={business.registry_status}")
    parts.append("events=" + (",".join(sorted(method_events)) or "none"))
    return "; ".join(parts)


async def compute_level(db: AsyncSession, business: Business) -> str:
    """`business.blocks`/`.media` must already be loaded by the caller."""
    events = set(
        (
            await db.execute(
                select(VerificationEvent.event_type)
                .where(
                    VerificationEvent.entity_id == business.id,
                    VerificationEvent.event_type.in_(METHOD_EVENT_TYPES),
                )
                .distinct()
            )
        ).scalars().all()
    )
    return compute_level_from(business, events)


async def recompute_level(db: AsyncSession, business: Business) -> str:
    """Compute and store. Call on every write that can change the level."""
    level = await compute_level(db, business)
    if business.verification_level != level:
        business.verification_level = level
    return level


async def load_for_level(db: AsyncSession, business_id: uuid.UUID) -> Business | None:
    return (
        await db.execute(
            select(Business)
            .where(Business.id == business_id)
            .options(selectinload(Business.blocks).selectinload(Block.media))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def recompute_level_by_id(db: AsyncSession, business_id: uuid.UUID) -> str | None:
    """For writers that hold a media/block, not the entity. Flush first so a
    just-deleted or just-confirmed row is what the reload sees."""
    await db.flush()
    business = await load_for_level(db, business_id)
    if business is None:
        return None
    return await recompute_level(db, business)


def badges_for(business: Business) -> list[str]:
    """Badges are facts, not a lookup on the level: before 1.38 a `partial`
    entity was badged "registry" whether or not it had a registry match."""
    level = business.verification_level or "none"
    badges: list[str] = []
    if registry_match_counts(business):
        badges.append("registry")
    if level in ("email", "domain"):
        badges.append(level)
    if rank(level) >= rank("partial"):
        badges.append("bitcoin_ts")
    if rank(level) >= rank("full"):
        badges.append("c2pa")
    if level == "live":
        badges.append("live")
    return badges
