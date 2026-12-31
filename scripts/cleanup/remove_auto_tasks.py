"""Remove every automatic task, in all agencies, with its history lines.

The old system made these tasks by itself ("Complete Profile for…", "Process
Booking…"). That was switched off on 2026-11-07, so they don't come back. A task
a person wrote is kept and listed. Nothing else is touched: the cars, clients and
bookings the tasks were about all stay.

SAFE BY DEFAULT: without --confirm everything happens inside ONE transaction, is
printed, then ROLLED BACK. If anything fails, nothing at all is removed.

Take a backup first (see README.md). From the backend folder:
  read -rsp "Database address: " DATABASE_URL; echo; export DATABASE_URL
  .venv/bin/python scripts/cleanup/remove_auto_tasks.py              # practice run
  .venv/bin/python scripts/cleanup/remove_auto_tasks.py --confirm    # for real
"""
import asyncio
import os
import sys

import asyncpg


async def main():
    confirm = "--confirm" in sys.argv
    url = os.environ.get("DATABASE_URL", "").replace("postgresql+asyncpg://", "postgresql://")
    if not url:
        sys.exit("Set DATABASE_URL first (see scripts/cleanup/README.md).")
    conn = await asyncpg.connect(url, server_settings={"app.is_system": "true"})
    try:
        async with conn.transaction(readonly=True):
            rows = await conn.fetch(
                """select t.name, count(*) n, count(*) filter (where k.status::text = 'completed') done
                   from tasks k left join tenants t on t.id = k.tenant_id
                   where k.is_system_generated group by t.name order by n desc, t.name""")
            kept = await conn.fetch(
                """select t.name, k.title from tasks k left join tenants t on t.id = k.tenant_id
                   where k.is_system_generated is not true order by k.id""")
        print("CONFIRMED:" if confirm else "PRACTICE RUN (nothing will change):")
        for r in rows:
            print(f"  {r['n']:>5}  {r['name'] or '(no agency)'}" + (f"  ({r['done']} completed)" if r["done"] else ""))
        for r in kept:
            print(f"  KEPT, written by a person: {r['name']}: {r['title']}")

        tx = conn.transaction()
        await tx.start()
        try:
            gone = [r[0] for r in await conn.fetch("delete from tasks where is_system_generated returning id")]
            history = await conn.fetch(
                "delete from activity_logs where target_type = 'task' and target_id = any($1::int[]) returning id", gone)
            left = await conn.fetchval("select count(*) from tasks")
            if len(gone) != sum(r["n"] for r in rows) or left != len(kept):
                raise RuntimeError("The tasks changed while this ran. Run it again.")
        except Exception:
            await tx.rollback()
            print("\nSomething failed, so NOTHING was removed:")
            raise
        print(f"\nGoes: {len(gone)} tasks and {len(history)} history lines about them. Tasks left: {left}")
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
