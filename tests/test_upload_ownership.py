"""1.37 — media upload ownership + size cap; device re-pair takeover.

6.8 QA found that `POST /media/upload` took `block_id` from the form and never
checked who owned the block: any signed-up account could attach a file to any
entity's block (it was then hashed, OTS-anchored and shown on that entity's
profile and proof). These tests drive the real route through the ASGI app
(multipart parsing included) with the DB and auth dependencies overridden by
stubs — no Postgres/Redis, so they run on the CI runner — over a tmp
`UPLOAD_DIR`, so "no file written" is checked on disk, not on a mock.

Covered:
  * missing block → 404, someone else's block → 403, own block → 200;
  * on 404/403 nothing is written to disk and nothing is queued for OTS;
  * an upload over `max_media_upload_bytes` → 413, nothing written;
  * `/devices/register` with a live device's fingerprint and a QR token for a
    different entity → 409, and the device's api_key is not returned.
"""

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

from app.api.deps import get_current_user
from app.api.routes import media as media_route
from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models.block import Block
from app.models.business import Business
from app.models.device import Device
from app.models.media import Media
from app.schemas.media import DeviceRegisterRequest
from app.services import media_files


class _Result:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row


class _StubSession:
    """execute() returns the queued rows in call order; add/flush recorded."""

    def __init__(self, *rows) -> None:
        self.rows = list(rows)
        self.added: list = []

    async def execute(self, _stmt):
        return _Result(self.rows.pop(0) if self.rows else None)

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


class _User:
    def __init__(self) -> None:
        self.id = uuid.uuid4()
        self.email = f"{self.id.hex[:8]}@example.test"
        self.role = "user"


@pytest.fixture
def upload_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(media_files, "UPLOAD_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def ots_calls(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr(
        media_route.submit_bitcoin_timestamp, "delay", lambda *a: calls.append(a)
    )
    return calls


def _files_on_disk(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


def _entity(owner: _User) -> tuple[Business, Block]:
    business = Business(id=uuid.uuid4(), owner_id=owner.id, name="Acme", slug="acme")
    block = Block(id=uuid.uuid4(), business_id=business.id, title="Work", is_public=True)
    return business, block


async def _post_upload(db: _StubSession, user: _User, block_id: uuid.UUID, body: bytes = b"photo"):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(
                "/api/v1/media/upload",
                data={"block_id": str(block_id), "type": "image"},
                files={"file": ("capture.jpg", body, "image/jpeg")},
            )
    finally:
        app.dependency_overrides.clear()


# ── POST /media/upload ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_upload_to_someone_elses_block_is_403_and_writes_nothing(upload_dir, ots_calls) -> None:
    owner, intruder = _User(), _User()
    business, block = _entity(owner)
    db = _StubSession(block, business)

    r = await _post_upload(db, intruder, block.id)

    assert r.status_code == 403
    assert _files_on_disk(upload_dir) == []
    assert not any(isinstance(o, Media) for o in db.added)
    assert ots_calls == []


@pytest.mark.asyncio
async def test_upload_to_missing_block_is_404_and_writes_nothing(upload_dir, ots_calls) -> None:
    db = _StubSession(None)

    r = await _post_upload(db, _User(), uuid.uuid4())

    assert r.status_code == 404
    assert _files_on_disk(upload_dir) == []
    assert not any(isinstance(o, Media) for o in db.added)
    assert ots_calls == []


@pytest.mark.asyncio
async def test_owner_upload_to_own_block_is_200(upload_dir, ots_calls) -> None:
    owner = _User()
    business, block = _entity(owner)
    db = _StubSession(block, business)

    r = await _post_upload(db, owner, block.id, body=b"real photo bytes")

    assert r.status_code == 200, r.text
    media = [o for o in db.added if isinstance(o, Media)]
    assert len(media) == 1 and media[0].block_id == block.id
    assert len(_files_on_disk(upload_dir)) == 1
    assert len(ots_calls) == 1


@pytest.mark.asyncio
async def test_owner_upload_to_own_private_block_is_200(upload_dir, ots_calls) -> None:
    # A private block is still the owner's to fill; visibility gates reads only.
    owner = _User()
    business, block = _entity(owner)
    block.is_public = False
    db = _StubSession(block, business)

    r = await _post_upload(db, owner, block.id)

    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_oversize_upload_is_413_and_writes_nothing(upload_dir, ots_calls, monkeypatch) -> None:
    monkeypatch.setattr(settings, "max_media_upload_bytes", 16)
    owner = _User()
    business, block = _entity(owner)
    db = _StubSession(block, business)

    r = await _post_upload(db, owner, block.id, body=b"x" * 17)

    assert r.status_code == 413
    assert _files_on_disk(upload_dir) == []
    assert ots_calls == []


@pytest.mark.asyncio
async def test_read_capped_stops_at_cap_even_without_a_size() -> None:
    class _NoSizeUpload:
        size = None

        def __init__(self) -> None:
            self.asked: list[int] = []

        async def read(self, size: int = -1) -> bytes:
            self.asked.append(size)
            return b"x" * size

    upload = _NoSizeUpload()
    with pytest.raises(HTTPException) as exc:
        await media_route._read_capped(upload)
    assert exc.value.status_code == 413
    assert upload.asked == [settings.max_media_upload_bytes + 1]


# ── POST /devices/register: no takeover of a live device by fingerprint ──────


class _Redis:
    def __init__(self, token: str, payload: dict) -> None:
        self.store = {f"cam_reg:{token}": json.dumps(payload)}

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, key):
        self.store.pop(key, None)


def _device(business_id: uuid.UUID, **kw) -> Device:
    d = Device(
        id=uuid.uuid4(),
        business_id=business_id,
        label="Pi CAM",
        device_fingerprint="fp-known-from-public-key",
        device_public_key="-----BEGIN PUBLIC KEY-----victim",
        api_key="pk_live_victims_live_key",
        is_active=True,
        registered_at=datetime.now(timezone.utc),
        revoked_at=None,
    )
    for k, v in kw.items():
        setattr(d, k, v)
    return d


def _register(token: str) -> DeviceRegisterRequest:
    return DeviceRegisterRequest.model_construct(
        registration_token=token,
        device_fingerprint="fp-known-from-public-key",
        device_public_key="-----BEGIN PUBLIC KEY-----attacker",
        label="Pi CAM",
    )


@pytest.mark.asyncio
async def test_register_live_device_of_another_entity_is_409(monkeypatch) -> None:
    monkeypatch.setattr(
        media_route.device_signature_service, "is_valid_device_public_key", lambda _k: True
    )
    victim_entity, attacker_entity = uuid.uuid4(), uuid.uuid4()
    device = _device(victim_entity)
    redis = _Redis("tok", {"business_id": str(attacker_entity), "entity_name": "Mine", "entity_slug": "mine"})

    with pytest.raises(HTTPException) as exc:
        await media_route.register_device(_register("tok"), db=_StubSession(device), redis=redis)

    assert exc.value.status_code == 409
    assert "pk_live_victims_live_key" not in str(exc.value.detail)
    assert device.business_id == victim_entity
    assert device.device_public_key.endswith("victim")
    assert device.api_key == "pk_live_victims_live_key"


@pytest.mark.asyncio
async def test_register_revoked_device_moves_to_new_entity_with_fresh_key(monkeypatch) -> None:
    monkeypatch.setattr(
        media_route.device_signature_service, "is_valid_device_public_key", lambda _k: True
    )
    old_entity, new_entity = uuid.uuid4(), uuid.uuid4()
    device = _device(
        old_entity, api_key=None, is_active=False, revoked_at=datetime.now(timezone.utc)
    )
    redis = _Redis("tok", {"business_id": str(new_entity), "entity_name": "New", "entity_slug": "new"})

    out = await media_route.register_device(_register("tok"), db=_StubSession(device), redis=redis)

    assert device.business_id == new_entity
    assert out["entity_id"] == str(new_entity)
    assert out["api_key"].startswith("pk_live_") and device.revoked_at is None
