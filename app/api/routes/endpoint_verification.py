from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core import ratelimit
from app.core.config import settings
from app.core.database import get_db
from app.core.ssrf import assert_safe_url
from app.models.business import Business
from app.models.user import User

router = APIRouter(prefix="/verify-endpoint", tags=["endpoint-verification"])

# This route makes up to two server-side fetches of a caller-supplied URL per
# call, so it's rate-limited tighter than the public badge endpoint. Every
# caller already holds a valid pk_live_ key (get_current_user below) — this
# limiter is cost/abuse control, not brute-force secrecy, so a Redis outage
# fails open same as the public endpoints (S-10, app/core/ratelimit.py).
async def _rate_limit(request: Request) -> None:
    await ratelimit.enforce_ip(
        request,
        bucket="verify-endpoint",
        limit=settings.rate_limit_verify_endpoint,
        window_seconds=settings.rate_limit_verify_endpoint_window_seconds,
        fail_open=True,
    )


class EndpointVerifyRequest(BaseModel):
    endpoint_url: str
    entity_id: str | None = None


class EndpointVerifyResponse(BaseModel):
    endpoint: str
    entity_id: str | None
    is_active: bool
    belongs_to_entity: bool
    data_consistent: bool
    last_checked: str
    verification_proof: str | None


async def _verify_active(url: str, client: httpx.AsyncClient) -> bool:
    """Check that the endpoint responds with 2xx.

    `follow_redirects=False` (S-16): a public URL that 302s to an internal
    address must not be chased there — a 3xx is treated as not-active. The URL
    itself is already SSRF-validated by `assert_safe_url` at the route entry."""
    try:
        r = await client.get(url, timeout=8.0, follow_redirects=False)
        return r.status_code < 300
    except Exception:
        return False


async def _verify_ownership(url: str, entity: Business) -> bool:
    """
    Check domain ownership: the endpoint's hostname must match the entity's
    registry domain, agent_endpoint claim, or slug-derived domain.
    Sprint 1: checks that the declared agent_endpoint field matches the URL's host.
    Sprint 2: add DNS TXT record check (TETA+PI verification token).
    """
    if not entity.agent_endpoint:
        return False
    declared = urlparse(entity.agent_endpoint).netloc
    submitted = urlparse(url).netloc
    return declared == submitted


async def _verify_consistency(url: str, entity: Business, client: httpx.AsyncClient) -> bool:
    """
    Fetch the endpoint and compare key fields against the verified profile.
    Expects the endpoint to return JSON with at least `name` or `entity_id`.
    Sprint 1: loose match on entity name. Sprint 2: structured schema validation.
    """
    try:
        r = await client.get(url, timeout=8.0, follow_redirects=False)
        if r.status_code >= 300:
            return False
        data = r.json()
        endpoint_name = (data.get("name") or data.get("entity_name") or "").lower()
        if not endpoint_name:
            return True  # No name to compare — assume consistent
        return entity.name.lower() in endpoint_name or endpoint_name in entity.name.lower()
    except Exception:
        return False


@router.post("", response_model=EndpointVerifyResponse)
async def verify_endpoint(
    request: Request,
    payload: EndpointVerifyRequest,
    db: AsyncSession = Depends(get_db),
    # Any active account may run the checks. Ownership of `entity` matters
    # only for visibility and for what gets written (1.37b, below). Since 2026-07-14 (the 1.7
    # SSRF fix) this made the route unreachable via MCP (known-issues.md:
    # "teta_verify_endpoint permanently broken, 401 on every call") — MCP has
    # no auth of its own. Fixed 2026-09 by minting a dedicated service
    # account's pk_live_ key for the MCP server to authenticate with (see
    # docs/decisions.md), rather than relaxing this route back to anonymous.
    current_user: User = Depends(get_current_user),
) -> dict:
    await _rate_limit(request)
    # S-16: validate the caller-supplied URL BEFORE any server-side fetch —
    # scheme, no-literal-IP, public-resolving host, port 80/443. Raises 400.
    # Both fetches below use this same validated URL. (docs/security.md §4/S-16)
    assert_safe_url(payload.endpoint_url)
    entity: Business | None = None

    if payload.entity_id:
        # `.cast("text")` passed a bare Python string where SQLAlchemy
        # expects a type object, which broke query compilation and 500'd on
        # every call that included entity_id (known-issues #18) — the only
        # code path that can ever legitimately set agent_endpoint_verified.
        # `cast(Business.id, String)` is the same pattern already used in
        # badge.py's equivalent slug-or-id lookup.
        id_matches = cast(Business.id, String) == payload.entity_id
        result = await db.execute(
            select(Business).where((Business.slug == payload.entity_id) | id_matches)
        )
        entity = result.scalar_one_or_none()
        # 1.37b / S-17 rule: a private or unpublished entity is the owner's
        # only — anyone else gets the same 404 as for an unknown id, before
        # any outbound fetch, so the route is no existence oracle.
        if not entity or not (
            entity.owner_id == current_user.id or (entity.is_public and entity.is_published)
        ):
            raise HTTPException(status_code=404, detail="Entity not found")

    async with httpx.AsyncClient() as client:
        is_active = await _verify_active(payload.endpoint_url, client)
        belongs = await _verify_ownership(payload.endpoint_url, entity) if entity else False
        consistent = (
            await _verify_consistency(payload.endpoint_url, entity, client)
            if entity and is_active
            else False
        )

    # If all checks pass and entity is known, persist the verified endpoint.
    # 1.37b: only the owner may change `agent_endpoint`. Anyone else (e.g. the
    # MCP service account) may only confirm the owner's own declaration — the
    # flag flips only when the checked URL is exactly the stored one, and the
    # stored value is never rewritten (it used to be: any path on that host).
    if entity and is_active and belongs and consistent:
        if entity.owner_id == current_user.id:
            entity.agent_endpoint = payload.endpoint_url
            entity.agent_endpoint_verified = True
            await db.commit()
        elif payload.endpoint_url == entity.agent_endpoint:
            entity.agent_endpoint_verified = True
            await db.commit()

    return {
        "endpoint": payload.endpoint_url,
        "entity_id": payload.entity_id,
        "is_active": is_active,
        "belongs_to_entity": belongs,
        "data_consistent": consistent,
        "last_checked": datetime.now(timezone.utc).isoformat(),
        "verification_proof": f"btc:pending:{payload.endpoint_url}" if is_active else None,
    }
