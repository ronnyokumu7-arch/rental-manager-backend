"""Remove test BOOKINGS of one agency for good, and keep their clients and cars.

Each booking goes with its invoices, payments, contract, refunds and activity (the
same steps as remove_test_records.py, which removes whole clients).

SAFE BY DEFAULT: without --confirm everything happens inside ONE transaction, is
printed, then ROLLED BACK. If anything fails, nothing at all is removed.
It refuses (and removes nothing) when a number isn't found in that agency, or when a
booking is still active, confirmed or pending. Add --not-started to also allow confirmed
and pending ones (a trip that is running is always refused). Two agencies can use the same booking
number, so the agency must be given.

Take a backup first (see README.md). From the backend folder:
  read -rsp "Database address: " DATABASE_URL; echo; export DATABASE_URL
  .venv/bin/python scripts/cleanup/remove_test_bookings.py --agency=ID --bookings=B1,B2             # practice
  .venv/bin/python scripts/cleanup/remove_test_bookings.py --agency=ID --bookings=B1,B2 --confirm   # for real
"""
import asyncio
import os
import sys

import asyncpg

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from remove_test_records import Remover, id_list  # noqa: E402

FINISHED = ("completed", "cancelled")
NOT_STARTED = ("confirmed", "pending")
INCOME = "select coalesce(sum(amount), 0) from payments where tenant_id = $1 and status::text = 'completed'"


async def main():
    confirm = "--confirm" in sys.argv
    allowed = FINISHED + (NOT_STARTED if "--not-started" in sys.argv else ())
    agency = id_list("agency")
    numbers = next((a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--bookings=")), "")
    numbers = sorted({n.strip().upper() for n in numbers.split(",") if n.strip()})
    if len(agency) != 1 or not numbers:
        sys.exit(__doc__)
    url = os.environ.get("DATABASE_URL", "").replace("postgresql+asyncpg://", "postgresql://")
    if not url:
        sys.exit("Set DATABASE_URL first (see scripts/cleanup/README.md).")

    conn = await asyncpg.connect(url, server_settings={"app.is_system": "true"})
    try:
        rows = await conn.fetch(
            """select b.id, b.booking_number, b.status::text status, c.full_name, t.name agency,
                      (select coalesce(sum(p.amount), 0) from payments p join invoices i on i.id = p.invoice_id
                       where i.booking_id = b.id and p.status::text = 'completed') paid
               from bookings b join tenants t on t.id = b.tenant_id left join clients c on c.id = b.client_id
               where b.tenant_id = $1 and b.booking_number = any($2::text[]) order by b.booking_number""",
            agency[0], numbers)
        found = [r["booking_number"] for r in rows]
        refused = [f"{n}: not found in this agency" for n in numbers if n not in found]
        refused += [f"{n}: more than one booking has this number" for n in sorted(set(found)) if found.count(n) > 1]
        refused += [f"{r['booking_number']}: still {r['status']}" for r in rows if r["status"] not in allowed]
        if refused:
            sys.exit("Refused, nothing done:\n  " + "\n  ".join(refused))

        print(("CONFIRMED" if confirm else "PRACTICE RUN (nothing will change)") + f": {rows[0]['agency']}")
        for r in rows:
            print(f"  {r['booking_number']}  {r['status']:<10} {(r['full_name'] or '')[:28]:<28} paid {r['paid']:>12,.2f}")

        rm = Remover(conn)
        tx = conn.transaction()
        await tx.start()
        try:
            before = await conn.fetchval(INCOME, agency[0])
            await rm.bookings([r["id"] for r in rows])
            after = await conn.fetchval(INCOME, agency[0])
            if before - after != sum(r["paid"] for r in rows):
                raise RuntimeError("The payments removed don't match the bookings listed.")
        except Exception:
            await tx.rollback()
            print("\nSomething failed, so NOTHING was removed:")
            raise
        print("\nGoes:")
        for label, n in rm.report.items():
            if n:
                print(f"  {n:>6}  {label}")
        print(f"\nThis agency's payments: {before:,.2f}  ->  {after:,.2f}")
        if confirm:
            await tx.commit()
            print("\nDone: removed for good. Lists may show them for up to 5 more minutes (cache).")
        else:
            await tx.rollback()
            print("\nNothing was changed. This was a practice run: add --confirm to remove for real.")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
