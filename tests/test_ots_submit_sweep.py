"""6.8 QA 🟠 — an upload's OTS proof could be lost for good.

Three stacked defects in `app/workers/tasks/bitcoin.py` / `routes/media.py`:

1. `submit_bitcoin_timestamp` declared `max_retries=3` but never called
   `self.retry()`, so a calendar outage meant no proof, forever.
2. The upload routes call `.delay()` after `flush()` but before the request's
   commit — the worker could look the row up before it existed, drop the
   proof bytes on the floor and report success.
3. Nothing ever resubmitted a row whose `bitcoin_proof` is NULL (8 such rows on
   prod since 2026-06/07, incl. 2 web uploads on the owner's entity).

Fix: the task retries with backoff on "calendar failed" and "row not there
yet"; it never overwrites a stored proof; and a beat sweep
(`resubmit_missing_bitcoin_proofs`, every 15 min) resubmits every row still
without a proof 15 minutes after upload — which also backfills the old rows
without hand-editing them. The enqueue line in `media.py` is untouched (1.37
edits `upload_media`); the retry + sweep cover the pre-commit race.

Unit-level: the DB session and `submit_hash` are stubbed, the task body is
run directly with a pushed Celery request context.
"""

import asyncio
import uuid

import pytest
from sqlalchemy.dialects import postgresql

from app.models.media import Media
from app.workers import celery_app as celery_module
from app.workers.tasks import bitcoin as bitcoin_task

HASH = "ab" * 32


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def all(self):
        return self._value


class _Session:
    """Async-context-manager session: each execute() pops the next queued value."""

    def __init__(self, store: dict):
        self.store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, stmt):
        self.store["statements"].append(stmt)
        return _Result(self.store["results"].pop(0))

    async def commit(self):
        self.store["commits"] += 1


@pytest.fixture
def db(monkeypatch):
    store = {"results": [], "statements": [], "commits": 0}
    monkeypatch.setattr("app.core.database.AsyncSessionLocal", lambda: _Session(store))
    return store


@pytest.fixture
def calendar(monkeypatch):
    calls = []
    state = {"proof": b"\x00proof"}

    async def fake_submit(content_hash):
        calls.append(content_hash)
        return state["proof"]

    monkeypatch.setattr("app.services.bitcoin.submit_hash", fake_submit)
    state["calls"] = calls
    return state


def _media(proof=None):
    return Media(id=uuid.uuid4(), type="photo", storage_url="x", original_hash=HASH, bitcoin_proof=proof)


# ── _submit_async ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_submit_stores_the_proof(db, calendar):
    m = _media()
    db["results"] = [m, m]
    out = await bitcoin_task._submit_async(str(m.id), HASH)
    assert out == {"status": "submitted"}
    assert m.bitcoin_proof == b"\x00proof"
    assert db["commits"] == 1
    assert calendar["calls"] == [bytes.fromhex(HASH)]


@pytest.mark.asyncio
async def test_row_not_committed_yet_is_reported_not_swallowed(db, calendar):
    """The pre-commit race: before, the proof was dropped and 'submitted' returned."""
    db["results"] = [None]
    out = await bitcoin_task._submit_async(str(uuid.uuid4()), HASH)
    assert out == {"status": "row_missing"}
    assert calendar["calls"] == []  # no calendar submission wasted


@pytest.mark.asyncio
async def test_calendar_failure_is_reported(db, calendar):
    calendar["proof"] = None
    m = _media()
    db["results"] = [m]
    assert await bitcoin_task._submit_async(str(m.id), HASH) == {"status": "failed"}
    assert m.bitcoin_proof is None


@pytest.mark.asyncio
async def test_existing_proof_is_never_overwritten(db, calendar):
    m = _media(proof=b"upgraded-and-confirmed")
    db["results"] = [m]
    out = await bitcoin_task._submit_async(str(m.id), HASH)
    assert out == {"status": "already_submitted"}
    assert m.bitcoin_proof == b"upgraded-and-confirmed"
    assert calendar["calls"] == []


@pytest.mark.asyncio
async def test_proof_stored_concurrently_wins(db, calendar):
    """Another submit stored a proof while ours was at the calendar."""
    first, second = _media(), _media(proof=b"theirs")
    db["results"] = [first, second]
    await bitcoin_task._submit_async(str(first.id), HASH)
    assert second.bitcoin_proof == b"theirs"
    assert db["commits"] == 0


# ── the task: retry is real now ──────────────────────────────────────────────


class _Retry(Exception):
    pass


@pytest.fixture
def run_task(monkeypatch):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    retries = []

    def fake_retry(countdown=None, **kw):
        retries.append(countdown)
        return _Retry()

    monkeypatch.setattr(bitcoin_task.submit_bitcoin_timestamp, "retry", fake_retry)

    def run(status, attempt):
        async def fake_submit(media_id, content_hash_hex):
            return {"status": status}

        monkeypatch.setattr(bitcoin_task, "_submit_async", fake_submit)
        task = bitcoin_task.submit_bitcoin_timestamp
        task.push_request(retries=attempt)
        try:
            return task.run(str(uuid.uuid4()), HASH)
        finally:
            task.pop_request()

    yield run, retries
    loop.close()
    asyncio.set_event_loop(None)


@pytest.mark.parametrize("status", ["failed", "row_missing"])
def test_task_retries_with_backoff(run_task, status):
    run, retries = run_task
    for attempt in range(3):
        with pytest.raises(_Retry):
            run(status, attempt)
    assert retries == [60, 120, 240]


def test_task_gives_up_quietly_after_max_retries_for_the_sweep(run_task):
    run, retries = run_task
    assert run("failed", bitcoin_task.submit_bitcoin_timestamp.max_retries) == {"status": "failed"}
    assert retries == []


@pytest.mark.parametrize("status", ["submitted", "already_submitted"])
def test_task_success_does_not_retry(run_task, status):
    run, retries = run_task
    assert run(status, 0) == {"status": status}
    assert retries == []


# ── the sweep ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sweep_resubmits_every_row_without_a_proof(db, monkeypatch):
    ids = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    db["results"] = [[(i, HASH) for i in ids]]
    outcomes = iter(["submitted", "failed", "submitted"])
    seen = []

    async def fake_submit(media_id, content_hash_hex):
        seen.append(media_id)
        return {"status": next(outcomes)}

    monkeypatch.setattr(bitcoin_task, "_submit_async", fake_submit)
    out = await bitcoin_task._resubmit_missing_async()
    assert out == {"missing": 3, "submitted": 2}
    assert seen == [str(i) for i in ids]

    sql = str(db["statements"][0].compile(dialect=postgresql.dialect()))
    assert "media.bitcoin_proof IS NULL" in sql
    assert "media.original_hash IS NOT NULL" in sql
    assert "media.uploaded_at <" in sql  # grace period: don't race the upload-time task
    assert "LIMIT" in sql


def test_sweep_is_scheduled_on_beat():
    entry = celery_module.celery_app.conf.beat_schedule["btc-resubmit-missing"]
    assert entry["task"] == "resubmit_missing_bitcoin_proofs"
    assert entry["task"] in celery_module.celery_app.tasks
    # The grace period must outlast one task's whole retry window (1+2+4 min).
    assert bitcoin_task.SWEEP_AFTER_MINUTES * 60 > sum(60 * 2**n for n in range(3))
