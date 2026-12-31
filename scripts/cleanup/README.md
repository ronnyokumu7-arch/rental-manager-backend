# Data clean-up scripts

Run by hand against a database to find and remove test data. They are not part of
the app and never run on deploy. First used on live on 2026-12-27.

All of them are **safe by default**:
- With no options they only **list** what they find.
- The removal options do a **practice run**: everything happens inside one
  transaction and is then rolled back.
- Nothing changes until you add `--confirm`.

## Before you start

1. **Take a backup** (RLS-aware, or the dump comes out empty):
   ```
   read -rsp "Database address: " DBURL; echo; export DBURL
   PGOPTIONS="-c app.is_system=true" pg_dump "$DBURL" -Fc --no-owner --no-acl --enable-row-security \
     -f ~/rental_backup_$(date +%F_%H%M).dump
   ```
   Run the `read` line on its own and paste with Ctrl+Shift+V. If you paste it
   together with the next lines, the address comes out empty.
2. From the backend folder, give the scripts the same address:
   `export DATABASE_URL="$DBURL"`
3. When done, run `unset DBURL DATABASE_URL`.

The scripts connect as a system job (`app.is_system=true`). Without that, the
database's row security hides every row.

## The scripts

| Script | What it does |
|---|---|
| `find_test_records.py` | Lists agencies, staff, partners and clients that look like test data, plus every record that is **left behind**. Read-only. |
| `remove_test_records.py` | Removes the IDs you give it with everything linked to them. `--left-behind` also sweeps every left-behind record. |
| `remove_test_bookings.py` | Removes single test bookings of one agency with their invoices, payments and contracts. Clients and cars stay. |
| `remove_auto_tasks.py` | Removes every task the old system made by itself, in all agencies. Tasks written by a person stay. |
| `remove_archived_agency.py` | Removes one archived agency with everything inside it. Refuses if it isn't archived or has bookings, invoices, payments or partners. |
| `cars_cleanup.py` | Merges duplicate cars inside one agency, and removes retired cars with their bookings. |
| `fix_rounded_bookings.py` | One-off: corrects the two bookings (B202609003, B202610001) whose agreed total was a cent off. How to run it is at the top of the file. |

### What counts as test data

**Agencies, staff and partners:** the email is missing, badly written, or on a
made-up domain, such as example.com, testclient.com, newclient.com or *.test.

**Clients:** any of these:
- A made-up email (a missing email alone is listed separately, because email
  is optional for clients).
- A phone that is not a real Kenyan mobile: it must be +254 7… or +254 1…, in
  a range that exists. Foreign numbers are flagged too, because there are no
  foreign clients yet.
- A name like "New Client", "Test", "Demo" or "John Doe".

Reasons marked **(check)** are likely but not certain, so look before you
remove. For example, client 85 (Rodrigo Galan Zomorano, ROYRIDE) is a real
customer even though his number is in the unissued 018x range.

**Left behind:** records that have lost what they belong to:
- invoices (with their payments), refunds and partner trips with no booking;
- accepted quotes with no booking;
- used invites, and clients' own drivers, with no client;
- activity, tasks and notifications that point at records that no longer exist.

### Duplicate and retired cars

- **Duplicates:** inside one agency, plates that match when spaces and capitals
  are ignored count as the same car.
  - One copy is kept: not retired, then not archived, then most bookings, then
    oldest.
  - Everything else moves onto it: bookings, photos, quotes, partner records,
    activity and notification links.
  - Copies with a different make or model, or a different partner, are only
    listed (probably a mistyped plate).
- **Retired cars** are removed with their bookings, invoices, payments, quotes,
  partner records and photos. To keep some, use `--keep-retired=ID,ID`.

## Typical run

```
.venv/bin/python scripts/cleanup/find_test_records.py
.venv/bin/python scripts/cleanup/remove_test_records.py --clients=12,15 --left-behind            # practice
.venv/bin/python scripts/cleanup/remove_test_records.py --clients=12,15 --left-behind --confirm  # for real

.venv/bin/python scripts/cleanup/cars_cleanup.py                       # list
.venv/bin/python scripts/cleanup/cars_cleanup.py --remove              # practice
.venv/bin/python scripts/cleanup/cars_cleanup.py --remove --confirm    # for real
```

Uploaded files (photos, ID scans, PDFs) stay in file storage; only database
records are removed. App lists can show removed records for up to 5 minutes
(cache).
