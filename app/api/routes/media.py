import hashlib
import json
import logging
import secrets
import uuid
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile, status
from fastapi.responses import FileResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

from app.api.deps import get_current_user, get_optional_user
from app.api.routes.blocks import _get_owned_business, ensure_block_capacity
from app.core.config import settings
from app.core.database import get_db
from app.core.redis import get_redis
from app.models.block import BLOCK_KIND_DEVICE, DEVICE_BLOCK_TITLE, Block
from app.models.business import Business
from app.models.device import Device
from app.models.media import Media
from app.models.user import User
from app.models.verification_event import VerificationEvent
from app.services.trust_level import recompute_level_by_id
from app.schemas.media import (
    DeviceListResponse,
    DeviceMediaUploadResponse,
    DeviceRegisterRequest,
    DeviceRegisterResponse,
    DeviceRevokeResponse,
    MediaUploadResponse,
    MediaVerifyResponse,
    QRTokenResponse,
)
from app.services import c2pa as c2pa_service
from app.services.bitcoin import detached_ots, ots_proof_url
from app.services import device_signature as device_signature_service
from app.services import media_files
from app.workers.tasks.bitcoin import submit_bitcoin_timestamp

# Kept as a module attribute: the upload tests patch `media_route._save_local`.
_save_local = media_files.save_local

router = APIRouter(prefix="/media", tags=["media"])
devices_router = APIRouter(prefix="/devices", tags=["devices"])

_TOKEN_TTL = 900  # 15 minutes


# ── Device media upload (api_key auth) ───────────────────────────────────────


async def _get_device(
    x_device_api_key: str = Header(..., alias="X-Device-Api-Key"),
    db: AsyncSession = Depends(get_db),
) -> Device:
    result = await db.execute(select(Device).where(Device.api_key == x_device_api_key))
    device = result.scalar_one_or_none()
    # Revocation (1.25) is checked in Python, not only in the WHERE clause, so
    # a revoked/inactive row is rejected even if a future query regresses —
    # and so the unit test can assert it without Postgres.
    if not device or not device.is_active or device.revoked_at is not None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid device key")
    return device


async def _read_capped(file: UploadFile) -> bytes:
    """Media upload bytes, capped at `max_media_upload_bytes` (413 over it, 1.37)."""
    return await media_files.read_capped(file, settings.max_media_upload_bytes)


async def _get_owned_block(db: AsyncSession, block_id: uuid.UUID, current_user: User) -> Block:
    """The block the caller is attaching media to — 404 if missing, 403 if not theirs (1.37).

    Before 1.37 `POST /media/upload` took `block_id` from the form and never
    looked at who owned it: any account could attach a file to any entity's
    block, and it was then hashed, OTS-anchored and shown on that entity's
    profile and proof. Same owner rule (and same 404/403 split) as every
    other block write in routes/blocks.py, via its `_get_owned_business`.
    """
    block = (await db.execute(select(Block).where(Block.id == block_id))).scalar_one_or_none()
    if not block:
        raise HTTPException(status_code=404, detail="Block not found")
    await _get_owned_business(block.business_id, current_user, db)
    # 1.39: the device block holds only what a paired camera uploaded —
    # `device_upload` is derived from it, so a hand upload there would forge it.
    if block.kind == BLOCK_KIND_DEVICE:
        raise HTTPException(
            status_code=409,
            detail="This block only accepts uploads from a paired Pi CAM device",
        )
    return block


def _event_payload_hash(payload: dict) -> bytes:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).digest()


def _revoke_device(db: AsyncSession, device: Device, source: str) -> bool:
    """Kill a device's upload credential (1.25 / known-issues 6.6b).

    Keeps the row (media provenance + fingerprint uniqueness for a later
    re-pair) but erases the secret: `api_key=NULL`, `is_active=False`,
    `revoked_at=now`. Appends a `device_revoked` verification_event (level 0,
    source 'owner' | 'device' | 'admin') as the append-only trail. Idempotent:
    an already-revoked device is left untouched and no second event is
    written. Returns True if this call did the revocation.
    """
    if device.revoked_at is not None:
        return False
    now = datetime.now(timezone.utc)
    device.api_key = None
    device.is_active = False
    device.revoked_at = now
    db.add(
        VerificationEvent(
            entity_id=device.business_id,
            event_type="device_revoked",
            level=0,
            source=source,
            payload_hash=_event_payload_hash({
                "device_id": str(device.id),
                "device_fingerprint": device.device_fingerprint,
                "source": source,
                "revoked_at": now.isoformat(),
            }),
        )
    )
    return True


async def _find_device_block(db: AsyncSession, business_id: uuid.UUID) -> Block | None:
    return (
        await db.execute(
            select(Block).where(
                Block.business_id == business_id,
                Block.kind == BLOCK_KIND_DEVICE,
            )
        )
    ).scalar_one_or_none()


async def _get_or_create_device_block(db: AsyncSession, business_id: uuid.UUID) -> Block:
    """The entity's one Pi CAM capture block (1.39, 6.8 QA finding 5).

    Identified by `kind='device'`, never by title: a user can't forge device
    provenance by renaming a block, and duplicate titles can't make the
    lookup ambiguous (uq_blocks_device_per_business keeps it to one row).
    Its first creation counts against the block allowance like any other
    block — 402 with the same body as POST /blocks. If two uploads race to
    create it, the unique index rejects the loser and it reuses the winner's.
    """
    block = await _find_device_block(db, business_id)
    if block:
        return block
    await ensure_block_capacity(db, business_id)
    block = Block(
        business_id=business_id,
        title=DEVICE_BLOCK_TITLE,
        kind=BLOCK_KIND_DEVICE,
        is_public=True,
        order=999,
    )
    try:
        async with db.begin_nested():
            db.add(block)
            await db.flush()
    except IntegrityError:
        block = await _find_device_block(db, business_id)
        if block is None:
            raise
    return block


@router.post("/device-upload", response_model=DeviceMediaUploadResponse)
async def device_upload_media(
    file: UploadFile = File(...),
    manifest_json: str | None = Form(None),
    captured_at: str | None = Form(None),
    content_signature: str | None = Form(None),
    signature_alg: str | None = Form(None),
    device: Device = Depends(_get_device),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Upload media from a registered Pi CAM device using its api_key."""
    content = await _read_capped(file)
    original_hash = hashlib.sha256(content).hexdigest()
    mime_type = file.content_type or "application/octet-stream"

    # 1.29 — real signal: did this device's own key sign this exact file?
    # Independent of c2pa_verified below. Never blocks the upload — a
    # failure (missing fields, legacy pre-14.12 key, wrong key, tampered
    # content) just leaves the trust signal honestly False.
    device_signature_verified = device_signature_service.verify_content_signature(
        content, content_signature, signature_alg, device.device_public_key
    )
    if not device_signature_verified:
        logger.info(
            "device_signature_verified=False for device %s (missing fields, "
            "legacy/invalid key, or genuine signature mismatch)",
            device.id,
        )

    manifest = c2pa_service.extract_c2pa_manifest(content, mime_type)
    if not manifest and manifest_json:
        manifest = c2pa_service.extract_c2pa_manifest_from_json(manifest_json)

    c2pa_verified = False
    c2pa_signer = None
    teta_pi_verified = False

    if not settings.c2pa_verification_enabled:
        if manifest:
            logger.info(
                "C2PA verification disabled (c2pa_verification_enabled=False) — "
                "manifest stored for device %s but c2pa_verified left False",
                device.id,
            )
    elif manifest:
        c2pa_verified, c2pa_signer = c2pa_service.verify_pi_camera_signature(manifest)
        if c2pa_verified:
            manifest = c2pa_service.add_teta_pi_countersignature(manifest)
            teta_pi_verified = True

    # The device block makes uploads visible in /businesses/{id}/proof and
    # /e/[slug]. Resolve (or create, allowance-checked) it BEFORE writing
    # the file, so a 402 leaves no orphan on disk.
    cam_block = await _get_or_create_device_block(db, device.business_id)

    storage_url = _save_local(content, file.filename or "upload")

    captured_dt = None
    if captured_at:
        try:
            captured_dt = datetime.fromisoformat(captured_at)
        except ValueError:
            pass

    media = Media(
        block_id=cam_block.id,
        type=mime_type.split("/")[0],
        storage_url=storage_url,
        original_hash=original_hash,
        c2pa_manifest=manifest,
        c2pa_verified=c2pa_verified,
        c2pa_signer=c2pa_signer,
        device_signature_verified=device_signature_verified,
        captured_at=captured_dt,
    )
    db.add(media)
    await db.flush()
    submit_bitcoin_timestamp.delay(str(media.id), original_hash)

    return {
        "media_id": media.id,
        "c2pa_verified": c2pa_verified,
        "c2pa_signer": c2pa_signer,
        "device_signature_verified": device_signature_verified,
        "bitcoin_status": "pending",
        "teta_pi_verified": teta_pi_verified,
    }


# ── Standard user media upload (JWT auth) ────────────────────────────────────


@router.post("/upload", response_model=MediaUploadResponse)
async def upload_media(
    file: UploadFile = File(...),
    block_id: uuid.UUID = Form(...),
    type: str = Form(...),
    captured_at: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    # Ownership first (1.37): nothing is read, hashed, written to disk or
    # queued for OTS until the block is known to be the caller's.
    block = await _get_owned_block(db, block_id, current_user)
    content = await _read_capped(file)
    original_hash = hashlib.sha256(content).hexdigest()
    mime_type = file.content_type or "application/octet-stream"

    manifest = c2pa_service.extract_c2pa_manifest(content, mime_type)
    c2pa_verified = False
    c2pa_signer = None

    if settings.c2pa_verification_enabled and manifest:
        c2pa_verified, c2pa_signer = c2pa_service.verify_pi_camera_signature(manifest)
        if c2pa_verified:
            manifest = c2pa_service.add_teta_pi_countersignature(manifest)

    storage_url = _save_local(content, file.filename or "upload")

    captured_dt = None
    if captured_at:
        try:
            captured_dt = datetime.fromisoformat(captured_at)
        except ValueError:
            pass

    media = Media(
        block_id=block.id,
        type=type,
        storage_url=storage_url,
        original_hash=original_hash,
        c2pa_manifest=manifest,
        c2pa_verified=c2pa_verified,
        c2pa_signer=c2pa_signer,
        captured_at=captured_dt,
    )
    db.add(media)
    await db.flush()
    submit_bitcoin_timestamp.delay(str(media.id), original_hash)

    return {
        "media_id": media.id,
        "storage_url": storage_url,
        "c2pa_verified": c2pa_verified,
        "c2pa_signer": c2pa_signer,
        "bitcoin_status": "pending",
        "estimated_confirmation": "~60 minutes",
    }


@router.get("/local/{file_id}/{filename}")
async def serve_local_media(
    file_id: str,
    filename: str,
    exp: int | None = None,
    sig: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
) -> FileResponse:
    """Serve a locally stored file — only while a row still owns it (S-36),
    and only to someone allowed to see that row (1.40, 6.8 QA finding 14).

    A file on disk is not proof it should be public: a deleted media row, a
    failed unlink or a crash between save and commit all leave bytes behind.
    So the exact URL must be referenced by `media.storage_url` or
    `users.avatar_url`; otherwise 404, same as a missing file (no oracle).

    Referenced is not public either: a file whose rows all sit on a private
    block or a private/unpublished entity is served only to the entity owner
    (bearer token) or with a valid signed link (`exp`/`sig`, issued in
    owner-only responses — see media_files.sign_url). Everyone else gets the
    same 404 as for a missing file.
    """
    path = media_files.resolve(file_id, filename)
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    url = media_files.local_url(file_id, filename)
    if not await media_files.is_referenced(db, url):
        raise HTTPException(status_code=404, detail="File not found")
    if await media_files.file_visible(db, url, None):
        # Public: short shared caching, so a block or entity made private
        # stops being served from the Cloudflare edge within minutes.
        cache = "public, max-age=300"
    elif media_files.signature_valid(url, exp, sig) or (
        current_user is not None and await media_files.file_visible(db, url, current_user)
    ):
        # Owner-only bytes must never land in a shared cache.
        cache = "private, no-store"
    else:
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path, headers={"Cache-Control": cache})


async def _proof_visible(db: AsyncSession, media_id: uuid.UUID, current_user: User | None):
    """(media, visible) for the by-UUID proof reads, or None if no such row on a block.

    Same rule as S-8 / S-17: a row on a private block, or on an entity that
    is not public+published, is visible to the entity owner only.
    """
    row = (
        await db.execute(
            select(Media, Block.is_public, Business.is_public, Business.is_published, Business.owner_id)
            .join(Block, Media.block_id == Block.id)
            .join(Business, Block.business_id == Business.id)
            .where(Media.id == media_id)
        )
    ).one_or_none()
    if row is None:
        return None
    media, block_public, entity_public, entity_published, owner_id = row
    is_owner = current_user is not None and owner_id == current_user.id
    return media, is_owner or bool(block_public and entity_public and entity_published)


@router.get("/{media_id}/verify", response_model=MediaVerifyResponse)
async def verify_media(
    media_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
) -> dict:
    # Same visibility as proof.ots and the other by-UUID reads (S-8 / S-17;
    # 1.40, 6.8 QA finding 14): a row on a private block or a private /
    # unpublished entity is the owner's only. Everyone else — like an unknown
    # id or a row on no block — gets 404, so a guessed UUID confirms nothing.
    seen = await _proof_visible(db, media_id, current_user)
    if seen is None or not seen[1]:
        raise HTTPException(status_code=404, detail="Media not found")
    media = seen[0]

    # Gate on the config flag, not just the stored column: real C2PA
    # verification isn't implemented yet (known-issues §6.8), so a historical
    # True row must not be served as "verified" until task B lands.
    c2pa_verified = media.c2pa_verified and settings.c2pa_verification_enabled

    return {
        "media_id": media.id,
        "c2pa_verified": c2pa_verified,
        "c2pa_verified_at": media.uploaded_at if c2pa_verified else None,
        "device_signature_verified": media.device_signature_verified,
        "bitcoin_status": "confirmed" if media.bitcoin_confirmed else "pending",
        "bitcoin_block": media.bitcoin_block,
        "bitcoin_confirmed_at": media.bitcoin_confirmed_at if media.bitcoin_confirmed else None,
        "ots_proof_url": ots_proof_url(media),
    }


@router.get("/{media_id}/proof.ots")
async def get_media_ots_proof(
    media_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
) -> Response:
    """The media's OpenTimestamps proof as a standard detached `.ots` file (1.34).

    Check it with no trust in us: `ots verify -d <original_hash> <id>.ots`
    (or `ots verify -f <the file> <id>.ots`) against any Bitcoin node.

    Same visibility as the other by-UUID reads (S-8 / S-17): a media row on a
    private block, or on an entity that is not public+published, is
    owner-only. Everyone else gets 404 — as for an unknown id or a row with no
    confirmed proof — so a guessed UUID confirms nothing.
    """
    seen = await _proof_visible(db, media_id, current_user)
    if seen is None or not seen[1]:
        raise HTTPException(status_code=404, detail="Proof not found")
    media = seen[0]
    # Pending, or bytes that don't package: never serve a file that would
    # fail `ots verify` (and ots_proof_url never emitted a link to it).
    content = detached_ots(media.bitcoin_proof, media.original_hash) if media.bitcoin_confirmed else None
    if content is None:
        raise HTTPException(status_code=404, detail="Proof not found")
    return Response(
        content=content,
        media_type="application/vnd.opentimestamps.ots",
        headers={"Content-Disposition": f'attachment; filename="{media.id}.ots"'},
    )


@router.delete("/{media_id}", status_code=204)
async def delete_media(
    media_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    from app.models.block import Block

    result = await db.execute(
        select(Media)
        .join(Block, Media.block_id == Block.id)
        .join(Business, Block.business_id == Business.id)
        .where(Media.id == media_id)
    )
    media = result.scalar_one_or_none()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")

    block_result = await db.execute(
        select(Business.owner_id)
        .join(Block, Business.id == Block.business_id)
        .where(Block.id == media.block_id)
    )
    owner_id = block_result.scalar_one_or_none()
    if owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not your media")

    storage_url = media.storage_url
    block_id = media.block_id
    await db.delete(media)
    # 1.38: deleting the only confirmed capture can lower the level.
    business_id = (
        await db.execute(select(Block.business_id).where(Block.id == block_id))
    ).scalar_one_or_none()
    if business_id:
        await recompute_level_by_id(db, business_id)
    # Commit first: the file goes only once the row is durably gone, so a
    # failed delete never loses the bytes of media that still exists (S-36).
    await db.commit()
    await media_files.unlink_unreferenced(db, [storage_url])


# ── Device registration (QR token flow) ──────────────────────────────────────


@devices_router.get("", response_model=DeviceListResponse)
async def list_devices(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """
    Paired-status for the caller's business — what `/profile` and the
    `/claim` onboarding step poll to show "Camera linked" instead of always
    "Connect Camera", regardless of what actually happened in the Pi CAM app.
    """
    result = await db.execute(
        select(Business).where(Business.owner_id == current_user.id).limit(1)
    )
    business = result.scalar_one_or_none()
    if not business:
        return {"paired": False, "devices": []}

    # Revoked devices are returned too (with `revoked_at` set) so the UI can
    # show state honestly; only live ones count towards `paired`.
    devices = (
        await db.execute(
            select(Device)
            .where(Device.business_id == business.id)
            .order_by(Device.registered_at.desc())
        )
    ).scalars().all()

    return {
        "paired": any(d.is_active and d.revoked_at is None for d in devices),
        "devices": [
            {
                "id": d.id,
                "label": d.label,
                "registered_at": d.registered_at,
                "revoked_at": d.revoked_at,
            }
            for d in devices
        ],
    }


@devices_router.delete("/{device_id}", response_model=DeviceRevokeResponse)
async def revoke_device(
    device_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """
    Owner-side revocation (1.25): kills the device's X-Device-Api-Key for good.
    Same owner check as `_get_owned_business` — a device that isn't yours is
    indistinguishable from one that doesn't exist (404, no existence oracle).
    Idempotent: revoking twice returns the original `revoked_at`.
    """
    result = await db.execute(
        select(Device, Business.owner_id)
        .join(Business, Device.business_id == Business.id)
        .where(Device.id == device_id)
    )
    row = result.one_or_none()
    if not row or row[1] != current_user.id:
        raise HTTPException(status_code=404, detail="Device not found")
    device = row[0]
    _revoke_device(db, device, source="owner")
    await db.flush()
    return {"device_id": device.id, "revoked_at": device.revoked_at}


@devices_router.post("/self-revoke", response_model=DeviceRevokeResponse)
async def self_revoke_device(
    device: Device = Depends(_get_device),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Device-side revocation (1.25) — what the Pi CAM app's "Unlink" calls
    before wiping its local keys. The phone has no owner JWT, only its own
    X-Device-Api-Key, and that key identifies exactly one device, so by
    construction it can only ever revoke itself (no id in the path or body
    to get wrong). Kept as its own route rather than a second auth mode on
    `DELETE /devices/{id}` so the owner route's auth model stays
    single-scheme and the device route stays symmetric with `/register`.
    """
    _revoke_device(db, device, source="device")
    await db.flush()
    return {"device_id": device.id, "revoked_at": device.revoked_at}


@devices_router.post("/generate-token", response_model=QRTokenResponse)
async def generate_registration_token(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    redis=Depends(get_redis),
) -> dict:
    """
    Called from tetapi.dev by an authenticated user.
    Returns a short-lived token that Pi CAM scans as a QR code.
    """
    result = await db.execute(
        select(Business).where(Business.owner_id == current_user.id).limit(1)
    )
    business = result.scalar_one_or_none()
    if not business:
        raise HTTPException(status_code=400, detail="No business found — create one first")

    token = secrets.token_urlsafe(32)
    payload = json.dumps({
        "business_id": str(business.id),
        "entity_name": business.name,
        "entity_slug": business.slug,
        "user_id": str(current_user.id),
    })
    await redis.setex(f"cam_reg:{token}", _TOKEN_TTL, payload)

    return {
        "token": token,
        "entity_id": str(business.id),
        "entity_name": business.name,
        "expires_in": _TOKEN_TTL,
    }


@devices_router.post("/register", response_model=DeviceRegisterResponse)
async def register_device(
    payload: DeviceRegisterRequest,
    db: AsyncSession = Depends(get_db),
    redis=Depends(get_redis),
) -> dict:
    """
    Called by Pi CAM after scanning the QR code.
    No JWT required — authenticated via short-lived registration token.
    """
    if not device_signature_service.is_valid_device_public_key(payload.device_public_key):
        raise HTTPException(
            status_code=400,
            detail="device_public_key must be a real SPKI/PEM ECDSA P-256 public key",
        )

    raw = await redis.get(f"cam_reg:{payload.registration_token}")
    if not raw:
        raise HTTPException(status_code=400, detail="Invalid or expired registration token")

    token_data = json.loads(raw)
    business_id = uuid.UUID(token_data["business_id"])
    entity_name = token_data["entity_name"]
    entity_slug = token_data.get("entity_slug")

    # Idempotent: same fingerprint → update public key and reactivate
    existing = await db.execute(
        select(Device).where(Device.device_fingerprint == payload.device_fingerprint)
    )
    device = existing.scalar_one_or_none()

    if device and device.business_id != business_id:
        # 1.37: the fingerprint is not a secret (Pi CAM derives it from the
        # public key), and this branch used to hand back the existing
        # device's live api_key to whoever presented it with a QR token for
        # *any* entity — i.e. take over another owner's paired camera and
        # upload into their "Pi CAM Captures" block. A live device stays with
        # its entity; one its owner (or the device itself) revoked may move
        # to the entity whose owner minted this token.
        if device.revoked_at is None and device.is_active and device.api_key:
            raise HTTPException(
                status_code=409,
                detail="This device is paired to another entity — unlink it there first",
            )
        device.business_id = business_id

    if device:
        device.device_public_key = payload.device_public_key
        device.is_active = True
        # A revoked device re-pairing (fresh QR from the owner's session) gets
        # a brand-new key — the old one was erased on revocation (1.25).
        if device.revoked_at is not None or not device.api_key:
            device.api_key = f"pk_live_{secrets.token_urlsafe(32)}"
            device.revoked_at = None
        await db.flush()
    else:
        api_key = f"pk_live_{secrets.token_urlsafe(32)}"
        device = Device(
            business_id=business_id,
            label=payload.label,
            device_fingerprint=payload.device_fingerprint,
            device_public_key=payload.device_public_key,
            api_key=api_key,
        )
        db.add(device)
        try:
            await db.flush()
        except IntegrityError:
            # Race condition: another request inserted same fingerprint first
            await db.rollback()
            result2 = await db.execute(
                select(Device).where(Device.device_fingerprint == payload.device_fingerprint)
            )
            device = result2.scalar_one()

    # One-time token — consume it
    await redis.delete(f"cam_reg:{payload.registration_token}")

    # Fetch slug if not in token (backward compat: old tokens lack entity_slug)
    if not entity_slug:
        biz = (await db.execute(select(Business).where(Business.id == business_id))).scalar_one_or_none()
        entity_slug = biz.slug if biz else None

    return {
        "device_id": device.id,
        "api_key": device.api_key,
        "entity_id": str(business_id),
        "entity_name": entity_name,
        "entity_slug": entity_slug,
        "registered_at": device.registered_at,
    }
