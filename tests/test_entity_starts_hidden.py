"""1.42 — a new entity starts hidden (owner-only) until its owner publishes it.

6.8 re-run 2 found that `POST /businesses` made the entity public at once.
Now creation yields `is_published=False`; the existing S-17 gate
(`_get_visible_business`: owner, or `is_public and is_published`) hides it from
everyone else, and `POST /{id}/publish` is the explicit step that opens it.

Unit-level like the rest of the suite (stub session, no Postgres).
"""

import uuid

import pytest
from fastapi import HTTPException

from app.api.routes import businesses as biz_route
from app.models.business import Business
from app.schemas.business import BusinessCreate
from app.workers.tasks import verification as verification_task


class _User:
    def __init__(self) -> None:
        self.id = uuid.uuid4()


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _Db:
    """Create path: no slug clash, add/flush/refresh. Read path: returns `row`."""

    def __init__(self, row: Business | None = None) -> None:
        self.row = row
        self.added: list[Business] = []

    async def execute(self, _stmt):
        return _Result(self.row)

    def add(self, obj) -> None:
        self.added.append(obj)
        if obj.id is None:
            obj.id = uuid.uuid4()

    async def flush(self) -> None:
        pass

    async def refresh(self, _obj) -> None:
        pass


async def _create(owner: _User) -> Business:
    db = _Db(None)
    payload = BusinessCreate(name="Fresh Co")
    return await biz_route.create_business(payload, db=db, current_user=owner)


@pytest.mark.asyncio
async def test_new_entity_is_created_unpublished() -> None:
    owner = _User()
    business = await _create(owner)
    assert business.is_published is False
    assert business.is_public is True  # owner's preference untouched; the gate is is_published
    assert business.owner_id == owner.id


@pytest.mark.asyncio
async def test_hidden_until_published_then_public() -> None:
    owner, stranger = _User(), _User()
    business = await _create(owner)
    db = _Db(business)

    # anonymous and other users: same 404 as an unknown id
    for viewer in (None, stranger):
        with pytest.raises(HTTPException) as exc:
            await biz_route._get_visible_business(db, business.id, viewer)
        assert exc.value.status_code == 404

    # the owner still sees it
    seen, is_owner = await biz_route._get_visible_business(db, business.id, owner)
    assert seen is business and is_owner is True

    # publish (owner only), then everyone sees it
    published = await biz_route.publish_business(business.id, db=db, current_user=owner)
    assert published.is_published is True and published.is_public is True
    for viewer in (None, stranger):
        seen, is_owner = await biz_route._get_visible_business(db, business.id, viewer)
        assert seen is business and is_owner is False


@pytest.mark.asyncio
async def test_public_slug_profile_excludes_unpublished() -> None:
    """by-slug/public filters on is_published in SQL; assert the filter is there."""
    captured = {}

    class _Cap(_Db):
        async def execute(self, stmt):
            captured["sql"] = str(stmt.compile(compile_kwargs={"literal_binds": True}))
            return _Result(None)

    with pytest.raises(HTTPException) as exc:
        await biz_route.public_profile_by_slug("fresh-co", db=_Cap())
    assert exc.value.status_code == 404
    assert "is_published = true" in captured["sql"]


def test_search_and_public_listings_filter_on_is_published() -> None:
    """search / badge / stats / tag are SQL-gated; guard against dropping the filter."""
    from pathlib import Path

    root = Path(biz_route.__file__).parent
    for name in ("search.py", "badge.py", "stats.py", "tag.py"):
        assert "is_published == True" in (root / name).read_text(), name


def test_registry_verification_does_not_publish() -> None:
    """A registry hit used to flip is_published=True, which would publish an
    entity its owner never published."""
    import inspect

    src = inspect.getsource(verification_task)
    assert "is_published = True" not in src
