"""A signed contract keeps the clause wording the client signed (2026-12-30).

Signing saves the wording (contracts.signed_clauses); editing Business Policies
afterwards only changes unsigned contracts. A kept older version keeps its own
wording; a signed contract that somehow has none is saved before any clause edit.
See app/services/contract_clauses.py.

Needs a THROWAWAY Postgres: see tests/_realdb.py. Reuses the contract price setup
(tests/test_contract_price.py): one agency, a client, a car, a booking, a contract.
"""
import pytest

from _realdb import requires_test_db
from test_contract_price import _discount, _load, _pdf, _public, _request, _sign, _user, _versions, db  # noqa: F401

pytestmark = [pytest.mark.asyncio, requires_test_db]


@pytest.fixture(autouse=True)
def no_rate_limit():
    """These tests add and edit clauses many times a minute: past the routes' limits."""
    from app.core.limiter import limiter

    was = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = was


SIGNED = "Return the car with a full tank."
LATER = "Return the car with any amount of fuel."


async def _add_clause(db):
    from app.models.tenant_policies import PolicyCategory
    from app.routers.tenant_policies import create_policy
    from app.schemas.tenant_policy import TenantPolicyCreate

    payload = TenantPolicyCreate(category=PolicyCategory.agency_policies, title="Fuel", content=SIGNED, display_order=50)
    return (await create_policy(_request(), payload, db=db, current_user=_user())).id


async def _edit_clause(db, policy_id, content):
    from app.routers.tenant_policies import update_policy
    from app.schemas.tenant_policy import TenantPolicyUpdate

    await update_policy(_request(), policy_id, TenantPolicyUpdate(content=content), db=db, current_user=_user())


def _wording(page):
    return " ".join(c.get("content") or "" for c in (page.effective_policies or []))


async def test_signed_contract_keeps_the_wording_it_was_signed_with(db, monkeypatch):
    clause = await _add_clause(db)
    await _sign(db)
    contract, _b = await _load(db)
    assert contract.signed_clauses["from"] == "signing"
    await _edit_clause(db, clause, LATER)
    page = await _public(db)
    assert SIGNED in _wording(page) and LATER not in _wording(page)
    html = await _pdf(db, monkeypatch)
    assert SIGNED in html and LATER not in html


async def test_unsigned_contract_shows_the_agencys_wording_now(db, monkeypatch):
    clause = await _add_clause(db)
    await _edit_clause(db, clause, LATER)
    page = await _public(db)
    assert LATER in _wording(page) and SIGNED not in _wording(page)
    assert LATER in await _pdf(db, monkeypatch)
    contract, _b = await _load(db)
    assert contract.signed_clauses is None


async def test_a_new_version_reads_live_and_the_kept_one_keeps_its_wording(db, monkeypatch):
    clause = await _add_clause(db)
    await _discount(db, "16000")
    await _sign(db)
    await _edit_clause(db, clause, LATER)
    await _discount(db, "15000")  # a new price after signing: the contract goes back for signing
    kept = await _versions(db)
    assert [v.version for v in kept] == [1] and kept[0].signed_clauses["from"] == "signing"
    contract, _b = await _load(db)
    assert contract.signed_clauses is None  # version 2 is unsigned
    now = await _pdf(db, monkeypatch)
    assert LATER in now and SIGNED not in now
    first = await _pdf(db, monkeypatch, version=1)
    assert SIGNED in first and LATER not in first


async def test_signed_contract_without_saved_wording_is_saved_before_an_edit(db, monkeypatch):
    # Signed while a deploy was switching over, so it has no saved wording.
    clause = await _add_clause(db)
    await _sign(db)
    contract, _b = await _load(db)
    contract.signed_clauses = None
    await db.commit()
    await _edit_clause(db, clause, LATER)
    contract, _b = await _load(db)
    assert contract.signed_clauses["from"] == "before-change"
    page = await _public(db)
    assert SIGNED in _wording(page) and LATER not in _wording(page)


async def test_the_release_backfill_merges_exactly_like_the_app(db):
    """Migration a8c4e6f0b2d5 freezes contracts signed before this with the same
    merge as business_policy.get_effective_policy_document."""
    import importlib.util
    from pathlib import Path

    from sqlalchemy import text

    from app.services.business_policy import default_document, get_effective_policy_document

    path = Path(__file__).resolve().parent.parent / "alembic/versions/a8c4e6f0b2d5_contract_signed_clauses.py"
    spec = importlib.util.spec_from_file_location("signed_clauses_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    if migration.DEFAULTS != default_document():
        pytest.skip("the default wording changed after that release; the merge was checked then")

    await _add_clause(db)  # a custom clause
    from app.models.tenant_policies import PolicyCategory
    from app.routers.tenant_policies import create_policy
    from app.schemas.tenant_policy import TenantPolicyCreate

    first_key = migration.DEFAULTS["general_conditions"][0]["clause_key"]
    await create_policy(_request(), TenantPolicyCreate(category=PolicyCategory.general_conditions,
                                                       clause_key=first_key, title="Ours", content="Our wording."),
                        db=db, current_user=_user())
    rows = (await db.execute(text(
        "SELECT id, tenant_id, category, clause_key, title, content, display_order FROM tenant_policies "
        "WHERE is_active IS TRUE AND tenant_id = 1 ORDER BY category, display_order, id"
    ))).mappings().all()
    assert migration._document([dict(r) for r in rows]) == await get_effective_policy_document(db, 1)
