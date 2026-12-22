"""1.43 — POST /businesses/{id}/publish must return 200 with is_published.

The route flushed and returned the ORM object without refreshing it; the
expired `updated_at` (onupdate=func.now()) then blew up during BusinessOut
serialization (MissingGreenlet -> 500 -> rollback). The stub session below
models that: flush() expires updated_at, and only refresh() restores it, so
the test fails if the route stops refreshing. Drives the real route through
the ASGI app with DB/auth dependencies overridden (no Postgres needed).
"""

import uuid
from datetime import datetime, timezone

import httpx
import pytest

from app.api.deps import get_current_user
from app.core.database import get_db
from app.main import app
from app.models.business import Business


class _Result:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row


class _ExpiringSession:
    def __init__(self, business) -> None:
        self.business = business

    async def execute(self, _stmt):
        return _Result(self.business)

    async def flush(self) -> None:
        # what a real flush does to an onupdate column: the value is expired
        self.business.updated_at = None

    async def refresh(self, obj, *_a, **_k) -> None:
        obj.updated_at = datetime.now(timezone.utc)

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


class _User:
    def __init__(self) -> None:
        self.id = uuid.uuid4()
        self.role = "user"


@pytest.mark.asyncio
async def test_publish_returns_200_and_is_published_true() -> None:
    owner = _User()
    now = datetime.now(timezone.utc)
    business = Business(
        id=uuid.uuid4(), owner_id=owner.id, name="Acme", slug="acme",
        entity_type="business", registry_status="none", verification_level="none",
        claim_status="self_registered", agent_endpoint_verified=False,
        is_published=False, is_public=True, created_at=now, updated_at=now,
    )
    db = _ExpiringSession(business)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: owner
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post(f"/api/v1/businesses/{business.id}/publish")
    finally:
        app.dependency_overrides.clear()

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["is_published"] is True
    assert body["updated_at"]
