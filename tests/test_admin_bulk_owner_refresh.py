"""1.44 — _get_or_create_bulk_import_owner must refresh the new User after flush.

Same bug class as 1.43: flush() leaves server-default columns (created_at /
updated_at) expired, and touching them in async code raises MissingGreenlet.
The stub session models that: flush() expires them, only refresh() restores
them, so the test fails if the refresh is removed.
"""

from datetime import UTC, datetime

import pytest

from app.api.routes.admin import BULK_IMPORT_OWNER_EMAIL, _get_or_create_bulk_import_owner


class _Result:
    def __init__(self, row):
        self._row = row

    def scalar_one_or_none(self):
        return self._row


class _ExpiringSession:
    def __init__(self, existing=None) -> None:
        self.existing = existing
        self.added = []
        self.refreshed = []

    async def execute(self, _stmt):
        return _Result(self.existing)

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            obj.created_at = None
            obj.updated_at = None

    async def refresh(self, obj, *_a, **_k) -> None:
        self.refreshed.append(obj)
        obj.created_at = obj.updated_at = datetime.now(UTC)


@pytest.mark.asyncio
async def test_create_path_refreshes_server_default_columns() -> None:
    db = _ExpiringSession()
    owner = await _get_or_create_bulk_import_owner(db)
    assert owner.email == BULK_IMPORT_OWNER_EMAIL
    assert db.refreshed == [owner]
    assert owner.updated_at is not None
    assert owner.created_at is not None


@pytest.mark.asyncio
async def test_existing_owner_is_returned_without_creating() -> None:
    sentinel = object()
    db = _ExpiringSession(existing=sentinel)
    assert await _get_or_create_bulk_import_owner(db) is sentinel
    assert db.added == []
