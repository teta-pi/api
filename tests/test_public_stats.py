"""3.29 — `GET /stats/public` (6.8 QA #11).

Unit-level like the rest of the suite: the route runs against a stub session,
so no Postgres is needed. Checks the visibility rule in the SQL itself (only
public + published entities, only public blocks, only confirmed media), the
response shape, and the ≥60 s cache.
"""

import pytest
from fastapi import Response
from sqlalchemy.dialects import postgresql

from app.api.routes import stats as stats_route


class _Result:
    def __init__(self, value: int) -> None:
        self._value = value

    def scalar_one(self) -> int:
        return self._value


class _StubSession:
    def __init__(self, values: list[int]) -> None:
        self._values = list(values)
        self.calls = 0

    async def execute(self, stmt):  # noqa: ANN001
        self.calls += 1
        return _Result(self._values.pop(0))


def _sql(stmt) -> str:  # noqa: ANN001
    return str(stmt.compile(dialect=postgresql.dialect())).lower()


@pytest.fixture(autouse=True)
def _clear_cache():
    stats_route._cache = None
    yield
    stats_route._cache = None


def test_every_count_is_limited_to_public_published_entities() -> None:
    for key, stmt in stats_route.public_count_statements().items():
        sql = _sql(stmt)
        assert "businesses.is_published = true" in sql, key
        assert "businesses.is_public = true" in sql, key


def test_blocks_and_media_count_only_public_blocks() -> None:
    stmts = stats_route.public_count_statements()
    assert "blocks.is_public = true" in _sql(stmts["blocks"])
    media_sql = _sql(stmts["media_anchored"])
    assert "blocks.is_public = true" in media_sql
    assert "media.bitcoin_confirmed = true" in media_sql


@pytest.mark.asyncio
async def test_shape_and_cache_header() -> None:
    db = _StubSession([7, 12, 9])
    response = Response()
    out = await stats_route.public_stats(response=response, db=db)  # type: ignore[arg-type]
    assert out.model_dump() == {"entities": 7, "blocks": 12, "media_anchored": 9}
    assert response.headers["cache-control"] == "public, max-age=60"


@pytest.mark.asyncio
async def test_second_call_within_ttl_does_not_requery(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(stats_route.time, "monotonic", lambda: clock[0])
    db = _StubSession([1, 2, 3, 4, 5, 6])

    first = await stats_route.public_stats(response=Response(), db=db)  # type: ignore[arg-type]
    clock[0] += 59
    second = await stats_route.public_stats(response=Response(), db=db)  # type: ignore[arg-type]
    assert db.calls == 3
    assert second == first

    clock[0] += 1  # 60 s after the first count: refresh
    third = await stats_route.public_stats(response=Response(), db=db)  # type: ignore[arg-type]
    assert db.calls == 6
    assert third.model_dump() == {"entities": 4, "blocks": 5, "media_anchored": 6}
