"""set_rls_context must keep partner sessions structurally separate.

A partner session that also carried app.tenant_id would match every core
table's tenant policy and see the agency's bookings and clients. These tests
make that combination impossible to construct.
"""
import pytest

from app.db.database import set_rls_context

pytestmark = pytest.mark.asyncio


class _RecordingSession:
    def __init__(self):
        self.info = {}
        self.settings = {}

    async def execute(self, _statement, params):
        self.settings[params["setting"]] = params["value"]


async def test_partner_session_sets_only_partner_identity():
    session = _RecordingSession()
    await set_rls_context(session, partner_id=7, partner_tenant_id=3)

    assert session.settings["app.partner_id"] == "7"
    assert session.settings["app.partner_tenant_id"] == "3"
    assert session.settings["app.tenant_id"] == ""
    assert session.settings["app.user_id"] == ""
    assert session.settings["app.is_system"] == "false"
    assert session.settings["app.is_super_admin"] == "false"


async def test_staff_session_clears_partner_identity():
    session = _RecordingSession()
    await set_rls_context(session, user_id=1, tenant_id=3)

    assert session.settings["app.partner_id"] == ""
    assert session.settings["app.partner_tenant_id"] == ""


@pytest.mark.parametrize(
    "extra",
    [
        {"tenant_id": 3},
        {"user_id": 1},
        {"is_system": True},
        {"is_super_admin": True},
        {"is_investor": True},
        {"public_token": "t"},
        {"public_email": "a@b.c"},
    ],
)
async def test_partner_identity_cannot_be_combined_with_any_other(extra):
    with pytest.raises(ValueError):
        await set_rls_context(_RecordingSession(), partner_id=7, partner_tenant_id=3, **extra)


@pytest.mark.parametrize("partial", [{"partner_id": 7}, {"partner_tenant_id": 3}])
async def test_partner_identity_needs_both_partner_and_agency(partial):
    with pytest.raises(ValueError):
        await set_rls_context(_RecordingSession(), **partial)
