"""1.40 — `bitcoin_confirmed_at` is stored and served (6.8 QA 17).

`GET /media/{id}/verify` always returned `bitcoin_confirmed_at: null`,
because nothing ever wrote a confirmation time. The confirmation sweep
(`check_bitcoin_confirmations`) now stamps `media.bitcoin_confirmed_at` when
it first sees the Bitcoin attestation (migration 021). Rows confirmed before
that stay NULL: the time was never recorded and cannot be recovered.

Unit-level: the DB session, verify_proof and the level recompute are stubbed.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.api.routes import media as media_route
from app.models.media import Media
from app.workers.tasks import bitcoin as bitcoin_task


def _media(**kw) -> Media:
    base = dict(
        id=uuid.uuid4(), block_id=uuid.uuid4(), type="photo", storage_url="/media/local/a/b.jpg",
        original_hash="ab" * 32, c2pa_verified=False, device_signature_verified=False,
        bitcoin_proof=b"\x00pending", bitcoin_confirmed=False, bitcoin_block=None,
        bitcoin_confirmed_at=None,
    )
    base.update(kw)
    return Media(**base)


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        return self

    def all(self):
        return self._value

    def one_or_none(self):
        return self._value


class _Session:
    def __init__(self, store):
        self.store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, _stmt):
        return _Result(self.store["results"].pop(0))

    async def commit(self):
        self.store["commits"] += 1


@pytest.fixture
def sweep(monkeypatch):
    store = {"results": [], "commits": 0}
    monkeypatch.setattr("app.core.database.AsyncSessionLocal", lambda: _Session(store))

    async def no_recompute(_db, _business_id):
        return "partial"

    monkeypatch.setattr("app.services.trust_level.recompute_level_by_id", no_recompute)
    return store, monkeypatch


def _verify_returns(monkeypatch, result):
    async def fake_verify(_proof, _hash):
        return result

    monkeypatch.setattr("app.services.bitcoin.verify_proof", fake_verify)


@pytest.mark.asyncio
async def test_confirmation_stamps_bitcoin_confirmed_at(sweep):
    store, monkeypatch = sweep
    pending, row = _media(), _media()
    row.id = pending.id
    # pending list, then the row re-read for the write, then its business id
    store["results"] = [[pending], row, uuid.uuid4()]
    _verify_returns(monkeypatch, {"confirmed": True, "bitcoin_block": 972609, "proof_bytes": b"\x00full"})

    before = datetime.now(timezone.utc)
    out = await bitcoin_task._check_confirmations_async()

    assert out == {"checked": 1, "confirmed": 1}
    assert row.bitcoin_confirmed is True
    assert row.bitcoin_block == 972609
    assert row.bitcoin_confirmed_at is not None
    assert before <= row.bitcoin_confirmed_at <= datetime.now(timezone.utc)
    assert store["commits"] == 1


@pytest.mark.asyncio
async def test_calendar_upgrade_without_confirmation_leaves_it_null(sweep):
    store, monkeypatch = sweep
    pending, row = _media(), _media()
    store["results"] = [[pending], row]
    _verify_returns(monkeypatch, {"confirmed": False, "bitcoin_block": None, "proof_bytes": b"\x00more"})

    await bitcoin_task._check_confirmations_async()

    assert row.bitcoin_confirmed is False
    assert row.bitcoin_confirmed_at is None


async def _verify(media):
    row = (media, True, True, True, uuid.uuid4())

    class _Db:
        async def execute(self, _stmt):
            return _Result(row)

    return await media_route.verify_media(media.id, _Db(), None)


@pytest.mark.asyncio
async def test_verify_serves_the_stored_time():
    at = datetime(2026, 12, 22, 9, 30, tzinfo=timezone.utc)
    out = await _verify(_media(bitcoin_confirmed=True, bitcoin_block=972609, bitcoin_confirmed_at=at))
    assert out["bitcoin_status"] == "confirmed"
    assert out["bitcoin_confirmed_at"] == at


@pytest.mark.asyncio
async def test_verify_old_confirmed_row_is_null_and_pending_is_null():
    # Confirmed before migration 021: the time is not recoverable, stays null.
    assert (await _verify(_media(bitcoin_confirmed=True, bitcoin_block=1)))["bitcoin_confirmed_at"] is None
    # A stray timestamp on a pending row is never served as a confirmation.
    stray = _media(bitcoin_confirmed_at=datetime.now(timezone.utc) - timedelta(days=1))
    assert (await _verify(stray))["bitcoin_confirmed_at"] is None
