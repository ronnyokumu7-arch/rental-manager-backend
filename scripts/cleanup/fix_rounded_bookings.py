"""Correct the two bookings whose agreed total lost or gained a cent.

In September and October 2026 the invoice screen split an agreed total into a daily
rate and multiplied it back:
  B202609003   23,000 / 3 days = 7,666.67 a day = 23,000.01 (paid 23,000: stuck on "partly paid")
  B202610001   13,000 / 3 days = 4,333.33 a day = 12,999.99 (last payment recorded as 12,599.99)

Each one goes to what was agreed, the way the app records it now: the booking gets
back its original daily rate and price, the invoice charges the agreed total, and a
lower total is a discount. The signed contracts keep reading exactly as they do today.

SAFE BY DEFAULT: without --confirm everything happens inside ONE transaction, is
printed, then ROLLED BACK. A booking that no longer has the exact figures above is
left alone, so running this twice does nothing the second time.

Take a backup first (see README.md). Release the backend first too. From the backend folder:
  read -rsp "Database address: " DATABASE_URL; echo; export DATABASE_URL
  .venv/bin/python -W ignore scripts/cleanup/fix_rounded_bookings.py                                      # practice run
  .venv/bin/python -W ignore scripts/cleanup/fix_rounded_bookings.py --confirm                            # B202609003 only
  .venv/bin/python -W ignore scripts/cleanup/fix_rounded_bookings.py --october-payment=12600 --confirm    # both

--october-payment is the amount in the M-Pesa message of B202610001's last payment.
Only 12600 is accepted: with any other amount the booking needs a closer look.
"""
import asyncio
import os
import sys
from decimal import Decimal as D

if not os.environ.get("DATABASE_URL"):
    sys.exit("Set DATABASE_URL first (see the top of this file).")
sys.path.insert(0, os.getcwd())
# The app's settings must load, but nothing here signs, decrypts or uses the cache.
os.environ.setdefault("SECRET_KEY", "not-used-by-this-script-0123456789")
os.environ.setdefault("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:1/0")

from sqlalchemy import select, text  # noqa: E402

import app.models.airport_transfer  # noqa: E402,F401
from app.db.database import AsyncSessionLocal, engine, set_rls_context  # noqa: E402
from app.models.bookings import Booking  # noqa: E402
from app.models.contracts import Contract  # noqa: E402
from app.models.invoices import Invoice, InvoiceStatus  # noqa: E402
from app.models.payments import Payment, PaymentStatus  # noqa: E402
from app.models.vehicles import Vehicle  # noqa: E402
from app.services import contract_price, contract_terms  # noqa: E402
from app.services.invoice_sync import note_price_change  # noqa: E402
from app.services.invoices import calculate_invoice_adjustment  # noqa: E402

FIXES = [
    dict(number="B202609003", days=3, rate=D("7666.67"), total=D("23000.01"), paid=D("23000.00"),
         true_rate=D("9000"), true_total=D("27000"), agreed=D("23000"), payment=None),
    dict(number="B202610001", days=3, rate=D("4333.33"), total=D("12999.99"), paid=D("12999.99"),
         true_rate=D("4000"), true_total=D("12000"), agreed=D("13000"), payment=(D("12599.99"), D("12600"))),
]


async def one(db, stmt):
    rows = (await db.execute(stmt)).scalars().all()
    return rows[0] if len(rows) == 1 else None


async def payments_of(db, invoice):
    return (await db.execute(select(Payment).where(
        Payment.invoice_id == invoice.id, Payment.status == PaymentStatus.completed).order_by(Payment.id))).scalars().all()


def line(label, before, after):
    print(f"    {label:<22}{before!s:>14}  ->  {after!s}")


async def fix(db, f) -> bool:
    print(f"\n{f['number']}")
    booking = await one(db, select(Booking).where(
        Booking.booking_number == f["number"], Booking.daily_rate == f["rate"], Booking.billable_days == f["days"],
        Booking.total_amount == f["total"], Booking.computed_total == f["total"]))
    invoice = booking and await one(db, select(Invoice).where(
        Invoice.booking_id == booking.id, Invoice.doc_type == "invoice", Invoice.status != InvoiceStatus.void,
        Invoice.invoice_kind == "booking"))
    if invoice is None or (invoice.amount_due, invoice.amount_paid) != (f["total"], f["paid"]) or invoice.discount_amount:
        print("    Left alone: its figures aren't the ones expected (already corrected, or changed since).")
        return False
    payments = await payments_of(db, invoice)
    if sum(p.amount for p in payments) != f["paid"]:
        print("    Left alone: its payments don't add up to what the invoice says was paid.")
        return False

    # 1. The signed contract keeps what it shows today (it was signed before contracts kept a copy).
    contract = await one(db, select(Contract).where(Contract.booking_id == booking.id))
    if contract is not None and contract.signed_by_client and not contract_price.signed_snapshot(contract):
        vehicle = await db.get(Vehicle, booking.vehicle_id)
        contract.signed_terms = contract_terms.terms_for(contract, booking, vehicle)
        contract_price.freeze(contract, await contract_price.live_snapshot(db, booking))
        print(f"    Contract {contract.contract_number}: kept as signed, {contract.signed_terms['snapshot']['price']['total']}")

    # 2. The payment that was recorded a cent short.
    if f["payment"]:
        wrong, right = f["payment"]
        found = [p for p in payments if p.amount == wrong]
        if len(found) != 1:
            raise SystemExit("    Stopped: expected exactly one payment of " + str(wrong))
        line("Payment", wrong, right)
        found[0].amount = right

    # 3. The booking's own price, and the agreed total on its invoice.
    due, discount, percent = calculate_invoice_adjustment(f["true_total"], f["agreed"])
    line("Daily rate", booking.daily_rate, f["true_rate"])
    line("Original price", booking.total_amount, f["true_total"])
    line("Invoice total", invoice.amount_due, due)
    line("Discount", invoice.discount_amount, discount)
    booking.daily_rate = f["true_rate"]
    booking.total_amount = booking.computed_total = f["true_total"]
    invoice.amount_due, invoice.discount_amount, invoice.discount_percent = due, discount, percent
    paid = sum(p.amount for p in payments)
    line("Paid", invoice.amount_paid, paid)
    line("Status", invoice.status.value, "paid" if paid >= due else invoice.status.value)
    invoice.amount_paid = paid
    if paid >= due:
        invoice.status = InvoiceStatus.paid
        invoice.paid_at = invoice.paid_at or max(p.paid_at or p.created_at for p in payments)
    note_price_change(booking, invoice, f["true_total"])
    await db.flush()
    kept = (await db.execute(text("select count(*) from receipt_originals where invoice_id = :i"), {"i": invoice.id})).scalar_one()
    if kept:
        print(f"    Note: {kept} receipt(s) already printed for this invoice. If the amount moved, they show as replaced.")
    return True


async def main():
    confirm = "--confirm" in sys.argv
    given = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--october-payment=")), None)
    if given is not None and D(given) != D("12600"):
        sys.exit("Only 12600 is accepted for --october-payment. With another amount, look at the booking first.")
    async with AsyncSessionLocal() as db:
        await set_rls_context(db, is_system=True)
        changed = 0
        for f in FIXES:
            if f["payment"] and confirm and given is None:
                print(f"\n{f['number']}\n    Skipped: check the M-Pesa message, then add --october-payment=12600.")
                continue
            changed += await fix(db, f)
        if confirm and changed:
            await db.commit()
            print(f"\nSaved: {changed} booking(s) corrected.")
        else:
            await db.rollback()
            print("\nNothing was changed." + ("" if confirm else " This was a practice run: add --confirm to save."))
    await engine.dispose()


asyncio.run(main())
