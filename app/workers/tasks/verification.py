import asyncio
import logging
import uuid
from datetime import datetime, timezone

from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="verify_registry", bind=True, max_retries=3)
def verify_registry_task(self, business_id: str, company_name: str, country: str | None) -> dict:
    """
    Background task: search company in government registries and update Business record.
    """
    return asyncio.get_event_loop().run_until_complete(
        _verify_registry_async(business_id, company_name, country)
    )


async def _verify_registry_async(
    business_id: str, company_name: str, country: str | None
) -> dict:
    from app.core.database import AsyncSessionLocal
    from app.services.registry import verify_business_in_registry
    from app.services.trust_level import load_for_level, recompute_level

    results = await verify_business_in_registry(company_name, country)
    found = [r for r in results if r.found]

    async with AsyncSessionLocal() as db:
        business = await load_for_level(db, uuid.UUID(business_id))
        if not business:
            return {"status": "business_not_found"}

        if not found:
            business.registry_status = "failed"
        elif len(found) == 1:
            r = found[0]
            business.registry_status = "verified"
            business.registry_id = r.registration_number
            business.country = business.country or r.raw.get("country")
            business.registry_data = {
                "registry": r.registry,
                "registration_number": r.registration_number,
                "legal_name": r.legal_name,
                "status": r.status,
                "founded": r.founded,
                "address": r.address,
                "verified_at": datetime.now(timezone.utc).isoformat(),
            }
            # 1.42: a registry hit must not publish an entity its owner has
            # not published (or has deliberately unpublished).
        else:
            business.registry_status = "multiple_matches"

        # 1.38: the canonical computation, never a hand-set level.
        await recompute_level(db, business)
        await db.commit()

    logger.info("Registry verification for %s: %s matches", business_id, len(found))
    return {"status": "ok", "matches": len(found)}
