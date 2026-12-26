"""Duplicate cars inside one agency, and retired cars.

The same plate may exist in different agencies. Inside ONE agency, plates that
match when spaces and capitals are ignored ("KAA 123A", "kaa123a") are the same
car: one copy is kept and every other copy is MERGED into it (its bookings,
photos, quotes, partner records and activity move over), then the copy goes.
Which copy is kept: not retired, then not archived, then most bookings, then oldest.

Retired cars (status "retired") are removed with everything linked to them:
bookings, their invoices and payments, quotes, partner records, photos, activity.

Run from the backend folder, with DATABASE_URL set:
  .venv/bin/python scripts/cleanup/cars_cleanup.py            # list only, changes nothing
  ... cars_cleanup.py --remove                       # practice run, everything rolled back
  ... cars_cleanup.py --remove --confirm             # for real
Options: --keep-retired=12,40  keeps those retired cars.
         --only=duplicates  or  --only=retired      does just one of the two jobs.
Uploaded files (photos, documents) stay in file storage; only database records go.
"""
import asyncio
import importlib.util
import os
import sys
from collections import defaultdict

import asyncpg

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.getcwd())


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


removal = _load("removal", "remove_test_records.py")
finder = removal.finder

REMOVE = "--remove" in sys.argv
CONFIRM = "--confirm" in sys.argv
ONLY = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--only=")), None)
KEEP_RETIRED = set(removal.id_list("keep-retired"))

# Tables whose rows simply follow the car when copies are merged.
MOVE_TABLES = ("bookings", "vehicle_photos", "quotations", "partner_trips", "partner_ledger_entries")
PARTNER_TABLES = ("partner_vehicle_assignments", "partner_time_off", "partner_car_submissions")
CAR_URLS = ("/dashboard/fleet/", "/partner/cars/")


def plate_key(p):
    return "".join((p or "").upper().split())


async def car_rows(conn):
    return await conn.fetch(
        """select v.id, v.tenant_id, t.name agency, v.plate_number, v.make, v.model, v.year,
                  v.status::text status, v.is_archived, v.partner_id, v.created_at,
                  (select count(*) from bookings b where b.vehicle_id = v.id) bookings,
                  (select count(*) from partner_vehicle_assignments a where a.vehicle_id = v.id)
                + (select count(*) from partner_time_off o where o.vehicle_id = v.id)
                + (select count(*) from partner_car_submissions s where s.vehicle_id = v.id) partner_rows,
                  (select string_agg(distinct c.full_name, ', ') from bookings b join clients c on c.id = b.client_id
                    where b.vehicle_id = v.id) clients
           from vehicles v join tenants t on t.id = v.tenant_id order by v.tenant_id, v.id""")


def plan(cars):
    groups = defaultdict(list)
    for c in cars:
        groups[(c["tenant_id"], plate_key(c["plate_number"]))].append(c)
    merges, problems = [], []
    for (_, _), copies in groups.items():
        if len(copies) < 2:
            continue
        copies = sorted(copies, key=lambda c: (c["status"] == "retired", c["is_archived"], -c["bookings"], c["created_at"]))
        keep, extra = copies[0], copies[1:]
        partners = {c["partner_id"] for c in copies if c["partner_id"]}
        names = {" ".join(f"{c['make'] or ''} {c['model'] or ''}".lower().split()) for c in copies}
        if len(names) > 1:
            problems.append((keep, extra, "same plate but a different make or model: maybe a mistyped plate"))
        elif len(partners) > 1:
            problems.append((keep, extra, "copies belong to different partners"))
        elif any(c["partner_rows"] for c in extra) and keep["partner_rows"]:
            problems.append((keep, extra, "more than one copy has partner records"))
        else:
            merges.append((keep, extra))
    merged_away = {c["id"] for _, extra in merges for c in extra}
    # A retired copy that is merged into a kept car is not removed separately.
    retired = [c for c in cars if c["status"] == "retired" and c["id"] not in merged_away and c["id"] not in KEEP_RETIRED]
    return merges, problems, retired


def car_text(c):
    return (f"#{c['id']:<5} {c['plate_number']:<10} {(c['make'] or '')[:10]:<10} {(c['model'] or '')[:12]:<12} "
            f"{c['status']:<18} {'archived' if c['is_archived'] else '':<8} bookings {c['bookings']:<3}")


def show(merges, problems, retired):
    if ONLY != "retired":
        print(f"\n=== DUPLICATE CARS inside one agency: {len(merges)} to merge")
        for keep, extra in merges:
            print(f"  {keep['agency'][:30]}")
            print(f"    KEEP   {car_text(keep)}")
            for c in extra:
                print(f"    MERGE  {car_text(c)}  -> into #{keep['id']}")
        if problems:
            print(f"\n=== DUPLICATES NOT TOUCHED (fix by hand): {len(problems)}")
            for keep, extra, why in problems:
                print(f"  {keep['agency'][:30]}: {why}")
                for c in [keep, *extra]:
                    print(f"           {car_text(c)}  partner {c['partner_id'] or '-'}")
    if ONLY != "duplicates":
        print(f"\n=== RETIRED CARS to remove (with all their bookings): {len(retired)}")
        for c in retired:
            print(f"  {c['agency'][:24]:<24} {car_text(c)}  partner rows {c['partner_rows']}")
            if c["clients"]:
                print(f"           clients on its bookings: {c['clients'][:150]}")
        if retired:
            print("  IDs:", ",".join(str(c["id"]) for c in retired),
                  "  (keep some with --keep-retired=ID,ID)")


async def merge(conn, rm, keep, extra):
    ids = [c["id"] for c in extra]
    for table in MOVE_TABLES:
        await rm.run(f"merged: {table.replace('_', ' ')} moved", f"update {table} set vehicle_id = $1 where vehicle_id = any($2::int[])",
                     keep["id"], ids)
    for table in PARTNER_TABLES:
        await rm.run(f"merged: {table.replace('_', ' ')} moved", f"update {table} set vehicle_id = $1 where vehicle_id = any($2::int[])",
                     keep["id"], ids)
    if not keep["partner_id"]:
        partner = next((c["partner_id"] for c in extra if c["partner_id"]), None)
        if partner:
            await conn.execute("update vehicles set partner_id = $1 where id = $2", partner, keep["id"])
    for table in ("activity_logs", "tasks"):
        await rm.run(f"merged: {table.replace('_', ' ')} moved",
                     f"update {table} set target_id = $1 where target_type = 'vehicle' and target_id = any($2::int[])",
                     keep["id"], ids)
    for prefix in CAR_URLS:
        for i in ids:
            await rm.run("merged: notifications moved",
                         "update notifications set action_url = regexp_replace(action_url, $1, $2) where action_url ~ $1",
                         f"^{prefix}{i}(?![0-9])", f"{prefix}{keep['id']}")
    await rm.run("duplicate cars removed (merged)", "delete from vehicles where id = any($1::int[])", ids)


async def remove_retired(conn, rm, cars):
    V = [c["id"] for c in cars]
    B = await rm.ids("select id from bookings where vehicle_id = any($1::int[])", V)
    await rm.bookings(B)
    await rm.run("quotes on the cars", "delete from quotations where vehicle_id = any($1::int[])", V)
    A = await rm.ids("select id from partner_vehicle_assignments where vehicle_id = any($1::int[])", V)
    await rm.ledger("assignment_id", A)
    await rm.run("partner time off", "delete from partner_time_off where vehicle_id = any($1::int[])", V)
    await rm.run("partner car submissions", "delete from partner_car_submissions where vehicle_id = any($1::int[])", V)
    await rm.run("partner car assignments", "delete from partner_vehicle_assignments where id = any($1::int[])", A)
    await rm.loose_references({"vehicle": V}, [f"{p}{i}" for p in CAR_URLS for i in V])
    await rm.run("retired cars (with photos)", "delete from vehicles where id = any($1::int[])", V)


async def sweep(conn, rm):
    """Anything the steps above cut loose (same sweep as remove_test_records --left-behind)."""
    for _ in range(5):
        lost = await finder.left_behind(conn)
        if not lost:
            return
        ids = {k: [i for i, _ in v] for k, v in lost.items()}
        if ids.get("partner trips"):
            await rm.ledger("trip_id", ids["partner trips"])
            await rm.run("left behind: partner trips", "delete from partner_trips where id = any($1::int[])", ids["partner trips"])
        if ids.get("invoices"):
            rm.count("left behind: payments", await conn.fetchval(
                "select count(*) from payments where invoice_id = any($1::int[])", ids["invoices"]))
        for kind, table in (("invoices", "invoices"), ("refunds", "refunds"), ("accepted quotes", "quotations"),
                            ("used client invites", "client_invites"), ("clients' own drivers", "drivers"),
                            ("activity logs", "activity_logs"), ("tasks", "tasks"), ("notifications", "notifications")):
            if ids.get(kind):
                await rm.run(f"left behind: {kind}", f"delete from {table} where id = any($1::int[])", ids[kind])
    raise RuntimeError("Left-behind records kept reappearing; stopped to be safe.")


async def main():
    url = os.environ.get("DATABASE_URL", "").replace("postgresql+asyncpg://", "postgresql://")
    if not url:
        sys.exit("Set DATABASE_URL first.")
    conn = await asyncpg.connect(url, server_settings={"app.is_system": "true"})
    try:
        cars = await car_rows(conn)
        merges, problems, retired = plan(cars)
        if ONLY == "duplicates":
            retired = []
        if ONLY == "retired":
            merges = []
        print(f"Checked {len(cars)} cars in {len({c['tenant_id'] for c in cars})} agencies.")
        print("LIST ONLY (nothing changes)" if not REMOVE else
              "CONFIRMED: removing for real" if CONFIRM else "PRACTICE RUN (everything is rolled back)")
        show(merges, problems, retired)
        if not REMOVE:
            print("\nTo do it: add --remove for a practice run, then --remove --confirm.")
            return
        if not merges and not retired:
            print("\nNothing to do.")
            return
        rm = removal.Remover(conn)
        tx = conn.transaction()
        await tx.start()
        try:
            for keep, extra in merges:
                await merge(conn, rm, keep, extra)
            if retired:
                await remove_retired(conn, rm, retired)
            await sweep(conn, rm)
            print()
            for label, n in rm.report.items():
                if n:
                    print(f"  {n:>6}  {label}")
            left = await conn.fetchval(
                """select count(*) from (select tenant_id, upper(regexp_replace(plate_number, '\\s', '', 'g'))
                   from vehicles group by 1, 2 having count(*) > 1) d""")
            print(f"\n  Duplicate plates left inside an agency: {left}")
        except Exception:
            await tx.rollback()
            print("\nSomething failed, so NOTHING was changed:")
            raise
        if CONFIRM:
            await tx.commit()
            print("\nDone for good. Lists may show old data for up to 5 more minutes (cache).")
        else:
            await tx.rollback()
            print("\nPractice run only: everything above was rolled back. Add --confirm to do it for real.")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
