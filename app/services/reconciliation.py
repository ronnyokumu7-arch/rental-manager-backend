"""
Reconciliation job — the lifecycle's safety net (runs on schedule).

✅ Multi-tenant safe: iterates per tenant; every query is tenant-scoped.
✅ Conservative: only auto-fixes unambiguous drift; anything uncertain is logged
  as an issue for human review (never guessed).
✅ Never starts or ends a trip: only staff know whether the client has the car
  (reminders are in app/jobs/booking_jobs.py).
✅ Cache-aware: invalidates booking/vehicle/invoice caches after each tenant
  commit so the dashboard reflects changes instantly (no 300s delay).

Jobs:
  1. fix_booking_vehicle_drift  — booking/vehicle status out of sync
  2. mark_overdue_invoices      — sent/partially_paid past due_date → overdue
"""
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.bookings import Booking, BookingStatus
from app.models.invoices import Invoice, InvoiceStatus
from app.models.tenants import Tenant
from app.models.vehicles import Vehicle, VehicleStatus
from app.services.cache import (
    invalidate_booking_cache, invalidate_vehicle_cache, invalidate_invoice_cache,
)


# ─── 1. BOOKING ↔ VEHICLE DRIFT ────────────────────────────────────────────
async def fix_booking_vehicle_drift(db: AsyncSession, tenant_id: int, report: dict) -> int:
    fixed = 0

    # (a) Active booking but vehicle not rented → set rented (if it was available).
    active_stmt = (
        select(Booking).options(selectinload(Booking.vehicle))
        .where(
            Booking.tenant_id == tenant_id,
            Booking.status == BookingStatus.active,
            Booking.is_archived == False,
        )
    )
    for b in (await db.execute(active_stmt)).scalars().all():
        v = b.vehicle
        if not v:
            continue
        if v.status == VehicleStatus.available:
            v.status = VehicleStatus.rented
            fixed += 1
        elif v.status != VehicleStatus.rented:
            report["issues"].append(
                f"booking {b.id} active but vehicle {v.id} in {v.status.value} — needs review"
            )

    # (b) Vehicle rented but NO active booking → free it (flag mileage).
    rented_stmt = select(Vehicle).where(
        Vehicle.tenant_id == tenant_id, Vehicle.status == VehicleStatus.rented,
    )
    for v in (await db.execute(rented_stmt)).scalars().all():
        has_active = (await db.execute(
            select(Booking.id).where(
                Booking.vehicle_id == v.id,
                Booking.status == BookingStatus.active,
                Booking.is_archived == False,
            )
        )).scalars().first()
        if not has_active:
            v.status = VehicleStatus.available
            v.mileage_due = True
            fixed += 1

    return fixed


# ─── 2. OVERDUE INVOICES ───────────────────────────────────────────────────
async def mark_overdue_invoices(db: AsyncSession, tenant_id: int) -> int:
    now = datetime.now(timezone.utc)
    stmt = select(Invoice).where(
        Invoice.tenant_id == tenant_id,
        Invoice.status.in_([InvoiceStatus.sent, InvoiceStatus.partially_paid]),
        Invoice.due_date < now,
    )
    marked = 0
    for inv in (await db.execute(stmt)).scalars().all():
        inv.status = InvoiceStatus.overdue
        marked += 1
    return marked


# ─── PER-TENANT ORCHESTRATOR ───────────────────────────────────────────────
async def reconcile_tenant(db: AsyncSession, tenant_id: int) -> dict:
    report = {"tenant_id": tenant_id, "drift_fixed": 0,
              "overdue_marked": 0, "issues": []}
    report["drift_fixed"] = await fix_booking_vehicle_drift(db, tenant_id, report)
    report["overdue_marked"] = await mark_overdue_invoices(db, tenant_id)
    return report


# ─── ENTRYPOINT (called by your scheduler) ─────────────────────────────────
async def run_reconciliation_job() -> list:
    """Iterate ALL tenants, reconcile each in its own transaction."""
    from app.db.database import AsyncSessionLocal, set_system_rls_context

    results = []
    async with AsyncSessionLocal() as db:
        await set_system_rls_context(db)
        tenant_ids = (await db.execute(select(Tenant.id))).scalars().all()

    for tid in tenant_ids:
        async with AsyncSessionLocal() as db:
            try:
                await set_system_rls_context(db)
                report = await reconcile_tenant(db, tid)
                await db.commit()

                # ✅ Invalidate caches so the dashboard flips instantly (no 300s delay)
                await invalidate_booking_cache(tid)
                await invalidate_vehicle_cache(tid)
                await invalidate_invoice_cache(tid)

                if report["drift_fixed"] or report["issues"]:
                    print(f"🔁 reconciliation tenant {tid}: {report}")
                results.append(report)
            except Exception as e:
                await db.rollback()
                print(f"❌ reconciliation failed for tenant {tid}: {e}")
    return results
