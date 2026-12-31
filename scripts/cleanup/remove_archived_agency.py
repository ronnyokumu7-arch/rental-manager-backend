"""Remove one ARCHIVED agency for good, with everything inside it: its logins,
clients, cars, invites, settings and history.

SAFE BY DEFAULT: without --confirm everything happens inside ONE transaction, is
printed, then ROLLED BACK. If anything fails, nothing at all is removed.
It refuses (and removes nothing) unless exactly one agency has that name, it is
archived, and it has no bookings, invoices, payments or partners.

Take a backup first (see README.md). From the backend folder:
  read -rsp "Database address: " DATABASE_URL; echo; export DATABASE_URL
  .venv/bin/python scripts/cleanup/remove_archived_agency.py --name="AGENCY NAME"              # practice run
  .venv/bin/python scripts/cleanup/remove_archived_agency.py --name="AGENCY NAME" --confirm    # for real

Uploaded files (photos, documents) stay in file storage; only database records go.
"""
import asyncio
import os
import sys

import asyncpg

MUST_BE_EMPTY = ("bookings", "invoices", "payments", "partners")


async def counts(conn, agency=None):
    """Rows per table: all of them, or only this agency's."""
    tables = [r[0] for r in await conn.fetch(
        """select t.tablename from pg_tables t join information_schema.columns c
             on c.table_schema = 'public' and c.table_name = t.tablename and c.column_name = 'tenant_id'
           where t.schemaname = 'public' order by 1""")]
    where, args = ("where tenant_id = $1", [agency]) if agency else ("where tenant_id is not null", [])
    return {t: await conn.fetchval(f'select count(*) from "{t}" {where}', *args) for t in tables}


async def main():
    confirm = "--confirm" in sys.argv
    name = next((a.split("=", 1)[1].strip() for a in sys.argv[1:] if a.startswith("--name=")), "")
    if not name:
        sys.exit(__doc__)
    url = os.environ.get("DATABASE_URL", "").replace("postgresql+asyncpg://", "postgresql://")
    if not url:
        sys.exit("Set DATABASE_URL first (see scripts/cleanup/README.md).")
    conn = await asyncpg.connect(url, server_settings={"app.is_system": "true"})
    try:
        found = await conn.fetch("select id, name, email, is_archived from tenants where name = $1", name)
        if len(found) != 1:
            sys.exit(f'Refused, nothing done: {len(found)} agencies are called exactly "{name}".')
        agency = found[0]
        inside = await counts(conn, agency["id"])
        refused = [] if agency["is_archived"] else ["it is not archived"]
        refused += [f"it has {inside[t]} {t}" for t in MUST_BE_EMPTY if inside[t]]
        if refused:
            sys.exit(f"Refused, nothing done. {agency['name']}: " + ", ".join(refused))

        print(("CONFIRMED" if confirm else "PRACTICE RUN (nothing will change)") + f": {agency['name']}  {agency['email']}")
        for u in await conn.fetch("select full_name, email from users where tenant_id = $1 order by id", agency["id"]):
            print(f"  login   {u['full_name']}  {u['email']}")
        for v in await conn.fetch("select make, model, plate_number from vehicles where tenant_id = $1 order by id", agency["id"]):
            print(f"  car     {v['make']} {v['model']}  {v['plate_number']}")
        for c in await conn.fetch("select full_name from clients where tenant_id = $1 order by id", agency["id"]):
            print(f"  client  {c['full_name']}")

        tx = conn.transaction()
        await tx.start()
        try:
            inside, before = await counts(conn, agency["id"]), await counts(conn)
            await conn.execute("delete from tenants where id = $1", agency["id"])
            after = await counts(conn)
            wrong = [t for t in before if before[t] - after[t] != inside[t]]
            if wrong:
                raise RuntimeError("Other agencies' records would change too: " + ", ".join(wrong))
        except Exception:
            await tx.rollback()
            print("\nSomething failed, so NOTHING was removed:")
            raise
        print("\nGoes with the agency:")
        for table, n in inside.items():
            if n:
                print(f"  {n:>5}  {table.replace('_', ' ')}")
        print("Other agencies' records: unchanged")
        if confirm:
            await tx.commit()
            print("\nDone: removed for good. Lists may show it for up to 5 more minutes (cache).")
        else:
            await tx.rollback()
            print("\nNothing was changed. This was a practice run: add --confirm to remove for real.")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
