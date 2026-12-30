"""The agency's booking overview: contract, invoices, payments, start-trip
readiness (same check Start trip runs) and history, and nothing from another
agency. Needs a THROWAWAY Postgres: see tests/_realdb.py.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Request

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]
NOW = datetime.now(timezone.utc)


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})


def _staff(tenant_id: int):
    from app.models.users import UserRole

    return SimpleNamespace(id=tenant_id * 100, role=UserRole.tenant_staff, tenant_id=tenant_id)


@pytest_asyncio.fixture
async def db():
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)

    tables = ["tenants", "users", "clients", "vehicles", "bookings", "contracts", "invoices", "payments", "refunds", "contract_versions", "contract_originals", "receipt_originals", "booking_charges", "activity_logs"]
    async with fresh_database(tables, autoflush=False) as (session, _engine):
        from app.models.activity_log import ActivityLog
        from app.models.bookings import Booking, BookingStatus
        from app.models.clients import Client, ClientStatus
        from app.models.contracts import Contract, ContractStatus
        from app.models.invoices import Invoice, InvoiceStatus
        from app.models.payments import Payment, PaymentMethod, PaymentStatus
        from app.models.tenants import Tenant
        from app.models.users import User, UserRole
        from app.models.vehicles import Vehicle, VehicleStatus

        for t in (1, 2):
            session.add(Tenant(id=t, name=f"Agency {t}", email=f"agency{t}@example.test"))
        await session.commit()
        session.add(User(id=100, tenant_id=1, full_name="Mary Staff", email="mary@example.test",
                         password_hash="x", role=UserRole.tenant_staff))
        for cid, t in ((1, 1), (2, 2)):
            session.add(Client(id=cid, tenant_id=t, status=ClientStatus.active, first_name="C", last_name=str(cid),
                               full_name=f"C {cid}", phone=f"+25470000000{cid}", id_type="national_id", id_number=f"ID{cid}"))
        session.add_all([
            Vehicle(id=1, tenant_id=1, make="Toyota", model="Prado", year=2020, plate_number="KAA 001A",
                    status=VehicleStatus.available),
            Vehicle(id=2, tenant_id=1, make="Toyota", model="Axio", year=2018, plate_number="KAA 002A",
                    status=VehicleStatus.maintenance),
            Vehicle(id=3, tenant_id=2, make="Mazda", model="Demio", year=2017, plate_number="KAA 003A"),
        ])
        await session.commit()

        def booking(bid, cid, vid, t):
            return Booking(id=bid, booking_number=f"B{bid}", tenant_id=t, client_id=cid, vehicle_id=vid,
                           status=BookingStatus.confirmed, start_date=NOW + timedelta(days=2),
                           end_date=NOW + timedelta(days=5), total_amount=Decimal("9000"))

        session.add_all([booking(1, 1, 1, 1), booking(2, 1, 2, 1), booking(3, 2, 3, 2)])
        await session.commit()

        # Booking 1: client signed, handover checklist not signed yet, part paid.
        session.add(Contract(id=1, booking_id=1, tenant_id=1, contract_number="C-1", status=ContractStatus.signed,
                             signed_by_client=True, client_signed_at=NOW, handover_items=["Spare tyre"],
                             share_token="tok-1", share_token_expires_at=NOW + timedelta(days=3)))
        session.add(Invoice(id=1, tenant_id=1, booking_id=1, invoice_number="INV1", status=InvoiceStatus.partially_paid,
                            amount_due=Decimal("9000"), amount_paid=Decimal("4000"), due_date=NOW + timedelta(days=1)))
        session.add(Invoice(id=3, tenant_id=2, booking_id=3, invoice_number="INV3", status=InvoiceStatus.sent,
                            amount_due=Decimal("7777"), amount_paid=Decimal("0"), due_date=NOW))
        await session.commit()
        session.add(Payment(id=1, invoice_id=1, tenant_id=1, amount=Decimal("4000"), method=PaymentMethod.mpesa,
                            reference="QWE123", status=PaymentStatus.completed, paid_at=NOW, recorded_by=100,
                            notes="Self-reported by client via public payment portal."))
        await session.commit()

        def log(lid, t, target_type, target_id, action, minutes_ago, user_id=None):
            return ActivityLog(id=lid, tenant_id=t, user_id=user_id, action=action, label=action.title(),
                               target_type=target_type, target_id=target_id,
                               created_at=NOW - timedelta(minutes=minutes_ago))

        session.add_all([
            log(1, 1, "booking", 1, "booking_created", 50, user_id=100),
            log(2, 1, "contract", 1, "contract_signed", 40),
            log(3, 1, "invoice", 1, "invoice_sent", 30),
            log(4, 1, "payment", 1, "payment_received", 20, user_id=100),
            log(5, 1, "booking", 2, "booking_created", 10),   # another booking: left out
            log(6, 2, "booking", 1, "booking_created", 5),    # other agency, same id: left out
            log(7, 1, "vehicle", 1, "vehicle_updated", 1),    # the car, not the booking: left out
        ])
        await session.commit()
        yield session


async def test_everything_for_one_booking(db):
    from app.routers.booking.overview import booking_overview

    out = await booking_overview(_request(), 1, db=db, current_user=_staff(1))

    assert out.contract.contract_number == "C-1"
    assert out.contract.signed_by_client and out.contract.handover_needed
    assert out.contract.handover_signed_at is None and out.contract.share_link_active

    assert [(i.invoice_number, i.amount_due, i.amount_paid, i.balance) for i in out.invoices] == [("INV1", 9000, 4000, 5000)]
    assert [(p.amount, p.method, p.reference, p.reported_by_client) for p in out.payments] == [(4000, "mpesa", "QWE123", True)]

    r = out.readiness
    assert (r.contract_signed, r.handover_needed, r.handover_signed, r.payment_recorded) == (True, True, False, True)
    assert (r.client_active, r.vehicle_available) == (True, True)
    assert r.blockers == ["handover"]

    assert [e.action for e in out.history] == ["payment_received", "invoice_sent", "contract_signed", "booking_created"]
    assert out.history[0].actor_name == "Mary Staff" and out.history[1].actor_name is None


async def test_booking_with_nothing_yet_lists_every_blocker(db):
    from app.routers.booking.overview import booking_overview

    out = await booking_overview(_request(), 2, db=db, current_user=_staff(1))

    assert out.contract is None and out.invoices == [] and out.payments == []
    assert out.readiness.blockers == ["contract", "payment", "vehicle"]
    assert [e.id for e in out.history] == [5]


async def test_another_agency_gets_nothing(db):
    from app.core.errors import AppException
    from app.routers.booking.overview import booking_overview

    with pytest.raises(AppException):
        await booking_overview(_request(), 1, db=db, current_user=_staff(2))
