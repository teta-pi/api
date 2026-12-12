"""Hourly reconcile + one-off backfill of the canonical trust level (1.38).

Every writer that can change an entity's level calls
`services.trust_level.recompute_level`; this sweep recomputes every row as a
safety net for a writer that was missed, and logs how many had drifted (a
non-zero drift after the 1.38 backfill means a writer needs a recompute call).

Backfill, owner-run on the server (boots/tools/recompute-trust-levels-1.38.sh):
    python -m app.workers.tasks.trust_level            # dry run, prints diffs
    python -m app.workers.tasks.trust_level --apply    # writes them
"""

import asyncio
import logging
import sys

from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


async def reconcile_all(apply: bool) -> dict:
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.core.database import AsyncSessionLocal
    from app.models.block import Block
    from app.models.business import Business
    from app.models.verification_event import VerificationEvent
    from app.services.trust_level import METHOD_EVENT_TYPES, compute_level_from

    async with AsyncSessionLocal() as db:
        businesses = (
            await db.execute(
                select(Business).options(selectinload(Business.blocks).selectinload(Block.media))
            )
        ).scalars().all()
        events: dict = {}
        for entity_id, event_type in (
            await db.execute(
                select(VerificationEvent.entity_id, VerificationEvent.event_type)
                .where(VerificationEvent.event_type.in_(METHOD_EVENT_TYPES))
                .distinct()
            )
        ).all():
            events.setdefault(entity_id, set()).add(event_type)

        changes = []
        for b in businesses:
            level = compute_level_from(b, events.get(b.id, set()))
            if b.verification_level != level:
                changes.append((str(b.id), b.slug, b.verification_level, level))
                if apply:
                    b.verification_level = level
        if apply:
            await db.commit()
        else:
            await db.rollback()

    return {"checked": len(businesses), "drifted": len(changes), "applied": apply, "changes": changes}


@celery_app.task(name="reconcile_verification_levels")
def reconcile_verification_levels() -> dict:
    result = asyncio.get_event_loop().run_until_complete(reconcile_all(apply=True))
    if result["drifted"]:
        # Each drift is a writer that skipped recompute_level — find and fix it.
        logger.warning("trust level drift on %s entities: %s", result["drifted"], result["changes"])
    return {"checked": result["checked"], "drifted": result["drifted"]}


if __name__ == "__main__":
    apply = "--apply" in sys.argv[1:]
    out = asyncio.run(reconcile_all(apply=apply))
    for entity_id, slug, old, new in out["changes"]:
        print(f"{entity_id}\t{slug}\t{old} -> {new}")
    print(f"checked={out['checked']} drifted={out['drifted']} applied={out['applied']}")
