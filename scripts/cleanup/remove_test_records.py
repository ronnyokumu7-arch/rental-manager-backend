"""Remove test agencies, partners, staff and clients for good, with everything
linked to them.

SAFE BY DEFAULT: without --confirm it does every delete inside ONE transaction,
prints what would go, then ROLLS BACK. Nothing changes until you add --confirm.
If anything fails, nothing at all is removed.

It re-checks every ID with the finder's rules and refuses (removes nothing) when:
  - an agency, partner or staff member has a proper email;
  - a client has a proper email, a real Kenyan mobile and a real-looking name;
  - an invoice or refund given with --invoices / --refunds still belongs to a booking;
  - a staff member is the platform super-admin, or the owner / last admin of an
    agency that is being kept.

Take a backup first. Run from the backend folder, with the IDs from the finder:
  read -rsp "Database address: " DATABASE_URL; echo; export DATABASE_URL
  .venv/bin/python scripts/cleanup/remove_test_records.py \
      --agencies=3,9 --partners=4 --staff=17,18 --clients=12,15,40 --left-behind   # practice run
  ... same line ... --confirm                                                        # for real
--left-behind also removes every record that has lost its booking, client or
record (the finder's LEFT BEHIND list), including what this run cuts loose.

Uploaded files (photos, ID scans, PDFs) stay in file storage; only database records go.
"""
import asyncio
import importlib.util
import os
import sys

import asyncpg

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.getcwd())
_spec = importlib.util.spec_from_file_location("finder", os.path.join(HERE, "find_test_records.py"))
finder = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(finder)
email_problem, phone_problem = finder.email_problem, finder.phone_problem


def id_list(flag):
    for arg in sys.argv[1:]:
        if arg.startswith(f"--{flag}="):
            return sorted({int(x) for x in arg.split("=", 1)[1].replace(" ", "").split(",") if x})
    return []


class Remover:
    def __init__(self, conn):
        self.conn = conn
        self.report: dict[str, int] = {}

    def count(self, label, n):
        self.report[label] = self.report.get(label, 0) + n

    async def ids(self, sql, *args):
        return [r[0] for r in await self.conn.fetch(sql, *args)]

    async def run(self, label, sql, *args):
        n = int((await self.conn.execute(sql, *args)).split()[-1])
        self.count(label, n)
        return n

    async def ledger(self, where, ids):
        """Partner earnings entries: an entry that reverses another blocks it, so newest layer first."""
        layer = await self.ids(f"select id from partner_ledger_entries where {where} = any($1::int[])", ids)
        seen, layers = set(layer), []
        while layer:
            layers.append(layer)
            layer = [i for i in await self.ids(
                "select id from partner_ledger_entries where reverses_entry_id = any($1::int[])", layer) if i not in seen]
            seen.update(layer)
        for layer in reversed(layers):
            await self.run("partner earnings entries", "delete from partner_ledger_entries where id = any($1::int[])", layer)

    async def loose_references(self, targets: dict[str, list[int]], urls: list[str]):
        """Activity, tasks and notifications that point at removed records by number or link."""
        for table in ("activity_logs", "tasks"):
            for kind, ids in targets.items():
                if ids:
                    await self.run(table.replace("_", " "),
                                   f"delete from {table} where target_type = $1 and target_id = any($2::int[])", kind, ids)
        if urls:
            await self.run("notifications",
                           "delete from notifications where split_part(split_part(action_url, '?', 1), '#', 1) = any($1::text[])",
                           urls)

    async def bookings(self, B, client_ids=()):
        """Bookings and everything under them. Invoices, refunds and quotations would otherwise stay behind unlinked."""
        if not B and not client_ids:
            return
        I = await self.ids("select id from invoices where booking_id = any($1::int[])", B)
        P = await self.ids("select id from payments where invoice_id = any($1::int[])", I)
        C = await self.ids("select id from contracts where booking_id = any($1::int[])", B)
        R = await self.ids("select id from refunds where booking_id = any($1::int[])", B)
        T = await self.ids("select id from partner_trips where booking_id = any($1::int[])", B)
        await self.ledger("trip_id", T)
        await self.run("partner trips", "delete from partner_trips where id = any($1::int[])", T)
        await self.run("refunds", "delete from refunds where id = any($1::int[])", R)
        self.count("payments", len(P))
        await self.run("invoices", "delete from invoices where id = any($1::int[])", I)
        await self.run("quotations",
                       "delete from quotations where booking_id = any($1::int[]) or client_id = any($2::int[])",
                       B, list(client_ids))
        await self.loose_references(
            {"booking": B, "invoice": I, "payment": P, "contract": C, "refund": R},
            [f"/dashboard/bookings/{i}" for i in B])
        await self.run("bookings (with contracts, charges, transfers, commission)",
                       "delete from bookings where id = any($1::int[])", B)

    async def partner_rows(self, partner_ids):
        """Every partner_* table that points at these partners, in whatever order the links allow."""
        tables = [r[0] for r in await self.conn.fetch(
            """select distinct c.conrelid::regclass::text from pg_constraint c
               join pg_attribute a on a.attrelid = c.conrelid and a.attnum = c.conkey[1]
               where c.contype = 'f' and c.confrelid = 'partners'::regclass and a.attname = 'partner_id'""")]
        await self.ledger("partner_id", partner_ids)
        # Cars are removed on their own (after their quotations), not here.
        pending = [t for t in tables if t not in ("partner_ledger_entries", "vehicles")]
        for _ in range(len(pending) + 1):
            if not pending:
                break
            still = []
            for table in pending:
                sp = self.conn.transaction()
                await sp.start()
                try:
                    n = int((await self.conn.execute(
                        f"delete from {table} where partner_id = any($1::int[])", partner_ids)).split()[-1])
                    await sp.commit()
                    self.count(table.replace("_", " "), n)
                except asyncpg.ForeignKeyViolationError:
                    await sp.rollback()
                    still.append(table)
            if still == pending:
                raise RuntimeError(f"Could not clear partner records in: {', '.join(still)}")
            pending = still


async def main():
    confirm = "--confirm" in sys.argv
    agencies, partners, staff, clients = (id_list(k) for k in ("agencies", "partners", "staff", "clients"))
    loose_invoices, loose_refunds = id_list("invoices"), id_list("refunds")
    sweep = "--left-behind" in sys.argv
    if not any((agencies, partners, staff, clients, loose_invoices, loose_refunds, sweep)):
        sys.exit(__doc__)
    url = os.environ.get("DATABASE_URL", "").replace("postgresql+asyncpg://", "postgresql://")
    if not url:
        sys.exit("Set DATABASE_URL first (see scripts/cleanup/README.md).")

    conn = await asyncpg.connect(url, server_settings={"app.is_system": "true"})
    try:
        # ── Re-check every ID before anything happens ──
        refused = []
        found = {}
        for kind, table, ids, cols in (
            ("agency", "tenants", agencies, "id, name, email"),
            ("partner", "partners", partners, "id, full_name name, email, tenant_id"),
            ("staff", "users", staff, "id, full_name name, email, tenant_id, role::text role, is_tenant_owner"),
            ("client", "clients", clients, "id, full_name name, email, phone, tenant_id"),
        ):
            rows = await conn.fetch(f"select {cols} from {table} where id = any($1::int[]) order by id", ids)
            found[kind] = rows
            missing = set(ids) - {r["id"] for r in rows}
            refused += [f"{kind} {i}: does not exist" for i in sorted(missing)]
            for r in rows:
                if kind == "client":
                    if not finder.client_problems(r["name"], r["email"], r["phone"]):
                        refused.append(f"client {r['id']} {r['name']}: proper email, real phone and real name")
                elif not email_problem(r["email"]):
                    refused.append(f"{kind} {r['id']} {r['name']}: has a proper email ({r['email']})")
        for r in found["staff"]:
            if r["role"] == "super_admin":
                refused.append(f"staff {r['id']} {r['name']}: platform super-admin")
            elif r["tenant_id"] and r["tenant_id"] not in agencies:
                if r["is_tenant_owner"]:
                    refused.append(f"staff {r['id']} {r['name']}: owner of an agency that is being kept")
                elif r["role"] == "tenant_admin":
                    others = await conn.fetchval(
                        "select count(*) from users where tenant_id = $1 and role::text = 'tenant_admin' "
                        "and is_active and not (id = any($2::int[]))", r["tenant_id"], staff)
                    if others == 0:
                        refused.append(f"staff {r['id']} {r['name']}: last admin of an agency that is being kept")
        for table, ids in (("invoices", loose_invoices), ("refunds", loose_refunds)):
            rows = await conn.fetch(f"select id, booking_id from {table} where id = any($1::int[])", ids)
            refused += [f"{table[:-1]} {i}: does not exist" for i in sorted(set(ids) - {r['id'] for r in rows})]
            refused += [f"{table[:-1]} {r['id']}: still belongs to booking {r['booking_id']} (remove the client instead)"
                        for r in rows if r["booking_id"] is not None]
        supers = await conn.fetchval(
            "select count(*) from users where role::text = 'super_admin' and tenant_id = any($1::int[])", agencies)
        if supers:
            refused.append("an agency on the list holds the platform super-admin account")
        if refused:
            sys.exit("Refused, nothing done:\n  " + "\n  ".join(refused))

        print(("CONFIRMED" if confirm else "PRACTICE RUN (nothing will change)") + ":")
        for kind, rows in found.items():
            for r in rows:
                print(f"  {kind:<8} {r['id']:>6}  {str(r['name'])[:30]:<30} {r['email'] or '—'}")
        if loose_invoices:
            print(f"  invoices with no booking: {','.join(map(str, loose_invoices))}")
        if loose_refunds:
            print(f"  refunds with no booking: {','.join(map(str, loose_refunds))}")
        if sweep:
            print("  plus every record left behind (see the finder's LEFT BEHIND list)")
        print()

        rm = Remover(conn)
        tx = conn.transaction()
        await tx.start()
        try:
            # Clients and partners inside agencies being removed go with their agency.
            client_ids = [r["id"] for r in found["client"] if r["tenant_id"] not in agencies]
            partner_ids = [r["id"] for r in found["partner"] if r["tenant_id"] not in agencies]
            staff_ids = [r["id"] for r in found["staff"] if r["tenant_id"] not in agencies]

            # 1. Partners: their cars (with the cars' bookings), contracts, earnings, then the partner.
            cars = await rm.ids("select id from vehicles where partner_id = any($1::int[])", partner_ids)
            car_bookings = await rm.ids("select id from bookings where vehicle_id = any($1::int[])", cars)
            # 2. Clients: their bookings.
            client_bookings = await rm.ids("select id from bookings where client_id = any($1::int[])", client_ids)
            others = await conn.fetch(
                """select b.booking_number, c.full_name from bookings b join clients c on c.id = b.client_id
                   where b.id = any($1::int[]) and not (b.client_id = any($2::int[]))""",
                car_bookings, client_ids)
            if others:
                print(f"  NOTE: {len(others)} booking(s) by clients you are KEEPING were on the removed partners' cars "
                      "and go with the cars:")
                for o in others:
                    print(f"        {o['booking_number']}  {o['full_name']}")
                print()
            await rm.bookings(sorted(set(car_bookings) | set(client_bookings)), client_ids)

            if partner_ids:
                await rm.run("quotations", "delete from quotations where vehicle_id = any($1::int[])", cars)
                await rm.partner_rows(partner_ids)
                await rm.loose_references({"partner": partner_ids, "vehicle": cars},
                                          [f"/dashboard/partners/{i}" for i in partner_ids]
                                          + [f"/dashboard/fleet/{i}" for i in cars])
                await rm.run("cars (with photos)", "delete from vehicles where id = any($1::int[])", cars)
                await rm.run("partners", "delete from partners where id = any($1::int[])", partner_ids)

            if client_ids:
                drivers = await rm.ids("select id from drivers where client_id = any($1::int[])", client_ids)
                await rm.loose_references({"client": client_ids, "driver": drivers},
                                          [f"/dashboard/clients/{i}" for i in client_ids])
                await rm.run("drivers the clients added", "delete from drivers where id = any($1::int[])", drivers)
                await rm.run("clients", "delete from clients where id = any($1::int[])", client_ids)

            # 3. Staff in agencies that stay: records they made stay, without their name.
            if staff_ids:
                await conn.execute("update tenants set admin_changed_by_user_id = null "
                                   "where admin_changed_by_user_id = any($1::int[])", staff_ids)
                await rm.loose_references({"user": staff_ids}, [])
                await rm.run("staff accounts", "delete from users where id = any($1::int[])", staff_ids)

            # Invoices and refunds already cut loose from a deleted booking.
            if loose_invoices:
                P = await rm.ids("select id from payments where invoice_id = any($1::int[])", loose_invoices)
                await rm.loose_references({"invoice": loose_invoices, "payment": P}, [])
                rm.count("payments", len(P))
                await rm.run("invoices", "delete from invoices where id = any($1::int[]) and booking_id is null",
                             loose_invoices)
            if loose_refunds:
                await rm.loose_references({"refund": loose_refunds}, [])
                await rm.run("refunds", "delete from refunds where id = any($1::int[]) and booking_id is null",
                             loose_refunds)

            # 4. Whole agencies: everything inside them goes with them.
            if agencies:
                for label, sql in (
                    ("  inside: staff", "select count(*) from users where tenant_id = any($1::int[])"),
                    ("  inside: cars", "select count(*) from vehicles where tenant_id = any($1::int[])"),
                    ("  inside: clients", "select count(*) from clients where tenant_id = any($1::int[])"),
                    ("  inside: partners", "select count(*) from partners where tenant_id = any($1::int[])"),
                    ("  inside: bookings", "select count(*) from bookings where tenant_id = any($1::int[])"),
                    ("  inside: invoices", "select count(*) from invoices where tenant_id = any($1::int[])"),
                    ("  inside: payments", "select count(*) from payments where tenant_id = any($1::int[])"),
                ):
                    rm.count(label, await conn.fetchval(sql, agencies))
                await rm.ledger("tenant_id", agencies)
                await conn.execute("update tenants set admin_changed_by_user_id = null where admin_changed_by_user_id in "
                                   "(select id from users where tenant_id = any($1::int[]))", agencies)
                await rm.run("agencies (with everything inside)", "delete from tenants where id = any($1::int[])", agencies)

            # 5. Sweep: anything (now) left without the booking, client or record it belongs to.
            #    Runs last, so it also catches what the steps above cut loose. Repeats until none are left.
            if sweep:
                for _ in range(5):
                    lost = await finder.left_behind(conn)
                    if not lost:
                        break
                    ids = {k: [i for i, _ in v] for k, v in lost.items()}
                    if ids.get("partner trips"):
                        await rm.ledger("trip_id", ids["partner trips"])
                        await rm.run("left behind: partner trips", "delete from partner_trips where id = any($1::int[])",
                                     ids["partner trips"])
                    if ids.get("invoices"):
                        rm.count("left behind: payments", await conn.fetchval(
                            "select count(*) from payments where invoice_id = any($1::int[])", ids["invoices"]))
                    for kind, table in (("invoices", "invoices"), ("refunds", "refunds"),
                                        ("accepted quotes", "quotations"), ("used client invites", "client_invites"),
                                        ("clients' own drivers", "drivers"), ("activity logs", "activity_logs"),
                                        ("tasks", "tasks"), ("notifications", "notifications")):
                        if ids.get(kind):
                            await rm.run(f"left behind: {kind}", f"delete from {table} where id = any($1::int[])",
                                         ids[kind])
                else:
                    raise RuntimeError("Left-behind records kept reappearing; stopped to be safe.")

            for label, n in rm.report.items():
                print(f"  {n:>6}  {label}")
        except Exception:
            await tx.rollback()
            print("\nSomething failed, so NOTHING was removed:")
            raise
        if confirm:
            await tx.commit()
            print("\nDone: removed for good. Lists may show them for up to 5 more minutes (cache).")
        else:
            await tx.rollback()
            print("\nPractice run only: everything above was rolled back. Add --confirm to remove for real.")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
