import asyncio
import logging
import uuid

from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


# Rows still without a proof this long after upload are resubmitted by the
# sweep below. Comfortably longer than the retry window of one submit task
# (~1 + 2 + 4 min of backoff), so the sweep does not race an in-flight retry.
SWEEP_AFTER_MINUTES = 15
SWEEP_BATCH = 50


@celery_app.task(name="submit_bitcoin_timestamp", bind=True, max_retries=3)
def submit_bitcoin_timestamp(self, media_id: str, content_hash_hex: str) -> dict:
    result = asyncio.get_event_loop().run_until_complete(
        _submit_async(media_id, content_hash_hex)
    )
    # 6.8 QA 🟠: max_retries was declared but self.retry() was never called,
    # so one calendar outage (or the row not being committed yet — the upload
    # route enqueues before its request commits) lost the proof for good.
    # Retry with backoff; once retries run out the sweep picks the row up.
    if result["status"] in ("failed", "row_missing"):
        if self.request.retries >= self.max_retries:
            logger.warning(
                "OTS submit for media %s gave up after %d retries (%s); the sweep will resubmit",
                media_id, self.request.retries, result["status"],
            )
            return result
        raise self.retry(countdown=60 * 2 ** self.request.retries)
    return result


async def _submit_async(media_id: str, content_hash_hex: str) -> dict:
    from sqlalchemy import select
    from app.core.database import AsyncSessionLocal
    from app.models.media import Media
    from app.services.bitcoin import submit_hash

    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Media).where(Media.id == uuid.UUID(media_id)))
        media = result.scalar_one_or_none()
        if media is None:
            # Not committed yet (or deleted). Don't spend a calendar
            # submission on a row we can't store the proof on.
            return {"status": "row_missing"}
        if media.bitcoin_proof is not None:
            # A retry or the sweep already stored one — never overwrite a
            # proof that may already be upgraded/confirmed.
            return {"status": "already_submitted"}

    content_hash = bytes.fromhex(content_hash_hex)
    proof_bytes = await submit_hash(content_hash)
    if not proof_bytes:
        return {"status": "failed"}

    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Media).where(Media.id == uuid.UUID(media_id)))
        media = result.scalar_one_or_none()
        if media is None:
            return {"status": "row_missing"}
        if media.bitcoin_proof is None:
            media.bitcoin_proof = proof_bytes
            await db.commit()

    return {"status": "submitted"}


@celery_app.task(name="resubmit_missing_bitcoin_proofs")
def resubmit_missing_bitcoin_proofs() -> dict:
    """Periodic task: self-heal media rows that never got an OTS proof.

    Covers every way the upload-time submit can be lost: the task ran before
    the upload's commit, the calendars were down past all retries, the broker
    or worker was down. Also backfills the rows lost before this existed.
    """
    return asyncio.get_event_loop().run_until_complete(_resubmit_missing_async())


async def _resubmit_missing_async() -> dict:
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from app.core.database import AsyncSessionLocal
    from app.models.media import Media

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=SWEEP_AFTER_MINUTES)
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Media.id, Media.original_hash)
            .where(
                Media.bitcoin_proof.is_(None),
                Media.original_hash.is_not(None),
                Media.uploaded_at < cutoff,
            )
            .order_by(Media.uploaded_at)
            .limit(SWEEP_BATCH)
        )
        rows = result.all()

    submitted = 0
    for media_id, original_hash in rows:
        outcome = await _submit_async(str(media_id), original_hash)
        if outcome["status"] == "submitted":
            submitted += 1
        else:
            logger.warning("OTS resubmit for media %s: %s", media_id, outcome["status"])

    return {"missing": len(rows), "submitted": submitted}


@celery_app.task(name="check_bitcoin_confirmations")
def check_bitcoin_confirmations() -> dict:
    """Periodic task: check pending OTS proofs for Bitcoin confirmation."""
    return asyncio.get_event_loop().run_until_complete(_check_confirmations_async())


async def _check_confirmations_async() -> dict:
    from datetime import datetime, timezone

    from sqlalchemy import select
    from app.core.database import AsyncSessionLocal
    from app.models.block import Block
    from app.models.media import Media
    from app.services.bitcoin import verify_proof
    from app.services.trust_level import recompute_level_by_id

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Media).where(Media.bitcoin_proof != None, Media.bitcoin_confirmed == False)  # noqa
        )
        pending = list(result.scalars().all())

    confirmed = 0
    for media in pending:
        if not media.bitcoin_proof or not media.original_hash:
            continue
        content_hash = bytes.fromhex(media.original_hash)
        verification = await verify_proof(media.bitcoin_proof, content_hash)
        if verification["confirmed"] or verification["proof_bytes"]:
            async with AsyncSessionLocal() as db:
                result = await db.execute(select(Media).where(Media.id == media.id))
                m = result.scalar_one_or_none()
                if m:
                    if verification["proof_bytes"]:
                        m.bitcoin_proof = verification["proof_bytes"]
                    if verification["confirmed"]:
                        m.bitcoin_confirmed = True
                        m.bitcoin_block = verification["bitcoin_block"]
                        # 1.40 (6.8 QA 17): /verify's bitcoin_confirmed_at.
                        m.bitcoin_confirmed_at = datetime.now(timezone.utc)
                        # 1.38: a confirmed timestamp raises the entity to
                        # `partial` — store it now, not on some later write.
                        business_id = (
                            await db.execute(select(Block.business_id).where(Block.id == m.block_id))
                        ).scalar_one_or_none()
                        if business_id:
                            await recompute_level_by_id(db, business_id)
                    await db.commit()
            if verification["confirmed"]:
                confirmed += 1

    return {"checked": len(pending), "confirmed": confirmed}
