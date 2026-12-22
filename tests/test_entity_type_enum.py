"""1.40 — entity_type is one shared enum (6.8 QA 13).

`POST /businesses` stored any `entity_type` string. Search, MCP and intent
filter on EntityType (business/person/organization, from the full v2.1 set),
and the claim waitlist uses business/journalist/creator/developer/other. So an
API client that sent "journalist" or "artist" got an entity that every typed
filter missed. Now create, update, admin bulk-preverify, search and intent all
go through `normalize_entity_type`: an EntityType value, or a person-kind alias
mapped to `person` (as the web's entityTypeForKind does), else 422.
"""

import typing

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.routes import search as search_route
from app.api.routes.admin import BulkPreverifyItem
from app.models.business import ENTITY_TYPE_ALIASES, EntityType, normalize_entity_type
from app.schemas.business import BusinessCreate, BusinessUpdate
from app.schemas.claim import ClaimCreate


@pytest.mark.parametrize("value", [e.value for e in EntityType])
def test_every_entity_type_is_accepted_as_is(value):
    assert BusinessCreate(name="x", entity_type=value).entity_type == value


@pytest.mark.parametrize("alias", ["journalist", "artist", "creator", "actor", "developer", "other"])
def test_person_kinds_are_stored_as_person(alias):
    assert BusinessCreate(name="x", entity_type=alias).entity_type == "person"
    assert BusinessUpdate(entity_type=alias).entity_type == "person"


def test_case_and_whitespace_are_normalized():
    assert BusinessCreate(name="x", entity_type=" Journalist ").entity_type == "person"
    assert BusinessCreate(name="x", entity_type="BUSINESS").entity_type == "business"


@pytest.mark.parametrize("bad", ["wizard", "", "persons", "journalists"])
def test_unknown_type_is_rejected(bad):
    with pytest.raises(ValidationError):
        BusinessCreate(name="x", entity_type=bad)
    with pytest.raises(ValidationError):
        BusinessUpdate(entity_type=bad)
    with pytest.raises(ValidationError):
        BulkPreverifyItem(name="x", entity_type=bad)


def test_defaults_unchanged():
    assert BusinessCreate(name="x").entity_type == "business"
    assert BusinessUpdate().entity_type is None
    assert BulkPreverifyItem(name="x").entity_type == "mcp_server"


def test_every_claim_waitlist_kind_maps_to_an_entity_type():
    kinds = typing.get_args(ClaimCreate.model_fields["entity_type"].annotation)
    assert set(kinds) == {"business", "journalist", "creator", "developer", "other"}
    for kind in kinds:
        assert normalize_entity_type(kind) in {e.value for e in EntityType}
    assert normalize_entity_type("journalist") == "person"
    assert normalize_entity_type("creator") == "person"


def test_aliases_never_shadow_a_real_type():
    assert not set(ENTITY_TYPE_ALIASES) & {e.value for e in EntityType}


class _Rows:
    def scalars(self):
        return self

    def all(self):
        return []


class _Db:
    def __init__(self):
        self.statements = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _Rows()


async def _search(entity_type):
    db = _Db()
    await search_route.search_businesses(
        q="", level="any", country=None, entity_type=entity_type,
        has_agent_endpoint=None, limit=10, offset=0, db=db,
    )
    return db.statements[0]


@pytest.mark.asyncio
async def test_search_maps_aliases_and_rejects_unknown():
    from sqlalchemy.dialects import postgresql

    sql = str((await _search("journalist")).compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    ))
    # person, plus legacy alias rows stored before 1.40 validated input
    assert "businesses.entity_type IN ('person', 'journalist', 'artist'" in sql
    biz = str((await _search("business")).compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    ))
    assert "businesses.entity_type IN ('business')" in biz
    with pytest.raises(HTTPException) as exc:
        await _search("wizard")
    assert exc.value.status_code == 422
