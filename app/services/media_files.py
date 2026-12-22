"""Local upload files and the DB rows that own them (1.35, security S-36).

Every uploaded file lives at `UPLOAD_DIR/<file_id>/<name>` and is served at
`/media/local/<file_id>/<name>`. Exactly two columns may reference such a URL:
`media.storage_url` and `users.avatar_url`. Before 1.35 deleting a row left the
file on disk and the serve route answered from disk without asking the DB, so
"deleted" media stayed public forever.

The rules now:
  * a file is served only while a row references its exact URL
    (`is_referenced`) — so a file orphaned for any reason (failed unlink, a
    crash between save and commit, old residue) is 404, not public;
  * every path that drops a reference calls `unlink_unreferenced` AFTER its
    DB commit, so a rolled-back delete never loses the file. A file whose URL
    is still referenced by any row is never touched;
  * a failed unlink is retried, then logged at ERROR with the path; the file
    is already unservable, and the owner-run orphan sweep
    (`boots/tools/sweep-upload-orphans-1.35.sh`) is the backstop.
"""

import asyncio
import hashlib
import hmac
import logging
import os
import time
import uuid
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import quote

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.block import Block
from app.models.business import Business
from app.models.media import Media
from app.models.user import User

logger = logging.getLogger(__name__)

# Local filesystem storage fallback (used when S3/MinIO is not configured).
# Read at call time (not bound into callers) so tests can point it at tmp.
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "/opt/tetapi/uploads"))

LOCAL_PREFIX = "/media/local/"
UNLINK_ATTEMPTS = 3
_RETRY_DELAY_S = 0.2


async def read_capped(file, cap: int) -> bytes:
    """The upload's bytes, or 413 if it is over `cap` bytes (1.37 / 1.37b).

    Starlette has already spooled the multipart body (nginx caps it at 50M),
    but a bare `file.read()` pulls all of it into memory before any size
    check. Check the spooled size first, then read at most cap+1 bytes so a
    missing/lying size can't get past either.
    """
    from fastapi import HTTPException

    size = getattr(file, "size", None)
    if size is not None and size > cap:
        raise HTTPException(status_code=413, detail="File too large")
    content = await file.read(cap + 1)
    if len(content) > cap:
        raise HTTPException(status_code=413, detail="File too large")
    return content


def local_url(file_id: str, name: str) -> str:
    return f"{LOCAL_PREFIX}{file_id}/{name}"


def save_local(content: bytes, filename: str) -> str:
    """Save file to local disk, return storage URL."""
    try:
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        file_id = uuid.uuid4().hex
        safe_name = Path(filename).name or "file"
        dest = UPLOAD_DIR / file_id / safe_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        return local_url(file_id, safe_name)
    except Exception as e:
        logger.warning("Local storage failed: %s", e)
        return f"local://tetapi-media/{uuid.uuid4()}/{filename}"


def resolve(file_id: str, name: str) -> Path | None:
    """`UPLOAD_DIR/<file_id>/<name>`, or None if it escapes UPLOAD_DIR or is
    not exactly two levels below it (S-1 containment)."""
    base = UPLOAD_DIR.resolve()
    path = (base / file_id / name).resolve()
    if not path.is_relative_to(base) or path.parent.parent != base:
        return None
    return path


def path_for_url(storage_url: str | None) -> Path | None:
    """The on-disk path behind a `/media/local/<file_id>/<name>` URL, or None
    for anything else (S3, `local://` fallbacks, external URLs, garbage)."""
    if not storage_url or not storage_url.startswith(LOCAL_PREFIX):
        return None
    file_id, sep, name = storage_url[len(LOCAL_PREFIX):].partition("/")
    if not sep or not file_id or not name or "/" in name:
        return None
    return resolve(file_id, name)


# ── Visibility of a referenced file (1.40, 6.8 QA finding 14) ───────────────
#
# Referenced is not the same as public. A media file is public only when one
# of the rows that owns it sits on a public block of a public+published
# entity — the same S-8 / S-17 rule as the block, preview and proof reads.
# Otherwise the bytes are the owner's alone.
#
# The web shows images with a plain <img src>, which sends no bearer token,
# so the owner's own private photos would 404 in their cabinet. Owner-only
# responses therefore carry a signed link (`sign_url`): an HMAC over the exact
# path and an expiry, keyed off settings.secret_key. The expiry is rounded up
# to a 6-hour bucket so the URL stays the same (cacheable) within a window and
# lives 6–12 h. A signed link still needs a row that references the file: a
# deleted media row stops it at once (S-36).

SIGNED_URL_BUCKET_S = 6 * 3600


def _sign_key() -> bytes:
    # Derived, so a media-link signature can never double as any other token.
    return hashlib.sha256(b"tetapi-media-url:" + settings.secret_key.encode()).digest()


def _signature(storage_url: str, exp: int) -> str:
    msg = f"{storage_url}|{exp}".encode()
    return hmac.new(_sign_key(), msg, hashlib.sha256).hexdigest()[:32]


def _link_path(storage_url: str) -> str:
    """The stored path with its file name percent-encoded, so a name holding
    `#`, `?`, `%` or a space survives as one URL path segment. The route
    receives the decoded name, so signatures are made over the stored path."""
    file_id, _, name = storage_url[len(LOCAL_PREFIX):].partition("/")
    return f"{LOCAL_PREFIX}{file_id}/{quote(name, safe='')}"


def sign_url(storage_url: str, now: float | None = None) -> str:
    """`storage_url` (name encoded) plus `?exp=…&sig=…`, for a local file.
    Anything else (S3, external, `local://` fallbacks) is returned unchanged."""
    if path_for_url(storage_url) is None:
        return storage_url
    now = time.time() if now is None else now
    exp = (int(now) // SIGNED_URL_BUCKET_S + 2) * SIGNED_URL_BUCKET_S
    return f"{_link_path(storage_url)}?exp={exp}&sig={_signature(storage_url, exp)}"


def signature_valid(storage_url: str, exp: int | None, sig: str | None, now: float | None = None) -> bool:
    if exp is None or not sig:
        return False
    now = time.time() if now is None else now
    if exp < now:
        return False
    return hmac.compare_digest(_signature(storage_url, exp), sig)


def absolute_url(storage_url: str | None, signed: bool = False) -> str | None:
    """The full URL of a stored file (6.8 QA finding 12), signed if asked. A
    local path is relative to the API's `/api/v1` mount, which a client
    resolving it against the API host (or anything else) cannot guess. The
    host comes from settings.api_url, never a literal (1.23)."""
    if path_for_url(storage_url) is None:
        return storage_url
    link = sign_url(storage_url) if signed else _link_path(storage_url)
    return f"{settings.api_url.rstrip('/')}/api/v1{link}"


async def file_visible(db: AsyncSession, storage_url: str, user: User | None) -> bool:
    """May this caller fetch the file at `storage_url`? Assumes it exists.

    True for an avatar (public by design), for a media file with at least
    one owning row on a public block of a public+published entity, and for
    the owner of the entity a row belongs to. False otherwise, including for
    a file no row references (S-36) and for media on no block.
    """
    if (
        await db.execute(select(User.id).where(User.avatar_url == storage_url).limit(1))
    ).scalar_one_or_none() is not None:
        return True
    rows = (
        await db.execute(
            select(Block.is_public, Business.is_public, Business.is_published, Business.owner_id)
            .select_from(Media)
            .join(Block, Media.block_id == Block.id)
            .join(Business, Block.business_id == Business.id)
            .where(Media.storage_url == storage_url)
        )
    ).all()
    for block_public, entity_public, entity_published, owner_id in rows:
        if block_public and entity_public and entity_published:
            return True
        if user is not None and owner_id == user.id:
            return True
    return False


async def is_referenced(db: AsyncSession, storage_url: str) -> bool:
    """Does any row still own this exact URL? One indexed lookup per table
    (`ix_media_storage_url`, `ix_users_avatar_url`, migration 018)."""
    media_hit = (
        await db.execute(select(Media.id).where(Media.storage_url == storage_url).limit(1))
    ).scalar_one_or_none()
    if media_hit is not None:
        return True
    user_hit = (
        await db.execute(select(User.id).where(User.avatar_url == storage_url).limit(1))
    ).scalar_one_or_none()
    return user_hit is not None


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)
    try:
        path.parent.rmdir()  # the <file_id>/ dir; only ever holds this file
    except FileNotFoundError:
        pass


async def unlink_unreferenced(db: AsyncSession, storage_urls: Iterable[str | None]) -> list[str]:
    """Remove the files behind these URLs. Call only AFTER the commit that
    dropped their rows. Returns the URLs whose file could not be removed."""
    failed: list[str] = []
    for url in dict.fromkeys(u for u in storage_urls if u):
        path = path_for_url(url)
        if path is None:
            continue
        if await is_referenced(db, url):
            logger.warning("S-36: %s is still referenced by a row; file kept", url)
            continue
        for attempt in range(1, UNLINK_ATTEMPTS + 1):
            try:
                _remove(path)
                break
            except OSError as e:
                if attempt == UNLINK_ATTEMPTS:
                    logger.error(
                        "S-36: could not remove %s after %d attempts (%s). It is no "
                        "longer served (no row references it); the orphan sweep "
                        "will remove it.",
                        path, attempt, e,
                    )
                    failed.append(url)
                else:
                    await asyncio.sleep(_RETRY_DELAY_S * attempt)
    return failed
