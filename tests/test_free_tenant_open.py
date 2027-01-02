"""The free tenant (Royride) can never be locked out, billed or closed. Every other
agency keeps the normal rules."""
import inspect
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)
from app.core.config import get_settings
from app.core.errors import AppException, AuthorizationError
from app.core.free_tenant import keep_free_tenant_open
from app.models.tenants import SubscriptionStatus
from app.models.users import UserRole

FREE, OTHER = 71, 72
PAST = datetime.now(timezone.utc) - timedelta(days=60)


@pytest.fixture(autouse=True)
def free_tenant(monkeypatch):
    monkeypatch.setattr(get_settings(), "free_tenant_id", FREE)


class Db:
    """Every agency looks unpaid, long past its grace period."""

    def __init__(self, status=SubscriptionStatus.past_due):
        self.tenant = SimpleNamespace(
            subscription_status=status, grace_period_ends_at=PAST, trial_ends_at=PAST,
            billing_cycle="pay_as_you_go", is_active=True, is_archived=False,
        )
        self.added = []

    async def execute(self, *_a):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: self.tenant),
                               scalar_one_or_none=lambda: PAST)

    async def get(self, *_a):
        return self.tenant

    def add(self, row):
        self.added.append(row)


def _staff(tenant_id):
    return SimpleNamespace(id=1, role=UserRole.tenant_admin, tenant_id=tenant_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [
    SubscriptionStatus.past_due, SubscriptionStatus.suspended, SubscriptionStatus.cancelled,
])
async def test_no_subscription_state_locks_the_free_tenant_out(status):
    from app.dependencies.subscription import require_active_subscription

    me = _staff(FREE)
    assert await require_active_subscription(current_user=me, db=Db(status)) is me
    with pytest.raises(AuthorizationError):
        await require_active_subscription(current_user=_staff(OTHER), db=Db(status))


@pytest.mark.asyncio
async def test_unpaid_commission_never_locks_the_free_tenant(monkeypatch):
    from app.dependencies import commission_lock

    db = Db()
    db.tenant.grace_period_days = 3  # the same stand-in row answers for the platform settings
    me = _staff(FREE)
    assert await commission_lock.require_not_commission_locked(db=db, current_user=me) is me
    with pytest.raises(AppException) as locked:
        await commission_lock.require_not_commission_locked(db=db, current_user=_staff(OTHER))
    assert locked.value.status_code == 402


@pytest.mark.asyncio
async def test_the_free_tenant_sees_no_payment_warning(monkeypatch):
    from app.core import free_period
    from app.dependencies import subscription

    monkeypatch.setattr(free_period, "billing_paused", lambda now=None: False)  # after the free period

    async def nothing(*_a):
        return None

    monkeypatch.setattr(subscription, "get_cached_subscription_warning", nothing)
    monkeypatch.setattr(subscription, "set_cached_subscription_warning", nothing)
    assert await subscription.get_subscription_warning(current_user=_staff(FREE), db=Db()) is None
    assert (await subscription.get_subscription_warning(current_user=_staff(OTHER), db=Db()))["code"] == "PAST_DUE"


@pytest.mark.asyncio
async def test_the_free_tenant_is_never_charged_commission():
    from app.services.booking_lifecycle import BookingLifecycleService

    booking = SimpleNamespace(id=5)

    class NothingChargedYet(Db):
        async def execute(self, stmt, *a, **k):
            if "FROM commission_events" in str(stmt):
                return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: None))
            return await super().execute(stmt, *a, **k)

    db = NothingChargedYet()
    db.tenant.commission_amount = 150
    await BookingLifecycleService._create_commission_event(db, booking, FREE, None)
    assert db.added == []
    await BookingLifecycleService._create_commission_event(db, booking, OTHER, None)
    assert len(db.added) == 1


def _closing_routes():
    from app.routers import subscriptions
    from app.routers.tenant import core, lifecycle
    from app.routers.vault import tenants as vault
    from app.schemas.tenant import TenantUpdate

    why = SimpleNamespace(reason="x")
    late = TenantUpdate(subscription_status="past_due")
    return [
        (lifecycle.suspend_tenant, dict(tenant_id=FREE, payload=why)),
        (lifecycle.archive_tenant, dict(tenant_id=FREE, payload=why)),
        (lifecycle.delete_tenant, dict(tenant_id=FREE, hard_delete=False)),
        (vault.hard_delete_vault_tenant, dict(tenant_id=FREE)),
        (core.update_tenant, dict(tenant_id=FREE, payload=late)),
        (subscriptions.suspend_subscription, dict(subscription_id=9)),
        (subscriptions.cancel_subscription, dict(subscription_id=9)),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("which", range(7))
async def test_nobody_can_close_the_free_tenant(monkeypatch, which):
    from app.routers import subscriptions

    async def its_subscription(*_a):
        return SimpleNamespace(tenant_id=FREE, status=SubscriptionStatus.active)

    monkeypatch.setattr(subscriptions, "_get_authorized_subscription", its_subscription)
    route, args = _closing_routes()[which]
    db = Db(SubscriptionStatus.active)
    boss = SimpleNamespace(id=1, role=UserRole.super_admin, tenant_id=None)
    with pytest.raises(AuthorizationError) as refused:
        await inspect.unwrap(route)(request=None, db=db, current_user=boss, **args)
    assert refused.value.detail["title"] == "Protected Agency"
    assert db.tenant.is_active and db.tenant.subscription_status == SubscriptionStatus.active


def test_other_agencies_can_still_be_closed():
    keep_free_tenant_open(OTHER)
    keep_free_tenant_open(None)
