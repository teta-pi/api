"""1.40 — agent payloads carry an absolute media_url (6.8 QA 12).

`GET /businesses/by-slug/{slug}/public` and `GET /businesses/{id}/preview`
gave `media_url` as the stored `/media/local/…` path. That path is relative
to the API's `/api/v1` mount: resolved against the API host it 404s
(`https://api.tetapi.dev/media/local/…`). Both now emit the full URL, built
from `settings.api_url` (the 1.23 rule: never a hardcoded host). The owner's
/preview link is also signed, because it may point at a private file (1.40 #14).
"""

import uuid
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from app.api.routes import businesses as biz_route
from app.core.config import settings
from app.services import media_files

PATH = "/media/local/a295deadbeef/capture.jpg"


def _entity(owner_id=None):
    media = SimpleNamespace(
        type="photo", storage_url=PATH, original_hash="ab" * 32, c2pa_verified=False,
        c2pa_signer=None, device_signature_verified=True, captured_at=None,
        bitcoin_confirmed=True, bitcoin_block=972609,
    )
    s3 = SimpleNamespace(**{**vars(media), "storage_url": "https://cdn.example/x.jpg"})
    return SimpleNamespace(
        id=uuid.uuid4(), owner_id=owner_id or uuid.uuid4(), entity_type="person", name="tetakta",
        slug="tetakta", description=None, country=None, registry_id=None, registry_status="not_found",
        registry_data=None, verification_level="partial", is_public=True, is_published=True,
        agent_endpoint=None, agent_endpoint_verified=False, claim_status="self_registered",
        legal_entity_id=None, created_at=datetime(2026, 7, 4),
        blocks=[SimpleNamespace(is_public=True, order=0, title="Pi CAM Captures", description=None,
                                kind="device", media=[media, s3])],
    )


class _Rows:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _Db:
    def __init__(self, entity):
        self.entity = entity

    async def execute(self, _stmt):
        return _Rows(self.entity)


def _urls(out):
    return [m["media_url"] for b in out["blocks"] for m in b["media"]]


@pytest.mark.asyncio
async def test_by_slug_public_media_url_is_absolute(monkeypatch):
    monkeypatch.setattr(settings, "api_url", "https://api.example.test/")
    out = await biz_route.public_profile_by_slug("tetakta", db=_Db(_entity()))
    assert _urls(out) == [
        "https://api.example.test/api/v1" + PATH,
        "https://cdn.example/x.jpg",  # already absolute: untouched
    ]


@pytest.mark.asyncio
async def test_preview_media_url_is_absolute_for_anonymous(monkeypatch):
    monkeypatch.setattr(settings, "api_url", "https://api.example.test")
    e = _entity()
    out = await biz_route.agent_preview(e.id, db=_Db(e), current_user=None)
    assert _urls(out)[0] == "https://api.example.test/api/v1" + PATH


@pytest.mark.asyncio
async def test_preview_media_url_is_absolute_and_signed_for_the_owner(monkeypatch):
    monkeypatch.setattr(settings, "api_url", "https://api.example.test")
    owner = SimpleNamespace(id=uuid.uuid4())
    e = _entity(owner.id)
    url = _urls(await biz_route.agent_preview(e.id, db=_Db(e), current_user=owner))[0]
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://api.example.test/api/v1" + PATH
    q = parse_qs(parts.query)
    assert media_files.signature_valid(PATH, int(q["exp"][0]), q["sig"][0])


def test_absolute_url_passes_through_non_local():
    assert media_files.absolute_url(None) is None
    assert media_files.absolute_url("local://tetapi-media/x/y") == "local://tetapi-media/x/y"
