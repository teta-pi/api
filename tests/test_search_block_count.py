"""6.4 — `/search` must not count private blocks in `block_count`.

Found during the 6.4 prod inventory: the S-8 fixture entity (one public, one
private block) answered anonymous `/search` with `block_count: 2`, disclosing
that a private block exists. Every other public read path (`/blocks`,
`/preview`, `/proof`, by-slug) already filters on `Block.is_public`.

Unit-level: `search_businesses` is called directly with a stub session, so
no Postgres is needed.
"""

import uuid
from types import SimpleNamespace

import pytest

from app.api.routes import search as search_route


class _Result:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def scalars(self) -> "_Result":
        return self

    def all(self) -> list:
        return self._rows


class _StubSession:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    async def execute(self, stmt):  # noqa: ANN001
        return _Result(self._rows)


def _biz(blocks: list[bool]) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        entity_type="business",
        name="Fixture",
        slug="fixture",
        description=None,
        verification_level="none",
        registry_status="unverified",
        country=None,
        registry_id=None,
        registry_data=None,
        ai_categories=None,
        agent_endpoint=None,
        agent_endpoint_verified=False,
        claim_status="self_registered",
        blocks=[SimpleNamespace(is_public=p) for p in blocks],
    )


async def _search(rows: list) -> list[dict]:
    return await search_route.search_businesses(
        q="",
        level="any",
        country=None,
        entity_type=None,
        has_agent_endpoint=None,
        limit=10,
        offset=0,
        db=_StubSession(rows),  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("blocks", "expected"),
    [
        ([True, False], 1),  # the S-8 fixture shape
        ([False, False], 0),
        ([True, True, True], 3),
        ([], 0),
    ],
)
async def test_block_count_ignores_private_blocks(blocks: list[bool], expected: int) -> None:
    (result,) = await _search([_biz(blocks)])
    assert result["block_count"] == expected
