"""1.39 — the Pi CAM device block is identified by `blocks.kind`, not by title
(6.8 QA finding 5, infra docs/known-issues.md §6.8).

  (a) its first creation is allowance-checked: 402 with the POST /blocks body;
  (b) renaming a block to "Pi CAM Captures" no longer forges device_upload;
  (c) the lookup is by kind, one row per entity (partial unique index), and a
      lost creation race reuses the winner instead of failing.

Unit-level like test_c2pa_gating.py / test_block_quota.py: route functions are
called directly with a stub session, no Postgres. The migration itself is
checked by source + revision chain, as with 019.
"""

import importlib.util
import pathlib
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from app.api.routes import blocks as blocks_route
from app.api.routes import media as media_route
from app.core.config import settings
from app.models.block import BLOCK_KIND_DEVICE, BLOCK_KIND_USER, Block
from app.models.device import Device
from app.schemas.block import BlockCreate, BlockUpdate

ROOT = pathlib.Path(__file__).resolve().parent.parent
VERSIONS = ROOT / "alembic" / "versions"


class _Result:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row

    def scalar_one(self):
        return self._row


class _Savepoint:
    def __init__(self, session) -> None:
        self.session = session

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _StubSession:
    """Queued rows per execute() in call order; records statements and adds.
    `flush_error` makes the first flush inside a savepoint raise it (a lost
    race on uq_blocks_device_per_business)."""

    def __init__(self, *rows, flush_error: Exception | None = None) -> None:
        self.rows = list(rows)
        self.added: list = []
        self.statements: list = []
        self.flush_error = flush_error

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _Result(self.rows.pop(0) if self.rows else None)

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        if self.flush_error is not None:
            err, self.flush_error = self.flush_error, None
            raise err

    async def refresh(self, obj, attrs=None) -> None:
        pass

    def begin_nested(self):
        return _Savepoint(self)


class _FakeUpload:
    filename = "capture.jpg"
    content_type = "image/jpeg"

    async def read(self, size: int = -1) -> bytes:
        return b"\xff\xd8 jpeg bytes"


def _device() -> Device:
    return Device(
        id=uuid.uuid4(),
        business_id=uuid.uuid4(),
        label="Pi CAM",
        device_fingerprint=f"fp-{uuid.uuid4().hex}",
        device_public_key="-----BEGIN PUBLIC KEY-----",
        api_key=f"pk_live_{uuid.uuid4().hex}",
        is_active=True,
        registered_at=datetime.now(timezone.utc),
        revoked_at=None,
    )


def _block(kind: str, title: str = "Pi CAM Captures") -> Block:
    return Block(
        id=uuid.uuid4(),
        business_id=uuid.uuid4(),
        title=title,
        description=None,
        order=0,
        is_public=True,
        verification_status="unverified",
        kind=kind,
        created_at=datetime.now(timezone.utc),
        media=[],
    )


async def _upload(dev: Device, db: _StubSession) -> dict:
    return await media_route.device_upload_media(
        file=_FakeUpload(),
        manifest_json=None,
        captured_at=None,
        content_signature=None,
        signature_alg=None,
        device=dev,
        db=db,
    )


@pytest.fixture
def saved(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr(media_route.submit_bitcoin_timestamp, "delay", lambda *a, **k: None)
    monkeypatch.setattr(
        media_route, "_save_local", lambda content, filename: calls.append(filename) or "local://x"
    )
    return calls


def _where_sql(stmt) -> str:
    return str(stmt.whereclause.compile(compile_kwargs={"literal_binds": True}))


# ── (a) allowance on first creation ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_first_device_block_over_allowance_is_402_and_writes_nothing(saved) -> None:
    dev = _device()
    used = settings.included_block_allowance
    db = _StubSession(None, used, 0)  # no device block; used == allowance; 0 granted

    with pytest.raises(HTTPException) as exc:
        await _upload(dev, db)

    assert exc.value.status_code == 402
    detail = exc.value.detail
    assert detail["remaining"] == 0
    assert detail["used"] == used
    assert detail["allowance"] == settings.included_block_allowance
    assert detail["packs_url"] == blocks_route.packs_url(dev.business_id)
    assert detail["next_pack"]["source"] == "pack_10"
    assert db.added == []  # no block, no media
    assert saved == []  # no orphan file on disk


@pytest.mark.asyncio
async def test_device_402_body_matches_post_blocks_402() -> None:
    business_id = uuid.uuid4()
    used = settings.included_block_allowance

    with pytest.raises(HTTPException) as dev_exc:
        await media_route._get_or_create_device_block(_StubSession(None, used, 0), business_id)
    with pytest.raises(HTTPException) as user_exc:
        await blocks_route.ensure_block_capacity(_StubSession(used, 0), business_id)

    assert dev_exc.value.status_code == user_exc.value.status_code == 402
    assert dev_exc.value.detail == user_exc.value.detail


@pytest.mark.asyncio
async def test_first_device_block_under_allowance_is_created_as_kind_device(saved) -> None:
    dev = _device()
    db = _StubSession(None, 3, 0)

    await _upload(dev, db)

    (block,) = [o for o in db.added if isinstance(o, Block)]
    assert block.kind == BLOCK_KIND_DEVICE
    assert block.business_id == dev.business_id
    assert block.is_public is True
    assert saved == ["capture.jpg"]


@pytest.mark.asyncio
async def test_existing_device_block_is_reused_even_at_cap(saved) -> None:
    """Uploads into the existing device block add media, not blocks, so a
    full allowance must not stop the camera."""
    dev = _device()
    existing = _block(BLOCK_KIND_DEVICE)
    db = _StubSession(existing)  # found → no usage/allowance query at all

    await _upload(dev, db)

    assert not [o for o in db.added if isinstance(o, Block)]
    (media,) = db.added
    assert media.block_id == existing.id
    assert len(db.statements) == 1


# ── (b) provenance is the kind, not the title ───────────────────────────────


def test_renamed_user_block_is_not_device_upload() -> None:
    forged = _block(BLOCK_KIND_USER, title="Pi CAM Captures")
    forged.media = [_media_row(forged)]
    out = blocks_route._block_out(forged)
    assert out.media[0].device_upload is False


def test_device_block_keeps_device_upload_after_rename() -> None:
    real = _block(BLOCK_KIND_DEVICE, title="Holiday photos")
    real.media = [_media_row(real)]
    out = blocks_route._block_out(real)
    assert out.media[0].device_upload is True


def test_kind_is_not_writable_through_block_schemas() -> None:
    assert "kind" not in BlockCreate.model_fields
    assert "kind" not in BlockUpdate.model_fields
    payload = BlockUpdate.model_validate({"title": "Pi CAM Captures", "kind": "device"})
    assert "kind" not in payload.model_dump(exclude_none=True)


def test_no_route_infers_device_provenance_from_the_title() -> None:
    for path in (ROOT / "app").rglob("*.py"):
        src = path.read_text()
        assert 'title == "Pi CAM Captures"' not in src, path
        assert "Block.title ==" not in src, path


def _media_row(block: Block):
    from app.models.media import Media

    return Media(
        id=uuid.uuid4(),
        block_id=block.id,
        type="image",
        storage_url="local://x",
        original_hash="0" * 64,
        c2pa_verified=False,
        c2pa_signer=None,
        device_signature_verified=True,
        bitcoin_confirmed=False,
        bitcoin_block=None,
        uploaded_at=datetime.now(timezone.utc),
    )


# ── (c) deterministic lookup, one device block per entity ───────────────────


@pytest.mark.asyncio
async def test_lookup_filters_by_kind_not_title(saved) -> None:
    dev = _device()
    db = _StubSession(_block(BLOCK_KIND_DEVICE))

    await _upload(dev, db)

    where = _where_sql(db.statements[0])
    assert "blocks.kind = 'device'" in where
    assert "title" not in where


@pytest.mark.asyncio
async def test_lost_creation_race_reuses_the_winning_block(saved) -> None:
    dev = _device()
    winner = _block(BLOCK_KIND_DEVICE)
    race = IntegrityError("INSERT", {}, Exception("uq_blocks_device_per_business"))
    # find → none; used 0; granted 0; flush raises; re-find → winner
    db = _StubSession(None, 0, 0, winner, flush_error=race)

    await _upload(dev, db)

    media = db.added[-1]
    assert media.block_id == winner.id


@pytest.mark.asyncio
async def test_integrity_error_without_a_winner_propagates() -> None:
    race = IntegrityError("INSERT", {}, Exception("something else"))
    db = _StubSession(None, 0, 0, None, flush_error=race)
    with pytest.raises(IntegrityError):
        await media_route._get_or_create_device_block(db, uuid.uuid4())


# ── Migration 020 ───────────────────────────────────────────────────────────


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, VERSIONS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_migration_020_follows_019() -> None:
    m = _load("020_block_kind_device")
    assert (m.revision, m.down_revision) == ("020", "019")


def test_migration_020_unique_device_block_and_media_untouched() -> None:
    src = (VERSIONS / "020_block_kind_device.py").read_text()
    assert '"uq_blocks_device_per_business"' in src
    assert "unique=True" in src
    assert "kind = 'device'" in src
    assert "ck_blocks_kind" in src
    # Backfill picks ONE block per entity deterministically …
    assert "DISTINCT ON (b.business_id)" in src
    assert "b.created_at ASC" in src and "b.id ASC" in src
    # … only for entities that actually have a paired device …
    assert "FROM devices d WHERE d.business_id = b.business_id" in src
    # … and writes blocks only, never media rows.
    assert "UPDATE media" not in src and "INSERT INTO media" not in src


# ── (b') no hand upload into the device block ───────────────────────────────


@pytest.mark.asyncio
async def test_owner_hand_upload_into_device_block_is_409_and_writes_nothing(tmp_path, monkeypatch) -> None:
    """`device_upload` is derived from the block's kind, so POST /media/upload
    (JWT, any file) must not be able to put media there — not even the
    owner's own. Driven through the ASGI app like test_upload_ownership.py."""
    from tests import test_upload_ownership as up

    from app.models.media import Media
    from app.services import media_files

    monkeypatch.setattr(media_files, "UPLOAD_DIR", tmp_path)
    ots: list = []
    monkeypatch.setattr(media_route.submit_bitcoin_timestamp, "delay", lambda *a: ots.append(a))

    owner = up._User()
    business, block = up._entity(owner)
    block.kind = BLOCK_KIND_DEVICE
    db = up._StubSession(block, business)

    r = await up._post_upload(db, owner, block.id)

    assert r.status_code == 409, r.text
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []
    assert not any(isinstance(o, Media) for o in db.added)
    assert ots == []
