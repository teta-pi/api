"""1.40 — files and /verify of private blocks/entities are owner-only (6.8 QA 14).

Before 1.40 `GET /media/local/{file_id}/{name}` checked only that some row
referenced the file (S-36), so the bytes of a private block, or of a private /
unpublished entity, were served to anyone holding the URL. `GET
/media/{id}/verify` had no visibility gate either. Both now follow the S-8 /
S-17 rule of the block, preview and proof reads: the owner sees their own,
everyone else gets 404 (not 403), and public files stay public.

The web loads images with a plain <img src> (no bearer token), so owner-only
responses carry a signed link; the file route accepts it while a row still
references the file. Unit-level like the rest of the suite (stub session, tmp
UPLOAD_DIR), so it runs on CI with no Postgres.
"""

import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from fastapi.responses import FileResponse

from app.api.routes import blocks as blocks_route
from app.api.routes import media as media_route
from app.models.block import Block
from app.models.media import Media
from app.services import media_files

DEMO_MEDIA_ID = uuid.UUID("ec3f627d-a865-4887-bba8-d50691d5a238")


class _User:
    def __init__(self) -> None:
        self.id = uuid.uuid4()


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def one_or_none(self):
        return self._value

    def all(self):
        return self._value


class _FileDb:
    """Answers the three lookups the file route makes: is the URL referenced
    (media / avatar), and the visibility rows of the media that own it."""

    def __init__(self, rows_by_url=None, avatar_urls=()) -> None:
        # url -> list of (block_public, entity_public, entity_published, owner_id)
        self.rows_by_url = dict(rows_by_url or {})
        self.avatar_urls = set(avatar_urls)

    async def execute(self, stmt):
        url = stmt.whereclause.right.value
        if len(stmt.selected_columns) == 4:
            return _Result(list(self.rows_by_url.get(url, [])))
        table = stmt.whereclause.left.table.name
        if table == "media":
            return _Result(uuid.uuid4() if self.rows_by_url.get(url) else None)
        return _Result(uuid.uuid4() if url in self.avatar_urls else None)


@pytest.fixture
def upload_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(media_files, "UPLOAD_DIR", tmp_path)
    return tmp_path


def _file() -> str:
    return media_files.save_local(b"\xff\xd8 bytes", "photo.jpg")


async def _get(url: str, db: _FileDb, user=None, exp=None, sig=None):
    file_id, _, name = url[len(media_files.LOCAL_PREFIX):].partition("/")
    return await media_route.serve_local_media(file_id, name, exp=exp, sig=sig, db=db, current_user=user)


async def _cache(url: str, db: _FileDb, user=None, exp=None, sig=None) -> str:
    return (await _get(url, db, user, exp, sig)).headers["cache-control"]


async def _status(url: str, db: _FileDb, user=None, exp=None, sig=None) -> int:
    try:
        resp = await _get(url, db, user, exp, sig)
    except HTTPException as e:
        return e.status_code
    assert isinstance(resp, FileResponse)
    return 200


def _sig_parts(signed: str) -> tuple[int, str]:
    q = parse_qs(urlsplit(signed).query)
    return int(q["exp"][0]), q["sig"][0]


PRIVATE_CASES = [
    {"block_public": False},
    {"entity_public": False},
    {"entity_published": False},
]


def _vis(owner_id, block_public=True, entity_public=True, entity_published=True):
    return (block_public, entity_public, entity_published, owner_id)


# ── the file route ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("case", PRIVATE_CASES)
async def test_private_file_is_404_for_others_and_200_for_the_owner(upload_dir, case):
    owner = _User()
    url = _file()
    db = _FileDb({url: [_vis(owner.id, **case)]})
    assert await _status(url, db) == 404
    assert await _status(url, db, _User()) == 404
    assert await _status(url, db, owner) == 200


@pytest.mark.asyncio
async def test_public_file_stays_public(upload_dir):
    url = _file()
    db = _FileDb({url: [_vis(uuid.uuid4())]})
    assert await _status(url, db) == 200
    assert await _status(url, db, _User()) == 200


@pytest.mark.asyncio
async def test_avatar_stays_public(upload_dir):
    url = _file()
    assert await _status(url, _FileDb(avatar_urls={url})) == 200


@pytest.mark.asyncio
async def test_file_shared_by_a_public_row_is_public(upload_dir):
    # Two rows own the same URL; one public row is enough.
    url = _file()
    db = _FileDb({url: [_vis(uuid.uuid4(), block_public=False), _vis(uuid.uuid4())]})
    assert await _status(url, db) == 200


@pytest.mark.asyncio
async def test_signed_link_serves_a_private_file_without_a_token(upload_dir):
    url = _file()
    db = _FileDb({url: [_vis(uuid.uuid4(), block_public=False)]})
    exp, sig = _sig_parts(media_files.sign_url(url))
    assert await _status(url, db, exp=exp, sig=sig) == 200


@pytest.mark.asyncio
async def test_bad_expired_or_foreign_signature_is_404(upload_dir):
    url, other = _file(), _file()
    db = _FileDb({url: [_vis(uuid.uuid4(), block_public=False)], other: [_vis(uuid.uuid4(), block_public=False)]})
    exp, sig = _sig_parts(media_files.sign_url(url))
    assert await _status(url, db, exp=exp, sig="0" * 32) == 404
    assert await _status(url, db, exp=exp + 1, sig=sig) == 404  # exp is signed
    o_exp, o_sig = _sig_parts(media_files.sign_url(other))
    assert await _status(url, db, exp=o_exp, sig=o_sig) == 404  # bound to the path
    old_exp, old_sig = _sig_parts(media_files.sign_url(url, now=0))
    assert await _status(url, db, exp=old_exp, sig=old_sig) == 404  # expired


@pytest.mark.asyncio
async def test_signed_link_dies_with_the_row(upload_dir):
    # S-36 still comes first: no referencing row, no file, signature or not.
    url = _file()
    exp, sig = _sig_parts(media_files.sign_url(url))
    assert await _status(url, _FileDb(), exp=exp, sig=sig) == 404


def test_signed_link_is_stable_within_a_window_and_lives_6_to_12_hours():
    url = "/media/local/abc/photo.jpg"
    t = 1_800_000_000
    bucket = media_files.SIGNED_URL_BUCKET_S
    start = t - t % bucket
    assert media_files.sign_url(url, now=start) == media_files.sign_url(url, now=start + bucket - 1)
    exp, _ = _sig_parts(media_files.sign_url(url, now=start))
    assert exp - start == 2 * bucket
    exp, _ = _sig_parts(media_files.sign_url(url, now=start + bucket - 1))
    assert exp - (start + bucket - 1) > bucket


def test_non_local_urls_are_not_signed():
    for url in ("https://cdn.example/x.jpg", "local://tetapi-media/x/y.jpg"):
        assert media_files.sign_url(url) == url


# ── GET /media/{id}/verify ───────────────────────────────────────────────────


def _media(media_id=None) -> Media:
    return Media(
        id=media_id or uuid.uuid4(), type="photo", storage_url="/media/local/a/b.jpg",
        original_hash="ab" * 32, c2pa_verified=False, device_signature_verified=True,
        bitcoin_confirmed=False, bitcoin_proof=None, bitcoin_block=None,
    )


class _RowDb:
    def __init__(self, row) -> None:
        self.row = row

    async def execute(self, _stmt):
        return _Result(self.row)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", PRIVATE_CASES)
async def test_verify_private_media_is_404_anon_and_200_owner(case):
    owner = _User()
    m = _media()
    row = (m, *_vis(owner.id, **case))
    for caller in (None, _User()):
        with pytest.raises(HTTPException) as exc:
            await media_route.verify_media(m.id, _RowDb(row), caller)
        assert exc.value.status_code == 404
    out = await media_route.verify_media(m.id, _RowDb(row), owner)
    assert out["media_id"] == m.id


@pytest.mark.asyncio
async def test_demo_media_stays_public():
    # ec3f627d sits on the public device block of the public entity tetakta.
    m = _media(DEMO_MEDIA_ID)
    out = await media_route.verify_media(m.id, _RowDb((m, *_vis(uuid.uuid4()))), None)
    assert out["media_id"] == DEMO_MEDIA_ID
    assert out["device_signature_verified"] is True


# ── owner responses carry signed links, public ones don't ────────────────────


def _block(is_public=True) -> Block:
    blk = Block(
        id=uuid.uuid4(), business_id=uuid.uuid4(), title="t", description=None, order=0,
        is_public=is_public, verification_status="unverified", kind="user",
        created_at=datetime.now(timezone.utc),
    )
    blk.media = [
        Media(
            id=uuid.uuid4(), type="photo", storage_url="/media/local/abc/photo.jpg",
            original_hash="ab" * 32, c2pa_verified=False, device_signature_verified=False,
            bitcoin_confirmed=False, bitcoin_block=None, uploaded_at=datetime.now(timezone.utc),
        )
    ]
    return blk


def test_block_out_signs_links_for_the_owner_only():
    blk = _block(is_public=False)
    owner_url = blocks_route._block_out(blk, owner_view=True).media[0].storage_url
    assert owner_url.startswith("/media/local/abc/photo.jpg?exp=")
    exp, sig = _sig_parts(owner_url)
    assert media_files.signature_valid("/media/local/abc/photo.jpg", exp, sig)
    assert blocks_route._block_out(blk).media[0].storage_url == "/media/local/abc/photo.jpg"


# ── review fixes: cache headers, encoded names ───────────────────────────────


@pytest.mark.asyncio
async def test_private_bytes_are_never_shared_cached(upload_dir):
    owner = _User()
    url = _file()
    db = _FileDb({url: [_vis(owner.id, block_public=False)]})
    assert await _cache(url, db, owner) == "private, no-store"
    exp, sig = _sig_parts(media_files.sign_url(url))
    assert await _cache(url, db, exp=exp, sig=sig) == "private, no-store"
    public = _file()
    assert await _cache(public, _FileDb({public: [_vis(owner.id)]})) == "public, max-age=300"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["shot#2.jpg", "a?b.png", "50% off.jpg", "фото.jpg"])
async def test_signed_link_survives_special_characters_in_the_name(upload_dir, name):
    from urllib.parse import unquote

    url = media_files.save_local(b"\xff\xd8", name)
    db = _FileDb({url: [_vis(uuid.uuid4(), block_public=False)]})
    signed = media_files.sign_url(url)
    parts = urlsplit(signed)
    assert "#" not in signed and parts.path.count("/") == url.count("/")
    # what the route receives: the decoded path segment and the query
    file_id, _, enc_name = parts.path[len(media_files.LOCAL_PREFIX):].partition("/")
    assert unquote(enc_name) == name
    exp, sig = _sig_parts(signed)
    resp = await media_route.serve_local_media(
        file_id, unquote(enc_name), exp=exp, sig=sig, db=db, current_user=None
    )
    assert isinstance(resp, FileResponse)
