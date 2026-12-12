"""1.37b — small hardening follow-ups from the 1.37 route audit.

  * `POST /auth/avatar`: the 2 MB cap is enforced with a bounded read (413)
    instead of after reading the whole upload into memory;
  * `POST /businesses/{id}/opt-out`: the token is compared in constant time
    (behaviour unchanged: right token → opted out, wrong → 403);
  * `POST /verify-endpoint` with `entity_id`: a private/unpublished entity is
    the same 404 as an unknown one for non-owners (before any outbound
    fetch), and only the owner may change `agent_endpoint` — anyone else may
    only confirm the exact stored URL.

Unit-level like the other route tests: functions called directly with stub
sessions, no Postgres/Redis/network.
"""

import uuid

import pytest
from fastapi import HTTPException

from app.api.routes import auth as auth_route
from app.api.routes import businesses as businesses_route
from app.api.routes import endpoint_verification as ev_route
from app.models.business import Business
from app.services import media_files


class _Result:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row


class _StubSession:
    def __init__(self, *rows) -> None:
        self.rows = list(rows)
        self.added: list = []
        self.commits = 0

    async def execute(self, _stmt):
        return _Result(self.rows.pop(0) if self.rows else None)

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1


class _User:
    def __init__(self, avatar_url: str | None = None) -> None:
        self.id = uuid.uuid4()
        self.avatar_url = avatar_url


# ── /auth/avatar: bounded read ────────────────────────────────────────────────


class _Upload:
    content_type = "image/png"

    def __init__(self, body: bytes, size: int | None = None) -> None:
        self._body = body
        self.size = size
        self.asked: list[int] = []

    async def read(self, size: int = -1) -> bytes:
        self.asked.append(size)
        return self._body if size < 0 else self._body[:size]


@pytest.mark.asyncio
async def test_avatar_over_cap_is_413_and_never_read_whole(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(media_files, "UPLOAD_DIR", tmp_path)
    cap = auth_route._AVATAR_MAX_BYTES
    upload = _Upload(b"x" * (cap + 10))
    user = _User()

    with pytest.raises(HTTPException) as exc:
        await auth_route.upload_avatar(upload, db=_StubSession(), user=user)

    assert exc.value.status_code == 413
    assert upload.asked == [cap + 1]  # bounded, never read(-1)
    assert user.avatar_url is None
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


@pytest.mark.asyncio
async def test_avatar_declared_size_over_cap_is_413_without_reading(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(media_files, "UPLOAD_DIR", tmp_path)
    upload = _Upload(b"", size=auth_route._AVATAR_MAX_BYTES + 1)

    with pytest.raises(HTTPException) as exc:
        await auth_route.upload_avatar(upload, db=_StubSession(), user=_User())

    assert exc.value.status_code == 413
    assert upload.asked == []


@pytest.mark.asyncio
async def test_avatar_under_cap_is_saved(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(media_files, "UPLOAD_DIR", tmp_path)
    user = _User()

    out = await auth_route.upload_avatar(_Upload(b"\x89PNG small"), db=_StubSession(), user=user)

    assert out["avatar_url"] == user.avatar_url
    assert len([p for p in tmp_path.rglob("*") if p.is_file()]) == 1


# ── /businesses/{id}/opt-out: constant-time token compare ────────────────────


def _preverified(token: str) -> Business:
    return Business(
        id=uuid.uuid4(),
        name="Acme",
        slug="acme",
        claim_status="pre_verified_unclaimed",
        pre_verified_source={"opt_out_token": token},
        is_public=True,
        is_published=True,
    )


@pytest.mark.asyncio
async def test_opt_out_uses_compare_digest(monkeypatch) -> None:
    calls: list = []
    real = businesses_route.secrets.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(businesses_route.secrets, "compare_digest", spy)
    business = _preverified("right-token")

    out = await businesses_route.opt_out_pre_verified(business.id, "right-token", db=_StubSession(business))

    assert out == {"status": "opted_out"}
    assert calls and business.is_published is False


@pytest.mark.asyncio
async def test_opt_out_wrong_token_is_403_and_changes_nothing() -> None:
    business = _preverified("right-token")

    with pytest.raises(HTTPException) as exc:
        await businesses_route.opt_out_pre_verified(business.id, "wrong-token", db=_StubSession(business))

    assert exc.value.status_code == 403
    assert business.claim_status == "pre_verified_unclaimed" and business.is_published is True


# ── /verify-endpoint: visibility + who may write ─────────────────────────────


@pytest.fixture
def checks(monkeypatch) -> dict:
    """All three endpoint checks pass; count calls to prove nothing is fetched on 404."""
    state = {"fetches": 0}

    async def _noop(_request):
        return None

    async def _active(_url, _client):
        state["fetches"] += 1
        return True

    async def _belongs(_url, _entity):
        return True

    async def _consistent(_url, _entity, _client):
        state["fetches"] += 1
        return True

    monkeypatch.setattr(ev_route, "_rate_limit", _noop)
    monkeypatch.setattr(ev_route, "assert_safe_url", lambda _u: None)
    monkeypatch.setattr(ev_route, "_verify_active", _active)
    monkeypatch.setattr(ev_route, "_verify_ownership", _belongs)
    monkeypatch.setattr(ev_route, "_verify_consistency", _consistent)
    return state


def _entity(owner: _User, *, public: bool = True, published: bool = True) -> Business:
    return Business(
        id=uuid.uuid4(),
        owner_id=owner.id,
        name="Acme",
        slug="acme",
        is_public=public,
        is_published=published,
        agent_endpoint="https://agent.acme.example/a2a",
        agent_endpoint_verified=False,
    )


def _req(url: str, entity_id: str) -> ev_route.EndpointVerifyRequest:
    return ev_route.EndpointVerifyRequest(endpoint_url=url, entity_id=entity_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("public,published", [(False, True), (True, False), (False, False)])
async def test_hidden_entity_is_same_404_as_unknown_for_non_owner(checks, public, published) -> None:
    owner, other = _User(), _User()
    entity = _entity(owner, public=public, published=published)

    with pytest.raises(HTTPException) as hidden:
        await ev_route.verify_endpoint(None, _req(entity.agent_endpoint, "acme"), db=_StubSession(entity), current_user=other)
    with pytest.raises(HTTPException) as unknown:
        await ev_route.verify_endpoint(None, _req(entity.agent_endpoint, "nope"), db=_StubSession(None), current_user=other)

    assert (hidden.value.status_code, hidden.value.detail) == (unknown.value.status_code, unknown.value.detail) == (404, "Entity not found")
    assert checks["fetches"] == 0


@pytest.mark.asyncio
async def test_owner_of_hidden_entity_can_verify_and_change_endpoint(checks) -> None:
    owner = _User()
    entity = _entity(owner, public=False)
    db = _StubSession(entity)

    await ev_route.verify_endpoint(None, _req("https://agent.acme.example/v2", "acme"), db=db, current_user=owner)

    assert entity.agent_endpoint == "https://agent.acme.example/v2"
    assert entity.agent_endpoint_verified is True and db.commits == 1


@pytest.mark.asyncio
async def test_non_owner_cannot_change_agent_endpoint(checks) -> None:
    owner, other = _User(), _User()
    entity = _entity(owner)
    db = _StubSession(entity)

    out = await ev_route.verify_endpoint(None, _req("https://agent.acme.example/elsewhere", "acme"), db=db, current_user=other)

    assert entity.agent_endpoint == "https://agent.acme.example/a2a"
    assert entity.agent_endpoint_verified is False and db.commits == 0
    assert out["is_active"] is True  # the check result itself is still reported


@pytest.mark.asyncio
async def test_non_owner_may_confirm_the_exact_stored_endpoint(checks) -> None:
    owner, other = _User(), _User()
    entity = _entity(owner)
    db = _StubSession(entity)

    await ev_route.verify_endpoint(None, _req("https://agent.acme.example/a2a", "acme"), db=db, current_user=other)

    assert entity.agent_endpoint == "https://agent.acme.example/a2a"
    assert entity.agent_endpoint_verified is True and db.commits == 1
