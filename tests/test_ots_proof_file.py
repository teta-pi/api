"""1.34 — the public OTS proof link was dead (Pi CAM demo gate B).

Before: `GET /businesses/{id}/proof` emitted `https://teta-pi.io/proofs/<id>.ots`
(a domain that does not resolve) and `GET /media/{id}/verify` emitted
`https://tetapi.dev/proofs/<id>.ots` (404). No such file was ever written.

What prod actually stores in `media.bitcoin_proof` is a bare serialized OTS
`Timestamp` rooted at the file's SHA-256 — the standard detached `.ots` file is
that same Timestamp behind a header (magic, version, sha256 op, digest). So
the file is built on request from the stored bytes + `media.original_hash`
and served by `GET /media/{id}/proof.ots`; both call sites take their link
from one builder (`app.services.bitcoin.ots_proof_url`, rooted at
`settings.api_url`) that returns None rather than a link that would 404.

Unit-level like `test_device_revoke.py`: real `opentimestamps` objects, route
called directly with a stub session (no Postgres). The live check — every
emitted link 200, private row refused, `ots verify` on the demo media — is in
the PR.
"""

import hashlib
import io
import uuid

import pytest
from fastapi import HTTPException
from opentimestamps.core.notary import BitcoinBlockHeaderAttestation, PendingAttestation
from opentimestamps.core.op import OpAppend, OpSHA256
from opentimestamps.core.serialize import StreamDeserializationContext, StreamSerializationContext
from opentimestamps.core.timestamp import DetachedTimestampFile, Timestamp

from app.api.routes import media as media_route
from app.core.config import settings
from app.models.media import Media
from app.services import bitcoin as bitcoin_service

FILE_BYTES = b"pi cam capture"
DIGEST = hashlib.sha256(FILE_BYTES).digest()


def _stored_proof(confirmed: bool = True, digest: bytes = DIGEST) -> bytes:
    """The shape media.bitcoin_proof holds on prod: content_hash -> calendar
    nonce (OpAppend + OpSHA256) -> leaf with the calendar's pending attestation
    and, once upgraded, a Bitcoin block-header attestation."""
    ts = Timestamp(digest)
    leaf = ts.ops.add(OpAppend(bytes(range(8)))).ops.add(OpSHA256())
    leaf.attestations.add(PendingAttestation("https://alice.btc.calendar.opentimestamps.org"))
    if confirmed:
        leaf.attestations.add(BitcoinBlockHeaderAttestation(972609))
    buf = io.BytesIO()
    ts.serialize(StreamSerializationContext(buf))
    return buf.getvalue()


def _media(**kw) -> Media:
    defaults = dict(
        id=uuid.uuid4(),
        type="photo",
        storage_url="/media/local/x/capture.jpg",
        original_hash=DIGEST.hex(),
        bitcoin_proof=_stored_proof(),
        bitcoin_confirmed=True,
        bitcoin_block=972609,
    )
    defaults.update(kw)
    return Media(**defaults)


# ── detached_ots ─────────────────────────────────────────────────────────────


def test_detached_ots_is_a_standard_file_for_the_media_digest():
    out = bitcoin_service.detached_ots(_stored_proof(), DIGEST.hex())
    assert out is not None
    assert out.startswith(DetachedTimestampFile.HEADER_MAGIC)
    dtf = DetachedTimestampFile.deserialize(StreamDeserializationContext(io.BytesIO(out)))
    assert isinstance(dtf.file_hash_op, OpSHA256)
    assert dtf.file_digest == DIGEST
    heights = [a.height for _, a in dtf.timestamp.all_attestations() if isinstance(a, BitcoinBlockHeaderAttestation)]
    assert heights == [972609]


@pytest.mark.parametrize(
    ("proof", "digest_hex"),
    [
        (None, DIGEST.hex()),  # no proof
        (_stored_proof(), None),  # no digest to root it at
        (_stored_proof(confirmed=False), DIGEST.hex()),  # pending only: would fail `ots verify`
        (_stored_proof() + b"\x00", DIGEST.hex()),  # trailing bytes
        (b"\xff\x00garbage", DIGEST.hex()),  # not a timestamp
        (_stored_proof(), "abcd"),  # digest of the wrong length
        (_stored_proof(), "zz" * 32),  # not hex
    ],
)
def test_detached_ots_refuses_anything_that_would_not_verify(proof, digest_hex):
    assert bitcoin_service.detached_ots(proof, digest_hex) is None


# ── ots_proof_url — one builder, settings-rooted, None not a 404 ─────────────


def test_url_is_built_from_settings_api_url():
    m = _media()
    assert bitcoin_service.ots_proof_url(m) == f"{settings.api_url}/api/v1/media/{m.id}/proof.ots"


@pytest.mark.parametrize(
    "kw",
    [
        {"bitcoin_confirmed": False},
        {"bitcoin_proof": None},
        {"original_hash": None},
        {"bitcoin_proof": _stored_proof(confirmed=False)},
    ],
)
def test_url_is_none_when_there_is_no_servable_proof(kw):
    assert bitcoin_service.ots_proof_url(_media(**kw)) is None


def test_no_dead_proof_host_left_in_the_routes():
    import inspect

    from app.api.routes import businesses as businesses_route

    for mod in (businesses_route, media_route):
        src = inspect.getsource(mod)
        assert "teta-pi.io" not in src
        assert "/proofs/" not in src


# ── GET /media/{id}/proof.ots ────────────────────────────────────────────────


class _Result:
    def __init__(self, row):
        self._row = row

    def one_or_none(self):
        return self._row


class _StubSession:
    def __init__(self, row) -> None:
        self.row = row

    async def execute(self, _stmt):
        return _Result(self.row)


class _User:
    def __init__(self) -> None:
        self.id = uuid.uuid4()


def _row(media, block_public=True, entity_public=True, entity_published=True, owner_id=None):
    return (media, block_public, entity_public, entity_published, owner_id or uuid.uuid4())


async def _get(row, user=None):
    media_id = row[0].id if row else uuid.uuid4()
    return await media_route.get_media_ots_proof(media_id, _StubSession(row), user)


@pytest.mark.asyncio
async def test_public_confirmed_media_serves_the_ots_file():
    m = _media()
    resp = await _get(_row(m))
    assert resp.status_code == 200
    assert resp.body == bitcoin_service.detached_ots(m.bitcoin_proof, m.original_hash)
    assert resp.headers["content-type"] == "application/vnd.opentimestamps.ots"
    assert f'filename="{m.id}.ots"' in resp.headers["content-disposition"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "visibility",
    [
        {"block_public": False},
        {"entity_public": False},
        {"entity_published": False},
    ],
)
async def test_private_media_is_404_for_others_and_served_to_the_owner(visibility):
    owner = _User()
    row = _row(_media(), owner_id=owner.id, **visibility)
    for caller in (None, _User()):
        with pytest.raises(HTTPException) as exc:
            await _get(row, caller)
        assert exc.value.status_code == 404
    resp = await _get(row, owner)
    assert resp.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        None,  # unknown id (or a media row with no block)
        _row(_media(bitcoin_confirmed=False)),  # still pending
        _row(_media(bitcoin_proof=b"\xff\x00garbage")),  # confirmed but unpackageable
    ],
)
async def test_no_servable_proof_is_404(row):
    with pytest.raises(HTTPException) as exc:
        await _get(row)
    assert exc.value.status_code == 404


# ── GET /media/{id}/verify links the file only for callers who can fetch it ──
#
# Found in the 1.34 live proof: /verify has no visibility gate (its status
# fields are unchanged here), so it handed anonymous callers links to private
# rows' files, which correctly 404. "Every emitted ots_proof_url returns 200"
# needs the link itself to follow the file's visibility.


class _VerifyResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def one_or_none(self):
        return self._value


class _VerifySession:
    def __init__(self, *values) -> None:
        self.values = list(values)

    async def execute(self, _stmt):
        return _VerifyResult(self.values.pop(0))


async def _verify(media, row, user=None):
    return await media_route.verify_media(media.id, _VerifySession(media, row), user)


@pytest.mark.asyncio
async def test_verify_links_public_media():
    m = _media()
    out = await _verify(m, _row(m))
    assert out["ots_proof_url"] == bitcoin_service.ots_proof_url(m)
    assert out["bitcoin_status"] == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize("visibility", [{"block_public": False}, {"entity_public": False}, {"entity_published": False}])
async def test_verify_hides_private_link_from_others_not_the_owner(visibility):
    owner = _User()
    m = _media()
    row = _row(m, owner_id=owner.id, **visibility)
    for caller in (None, _User()):
        out = await _verify(m, row, caller)
        assert out["ots_proof_url"] is None
        assert out["bitcoin_status"] == "confirmed"  # status fields unchanged
    assert (await _verify(m, row, owner))["ots_proof_url"] == bitcoin_service.ots_proof_url(m)


@pytest.mark.asyncio
async def test_verify_blockless_media_has_no_link():
    m = _media()
    assert (await _verify(m, None))["ots_proof_url"] is None
