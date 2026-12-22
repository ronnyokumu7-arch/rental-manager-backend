import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-contract-test-only")
os.environ.setdefault("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://test:test@localhost:5432/contract_regeneration_test",
)

from app.core.errors import BadRequestError
from app.models.contracts import Contract, ContractStatus
from app.services import contracts as contract_service


class FirstResult:
    def __init__(self, value):
        self.value = value

    def scalars(self):
        return self

    def first(self):
        return self.value


class ContractSession:
    def __init__(self, values):
        self.values = list(values)
        self.deleted = []
        self.flushes = 0
        self.commits = 0

    async def execute(self, _statement):
        return FirstResult(self.values.pop(0))

    async def delete(self, value):
        self.deleted.append(value)

    async def flush(self):
        self.flushes += 1

    async def commit(self):
        self.commits += 1

    async def refresh(self, _value):
        return None


@pytest.mark.asyncio
async def test_regeneration_rejects_signed_contract_without_deleting_it():
    booking = SimpleNamespace(id=12, tenant_id=4)
    signed_contract = Contract(
        booking_id=booking.id,
        tenant_id=booking.tenant_id,
        status=ContractStatus.signed,
    )
    db = ContractSession([booking, signed_contract])

    with pytest.raises(BadRequestError, match="A signed contract cannot be regenerated"):
        await contract_service.regenerate_contract_for_booking(booking.id, booking.tenant_id, db)

    assert db.deleted == []
    assert db.commits == 0


@pytest.mark.asyncio
async def test_regeneration_replaces_unsigned_contract_atomically(monkeypatch):
    booking = SimpleNamespace(id=12, tenant_id=4)
    existing_contract = Contract(
        booking_id=booking.id,
        tenant_id=booking.tenant_id,
        status=ContractStatus.sent,
    )
    replacement = Contract(
        booking_id=booking.id,
        tenant_id=booking.tenant_id,
        status=ContractStatus.draft,
    )
    db = ContractSession([booking, existing_contract])

    async def ensure_replacement(_booking, _db):
        return replacement

    monkeypatch.setattr(contract_service, "ensure_contract_for_booking", ensure_replacement)

    result = await contract_service.regenerate_contract_for_booking(booking.id, booking.tenant_id, db)

    assert result is replacement
    assert db.deleted == [existing_contract]
    assert db.flushes == 1
    assert db.commits == 1


@pytest.mark.asyncio
async def test_regeneration_keeps_the_link_the_client_already_has(monkeypatch):
    from datetime import datetime, timedelta, timezone

    booking = SimpleNamespace(id=12, tenant_id=4)
    expires = datetime.now(timezone.utc) + timedelta(days=12)
    existing_contract = Contract(
        booking_id=booking.id,
        tenant_id=booking.tenant_id,
        status=ContractStatus.sent,
        share_token="link-already-with-client",
        share_token_expires_at=expires,
    )
    replacement = Contract(
        booking_id=booking.id,
        tenant_id=booking.tenant_id,
        status=ContractStatus.draft,
    )
    db = ContractSession([booking, existing_contract])

    async def ensure_replacement(_booking, _db):
        return replacement

    monkeypatch.setattr(contract_service, "ensure_contract_for_booking", ensure_replacement)

    result = await contract_service.regenerate_contract_for_booking(booking.id, booking.tenant_id, db)

    assert result.share_token == "link-already-with-client"
    assert result.share_token_expires_at == expires
    assert result.status == ContractStatus.sent


@pytest.mark.asyncio
async def test_regeneration_of_an_unshared_draft_stays_a_draft(monkeypatch):
    booking = SimpleNamespace(id=12, tenant_id=4)
    existing_contract = Contract(
        booking_id=booking.id,
        tenant_id=booking.tenant_id,
        status=ContractStatus.draft,
    )
    replacement = Contract(
        booking_id=booking.id,
        tenant_id=booking.tenant_id,
        status=ContractStatus.draft,
    )
    db = ContractSession([booking, existing_contract])

    async def ensure_replacement(_booking, _db):
        return replacement

    monkeypatch.setattr(contract_service, "ensure_contract_for_booking", ensure_replacement)

    result = await contract_service.regenerate_contract_for_booking(booking.id, booking.tenant_id, db)

    assert result.share_token is None
    assert result.status == ContractStatus.draft
