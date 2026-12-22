"""1.38: one canonical trust level (6.8 QA 🟠4).

The owner's entity `tetakta` showed L4 on /e (`partial`: Bitcoin-confirmed
Pi CAM captures), but its stored `verification_level` was `none`, so the
badge said "unverified", /search ranked it as L0, and MCP `teta_search`
(verified_only → `level=registry`, an exact match) found no verified entity.
Meanwhile `pi-cam-test` showed "registry" from a fuzzy match on "TEST DA".

Unit-level like the other suites: stub sessions, no Postgres.
"""

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from app.api.routes import businesses as biz_route
from app.api.routes import search as search_route
from app.services import trust_level as tl


def _media(btc=False, c2pa=False):
    return SimpleNamespace(
        bitcoin_confirmed=btc, c2pa_verified=c2pa, type="image/jpeg", storage_url=None,
        original_hash="00", device_signature_verified=False, captured_at=None,
        bitcoin_block=972609 if btc else None,
    )


def _entity(name="Fixture", *, registry_status="unverified", legal_name=None,
            media=(), level="none", slug="fixture", public_blocks=True):
    registry_data = {"legal_name": legal_name, "registry": "X"} if legal_name else None
    return SimpleNamespace(
        id=uuid.uuid4(), entity_type="business", name=name, slug=slug,
        description=None, country=None, registry_id=None,
        registry_status=registry_status, registry_data=registry_data,
        verification_level=level, ai_categories=None, is_public=True, is_published=True, agent_endpoint=None,
        agent_endpoint_verified=False, claim_status="self_registered",
        legal_entity_id=None, created_at=__import__("datetime").datetime(2026, 7, 4),
        blocks=[SimpleNamespace(is_public=public_blocks, media=list(media), order=0,
                                title="Pi CAM Captures", description=None, kind="device")],
    )


def tetakta_like():
    # prod shape: 7 confirmed captures, registry not_found, no method events
    return _entity("tetakta", registry_status="not_found", slug="tetakta",
                   media=[_media(btc=True), _media(btc=True, c2pa=True), _media()])


def pi_cam_test_like():
    return _entity("Pi CAM Test", registry_status="verified", legal_name="TEST DA", slug="pi-cam-test")


# ── the formula ──────────────────────────────────────────────────────────────

def test_tetakta_like_is_partial_L4():
    level = tl.compute_level_from(tetakta_like(), set())
    assert level == "partial"
    assert tl.rank(level) == 4  # web shows L<rank> — L4, same as /e


def test_c2pa_does_not_count_while_flag_off():
    e = _entity(media=[_media(btc=True, c2pa=True)])
    assert tl.compute_level_from(e, set()) == "partial"


@pytest.mark.parametrize(
    ("name", "legal_name", "counts"),
    [
        ("Pi CAM Test", "TEST DA", False),                       # prod false positive
        ("bob", '"BOB-CLUB Fürth/Odenwald e.V."', False),        # prod false positive
        ("Acme Bakery", "ACME BAKERY GmbH", True),
        ("Google", "Google LLC", True),
        ("Bäckerei Müller", "Bäckerei Müller GmbH & Co. KG", True),
    ],
)
def test_registry_match_must_be_the_entity_name(name, legal_name, counts):
    e = _entity(name, registry_status="verified", legal_name=legal_name)
    assert tl.registry_match_counts(e) is counts
    assert tl.compute_level_from(e, set()) == ("registry" if counts else "none")


def test_registry_without_legal_name_or_not_verified_does_not_count():
    assert not tl.registry_match_counts(_entity(registry_status="verified"))
    assert not tl.registry_match_counts(_entity("Acme", registry_status="not_found", legal_name="Acme"))


def test_method_events():
    e = _entity()
    assert tl.compute_level_from(e, {"email_verified"}) == "email"
    assert tl.compute_level_from(e, {"domain_verified"}) == "domain"
    assert tl.compute_level_from(e, {"email_verified", "domain_verified"}) == "domain"


# 1.40 (6.8 QA 15): the answer is the highest earned level by LEVEL_ORDER,
# whatever order the checks run in.

def test_registry_plus_method_event_is_the_higher_method():
    e = _entity("Acme Bakery", registry_status="verified", legal_name="ACME BAKERY GmbH")
    assert tl.compute_level_from(e, {"domain_verified"}) == "domain"  # was "registry"
    assert tl.compute_level_from(e, {"email_verified"}) == "email"  # was "registry"


def test_registry_entity_with_btc_confirmed_photo_is_not_lowered():
    e = _entity("Acme Bakery", registry_status="verified", legal_name="ACME BAKERY GmbH",
                media=[_media(btc=True)])
    level = tl.compute_level_from(e, {"domain_verified"})
    assert tl.rank(level) >= tl.rank("registry")
    assert tl.rank(level) >= tl.rank("domain")
    assert level == "partial"  # L4 in the public ladder (LEVEL_ORDER)


@pytest.mark.parametrize("events", [set(), {"email_verified"}, {"domain_verified"},
                                    {"email_verified", "domain_verified"}])
@pytest.mark.parametrize("registry", [False, True])
@pytest.mark.parametrize("btc", [False, True])
def test_level_is_the_max_of_everything_earned(events, registry, btc):
    e = _entity("Acme Bakery", registry_status="verified" if registry else "unverified",
                legal_name="ACME BAKERY GmbH", media=[_media(btc=btc)])
    earned = set(events and {ev.removesuffix("_verified") for ev in events}) | {"none"}
    if registry:
        earned.add("registry")
    if btc:
        earned.add("partial")
    assert tl.compute_level_from(e, events) == max(earned, key=tl.rank)


def test_levels_at_least():
    assert tl.levels_at_least("registry") == ["registry", "email", "domain", "partial", "full", "live"]
    assert "none" not in tl.levels_at_least("registry")
    assert tl.levels_at_least("partial") == ["partial", "full", "live"]


def test_badges_are_facts():
    e = tetakta_like()
    e.verification_level = "partial"
    assert tl.badges_for(e) == ["bitcoin_ts"]  # no registry badge without a registry match
    fake = pi_cam_test_like()
    fake.verification_level = "none"
    assert tl.badges_for(fake) == []
    real = _entity("Acme Bakery", registry_status="verified", legal_name="Acme Bakery GmbH", level="registry")
    assert tl.badges_for(real) == ["registry"]


# ── recompute stores it ──────────────────────────────────────────────────────

class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _Session:
    def __init__(self, *results):
        self.results = list(results)
        self.statements = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _Rows(self.results.pop(0) if self.results else [])

    async def flush(self):
        pass


@pytest.mark.asyncio
async def test_recompute_writes_the_stored_column():
    e = tetakta_like()
    assert e.verification_level == "none"  # the prod state before 1.38
    assert await tl.recompute_level(_Session([]), e) == "partial"
    assert e.verification_level == "partial"

    fake = pi_cam_test_like()
    fake.verification_level = "registry"  # stored by the old writer
    assert await tl.recompute_level(_Session([]), fake) == "none"
    assert fake.verification_level == "none"


@pytest.mark.asyncio
async def test_recompute_reads_method_events():
    e = _entity()
    assert await tl.recompute_level(_Session(["domain_verified"]), e) == "domain"


# ── every surface reads the same stored value ────────────────────────────────

def _compiled(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


async def _search(rows, level):
    db = _Session(rows)
    out = await search_route.search_businesses(
        q="", level=level, country=None, entity_type=None, has_agent_endpoint=None,
        limit=10, offset=0, db=db,  # type: ignore[arg-type]
    )
    return out, _compiled(db.statements[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("level", ["verified", "registry"])  # MCP verified_only sends "registry"
async def test_verified_only_search_is_a_minimum_not_an_exact_match(level):
    e = tetakta_like()
    e.verification_level = "partial"
    out, sql = await _search([e], level)
    for lvl in ("registry", "email", "domain", "partial", "full", "live"):
        assert f"'{lvl}'" in sql
    assert "'none'" not in sql
    assert "verification_level IN" in sql
    assert out[0]["verification_level"] == "partial"
    assert out[0]["badges"] == ["bitcoin_ts"]


@pytest.mark.asyncio
async def test_search_any_has_no_level_filter():
    _, sql = await _search([], "any")
    assert "verification_level IN" not in sql


@pytest.mark.asyncio
async def test_unverified_test_entity_does_not_show_registry_in_search():
    fake = pi_cam_test_like()
    await tl.recompute_level(_Session([]), fake)
    out, _ = await _search([fake], "any")
    assert out[0]["verification_level"] == "none"
    assert "registry" not in out[0]["badges"]


@pytest.mark.asyncio
async def test_public_profile_reads_the_stored_level():
    e = tetakta_like()
    e.verification_level = "partial"
    out = await biz_route.public_profile_by_slug("tetakta", db=_Session([e]))  # type: ignore[arg-type]
    assert out["trust_level"] == "partial"


@pytest.mark.asyncio
async def test_badge_svg_says_verified_for_tetakta_like(monkeypatch):
    from app.api.routes import badge as badge_route

    e = tetakta_like()
    e.verification_level = "partial"

    class _Redis:
        async def incr(self, _k):
            return 1

    async def _no_limit(_req):
        return None

    async def _redis():
        return _Redis()

    monkeypatch.setattr(badge_route, "_rate_limit", _no_limit)
    monkeypatch.setattr(badge_route, "get_redis", _redis)
    req = SimpleNamespace(headers={}, client=None)
    resp = await badge_route.get_badge("tetakta", req, db=_Session([e]))  # type: ignore[arg-type]
    body = resp.body.decode()
    assert "verified" in body and "unverified" not in body


# ── reconcile / backfill ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_reconcile_fixes_drift(monkeypatch):
    from app.core import database
    from app.workers.tasks import trust_level as task

    tet, fake, ok = tetakta_like(), pi_cam_test_like(), _entity("lastivka", slug="lastivka", level="domain")
    fake.verification_level = "registry"

    class _S(_Session):
        committed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def commit(self):
            _S.committed = True

        async def rollback(self):
            pass

    def factory():
        return _S([tet, fake, ok], [(ok.id, "domain_verified")])

    monkeypatch.setattr(database, "AsyncSessionLocal", factory)
    dry = await task.reconcile_all(apply=False)
    assert dry["drifted"] == 2 and tet.verification_level == "none"
    out = await task.reconcile_all(apply=True)
    assert {c[1] for c in out["changes"]} == {"tetakta", "pi-cam-test"}
    assert (tet.verification_level, fake.verification_level, ok.verification_level) == ("partial", "none", "domain")
    assert _S.committed
    reasons = {r[0]: r[4] for r in dry["report"]}
    assert set(reasons) == {"tetakta", "pi-cam-test", "lastivka"}  # all visible
    assert "btc_confirmed_media=2" in reasons["tetakta"]
    assert "legal_name='TEST DA'" in reasons["pi-cam-test"] and "ignored" in reasons["pi-cam-test"]
    assert "domain_verified" in reasons["lastivka"]


def test_reconcile_issues_no_per_row_queries_or_network():
    import inspect
    from app.workers.tasks import trust_level as task

    src = inspect.getsource(task.reconcile_all)
    assert "verify_business_in_registry" not in src and "httpx" not in src
    assert src.count("db.execute(") == 2  # businesses (+selectin) and events, batched
