"""READ-ONLY: list agencies, staff, clients and partners that look like test
records: an email that is missing, badly written or on a made-up domain, or
(clients) a phone number that cannot exist. Changes nothing.

Run from the backend folder:
  read -rsp "Database address: " DATABASE_URL; echo; export DATABASE_URL
  .venv/bin/python scripts/cleanup/find_test_records.py
Add --dns to also flag emails whose domain has no mail server (asks DNS about
each domain, nothing else leaves the machine).
"""
import asyncio
import os
import sys

import asyncpg
from email_validator import EmailNotValidError, validate_email

sys.path.insert(0, os.getcwd())
from app.core.phone import check_phone  # noqa: E402

DNS = "--dns" in sys.argv
PLACEHOLDER_DOMAINS = {
    "example.com", "example.org", "example.net", "test.com", "test.co.ke", "testing.com", "fake.com",
    "fakemail.com", "mailinator.com", "yopmail.com", "tempmail.com", "temp-mail.org", "10minutemail.com",
    "asdf.com", "qwerty.com", "abc.com", "xyz.com", "foo.com", "bar.com", "domain.com", "mail.test",
}
# Whole domain names that are clearly invented: newclient.com, client.com, user.co.ke.
PLACEHOLDER_LABELS = {"new", "newclient", "newuser", "newcustomer", "client", "clients", "customer", "user",
                      "users", "agency", "partner", "subject", "nobody", "noemail", "none"}
PLACEHOLDER_ENDINGS = (".test", ".example", ".invalid", ".localhost", ".local")
# A domain whose name starts with one of these is not a real mailbox provider:
# testclient.com, testuser.com, example.co.ke, fakemail.net, dummy-agency.com.
# (Starts with, so a real domain such as contest-africa.com is not caught.)
PLACEHOLDER_WORDS = ("test", "example", "fake", "dummy", "sample", "placeholder")
# Mailboxes that look made up even on a real provider: test123@gmail.com, asdf@yahoo.com.
MADE_UP_MAILBOXES = ("test", "fake", "dummy", "asdf", "qwerty", "sample", "example", "noemail", "none", "na")
_domain_cache: dict[str, bool] = {}


def email_problem(email):
    if not email or not email.strip():
        return "no email"
    try:
        info = validate_email(email.strip(), check_deliverability=False)
    except EmailNotValidError:
        return "badly written email"
    domain = info.domain.lower()
    if (
        domain in PLACEHOLDER_DOMAINS
        or domain.endswith(PLACEHOLDER_ENDINGS)
        or domain.split(".")[0].startswith(PLACEHOLDER_WORDS)
        or domain.split(".")[0] in PLACEHOLDER_LABELS
    ):
        return "made-up email domain"
    mailbox = info.local_part.lower()
    if mailbox in MADE_UP_MAILBOXES or mailbox.rstrip("0123456789._-").startswith(("test", "fake", "dummy", "asdf", "qwerty", "newclient", "newuser")):
        return "mailbox looks made-up (check)"
    if DNS:
        if domain not in _domain_cache:
            try:
                validate_email(email.strip(), check_deliverability=True)
                _domain_cache[domain] = True
            except EmailNotValidError:
                _domain_cache[domain] = False
        if not _domain_cache[domain]:
            return "domain has no mail server"
    return None


def phone_problem(phone):
    if not phone:
        return None
    try:
        check_phone(phone)
        return None
    except ValueError:
        return "impossible phone"


# Words that real people's names don't contain: "New Client", "Test User", "Demo".
MADE_UP_NAME_WORDS = {"test", "testing", "tester", "new", "client", "customer", "user", "dummy", "sample",
                      "demo", "qa", "fake", "nobody", "example", "placeholder", "trial"}
MADE_UP_FULL_NAMES = {"jane doe", "john doe", "a b", "abc", "xyz", "asdf"}


def name_problem(name):
    import re
    n = " ".join(re.findall(r"[a-z]+", (name or "").lower()))
    if not n or n in MADE_UP_FULL_NAMES or set(n.split()) & MADE_UP_NAME_WORDS:
        return "name looks made-up (check)"
    return None


def kenya_phone_problem(phone):
    """Kenyan numbers only: a client's number should be a real Kenyan mobile."""
    import phonenumbers
    from phonenumbers import PhoneNumberType
    try:
        num = phonenumbers.parse(phone, "KE")
    except Exception:
        return "unreadable phone"
    if num.country_code != 254:
        return "not a Kenyan number (no foreign clients yet)"
    national = str(num.national_number)
    if national[0] not in "17":
        return "not a Kenyan mobile (must be 07.. or 01..)"
    if not phonenumbers.is_valid_number(num):
        return "not a Kenyan number range"
    if phonenumbers.number_type(num) != PhoneNumberType.MOBILE:
        return "Kenyan landline, not a mobile (check)"
    rest = national[3:]
    runs = ("01234567890", "09876543210")
    long_run = any(national[i:i + 7] in run for run in runs for i in range(len(national) - 6))
    if len(set(rest)) == 1 or long_run or national[:3] * 3 == national or len(set(national)) <= 2:
        return "digits look made-up (check)"
    if national[:2] in ("12", "13", "14", "18"):
        return "rare 01 range, likely made-up (check)"
    return None


def client_problems(name, email, phone):
    return [x for x in (email_problem(email), phone_problem(phone) or (phone and kenya_phone_problem(phone)),
                        name_problem(name)) if x]


# ── Records left behind: they lost the booking, client or record they belong to ──
# Every invoice, refund and partner trip is made from a booking; an accepted quote
# became a booking; a used invite made a client; a "client" driver belongs to a client.
TARGET_TABLES = {
    "booking": "bookings", "client": "clients", "invoice": "invoices", "payment": "payments",
    "contract": "contracts", "refund": "refunds", "vehicle": "vehicles", "partner": "partners",
    "user": "users", "driver": "drivers", "quotation": "quotations", "tenant": "tenants", "task": "tasks",
}
URL_TABLES = {
    "/dashboard/bookings/": "bookings", "/dashboard/clients/": "clients", "/dashboard/partners/": "partners",
    "/dashboard/fleet/": "vehicles", "/partner/cars/": "vehicles",
}


async def left_behind(conn):
    """{kind: [(id, description), ...]} of every record that lost what it belongs to."""
    out = {}

    async def add(kind, sql, *args):
        rows = await conn.fetch(sql, *args)
        out.setdefault(kind, []).extend((r["id"], r["what"]) for r in rows)

    await add("invoices", """select i.id, i.invoice_number || ' (' || t.name || ', ' || i.currency_code || ' '
                 || to_char(i.amount_due, 'FM999,999,990') || ', ' || (select count(*) from payments p where p.invoice_id = i.id)
                 || ' payments)' what from invoices i join tenants t on t.id = i.tenant_id where i.booking_id is null""")
    await add("refunds", """select r.id, t.name || ', ' || r.currency_code || ' ' || to_char(r.amount, 'FM999,999,990') what
                 from refunds r join tenants t on t.id = r.tenant_id where r.booking_id is null""")
    await add("partner trips", """select tr.id, p.full_name || ' (' || t.name || '), started '
                 || to_char(tr.started_at, 'DD/MM/YYYY') || ', '
                 || (select count(*) from partner_ledger_entries l where l.trip_id = tr.id) || ' earnings entries' what
                 from partner_trips tr join partners p on p.id = tr.partner_id join tenants t on t.id = tr.tenant_id
                 where tr.booking_id is null""")
    await add("accepted quotes", """select q.id, q.quotation_number || ' ' || coalesce(q.client_name, '') || ' (' || t.name || ')' what
                 from quotations q join tenants t on t.id = q.tenant_id
                 where q.status::text = 'accepted' and q.booking_id is null""")
    await add("used client invites", """select ci.id, coalesce(ci.expected_name, 'invite') || ' (' || t.name || ')' what
                 from client_invites ci join tenants t on t.id = ci.tenant_id
                 where ci.status::text = 'accepted' and ci.accepted_client_id is null""")
    await add("clients' own drivers", """select d.id, d.full_name || ' (' || t.name || ')' what
                 from drivers d join tenants t on t.id = d.tenant_id
                 where d.employment_type = 'client' and d.client_id is null""")
    for table in ("activity_logs", "tasks"):
        for kind, target in TARGET_TABLES.items():
            await add(table.replace("_", " "), f"""select a.id, a.target_type || ' ' || a.target_id what from {table} a
                     where a.target_type = $1 and a.target_id is not null
                       and not exists (select 1 from {target} x where x.id = a.target_id)""", kind)
    for prefix, target in URL_TABLES.items():
        pattern = "^" + prefix + r"(\d+)"
        await add("notifications", f"""select n.id, n.action_url what from notifications n
                 where n.action_url ~ $1
                   and not exists (select 1 from {target} x where x.id = substring(n.action_url from $1)::int)""", pattern)
    return {k: v for k, v in out.items() if v}


def show_left_behind(found):
    total = sum(len(v) for v in found.values())
    print(f"\n=== LEFT BEHIND (lost the booking, client or record they belong to): {total} records")
    for kind, rows in found.items():
        print(f"  {len(rows):>5}  {kind}")
        for _, what in rows[:8]:
            print(f"           {what}")
        if len(rows) > 8:
            print(f"           ... and {len(rows) - 8} more")
    if total:
        print("  Remove them all with: remove_test_records.py --left-behind")


def show(title, rows, columns):
    print(f"\n=== {title}: {len(rows)} flagged")
    if not rows:
        return
    print("  " + "  ".join(f"{name:<{width}}" for name, width, _ in columns))
    for r in rows:
        print("  " + "  ".join(f"{str(get(r))[:width]:<{width}}" for _, width, get in columns))
    print("  IDs:", ",".join(str(r["id"]) for r in rows))


async def main():
    url = os.environ.get("DATABASE_URL", "").replace("postgresql+asyncpg://", "postgresql://")
    if not url:
        sys.exit("Set DATABASE_URL first (see scripts/cleanup/README.md).")
    conn = await asyncpg.connect(url, server_settings={"app.is_system": "true"})
    try:
        await conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        tenants = await conn.fetch(
            """select t.id, t.name, t.email, t.admin_email,
                      (select count(*) from users u where u.tenant_id = t.id) staff,
                      (select count(*) from vehicles v where v.tenant_id = t.id) cars,
                      (select count(*) from clients c where c.tenant_id = t.id) clients,
                      (select count(*) from bookings b where b.tenant_id = t.id) bookings
               from tenants t order by t.id"""
        )
        users = await conn.fetch(
            """select u.id, u.full_name, u.email, u.role::text role, coalesce(t.name, '(platform)') agency
               from users u left join tenants t on t.id = u.tenant_id order by u.id"""
        )
        clients = await conn.fetch(
            """select c.id, c.full_name, c.email, c.phone, t.name agency,
                      (select count(*) from bookings b where b.client_id = c.id) bookings
               from clients c join tenants t on t.id = c.tenant_id order by c.id"""
        )
        partners = await conn.fetch(
            """select p.id, p.full_name, p.email, t.name agency,
                      (select count(*) from partner_vehicle_assignments a
                         join partner_agreements g on g.id = a.agreement_id where g.partner_id = p.id) cars
               from partners p left join tenants t on t.id = p.tenant_id order by p.id"""
        )
        lost = await left_behind(conn)
    finally:
        await conn.close()

    def flag(rows, why):
        out = []
        for r in rows:
            reasons = [x for x in why(r) if x]
            if reasons:
                out.append({**dict(r), "why": ", ".join(reasons)})
        return out

    t_bad = flag(tenants, lambda r: [email_problem(r["email"]) and f"agency {email_problem(r['email'])}",
                                     r["admin_email"] and email_problem(r["admin_email"]) and "admin email bad"])
    u_bad = flag(users, lambda r: [email_problem(r["email"])])
    c_bad = flag(clients, lambda r: client_problems(r["full_name"], r["email"], r["phone"]))
    p_bad = flag(partners, lambda r: [email_problem(r["email"])])

    print(f"Checked: {len(tenants)} agencies, {len(users)} staff, {len(clients)} clients, {len(partners)} partners"
          f"{' (with mail-server check)' if DNS else ''}")
    show("AGENCIES (removing one removes EVERYTHING in it)", t_bad, [
        ("ID", 5, lambda r: r["id"]), ("Agency", 24, lambda r: r["name"]), ("Email", 30, lambda r: r["email"]),
        ("Why", 30, lambda r: r["why"]), ("Staff", 5, lambda r: r["staff"]), ("Cars", 5, lambda r: r["cars"]),
        ("Clients", 7, lambda r: r["clients"]), ("Bookings", 8, lambda r: r["bookings"])])
    show("STAFF", u_bad, [
        ("ID", 5, lambda r: r["id"]), ("Name", 24, lambda r: r["full_name"]), ("Email", 30, lambda r: r["email"]),
        ("Why", 22, lambda r: r["why"]), ("Role", 14, lambda r: r["role"]), ("Agency", 22, lambda r: r["agency"])])
    no_email_only = [r for r in c_bad if r["why"] == "no email"]
    other = [r for r in c_bad if r["why"] != "no email"]
    show("CLIENTS with a bad email, unrealistic phone or made-up name", other, [
        ("ID", 5, lambda r: r["id"]), ("Client", 24, lambda r: r["full_name"]), ("Email", 28, lambda r: r["email"] or "—"),
        ("Phone", 16, lambda r: r["phone"]), ("Why", 44, lambda r: r["why"]), ("Agency", 20, lambda r: r["agency"]),
        ("Bookings", 8, lambda r: r["bookings"])])
    show("CLIENTS whose ONLY issue is no email (email is optional for clients: check these by hand)", no_email_only, [
        ("ID", 5, lambda r: r["id"]), ("Client", 24, lambda r: r["full_name"]), ("Phone", 16, lambda r: r["phone"]),
        ("Agency", 20, lambda r: r["agency"]), ("Bookings", 8, lambda r: r["bookings"])])
    show_left_behind(lost)
    show("PARTNERS", p_bad, [
        ("ID", 5, lambda r: r["id"]), ("Partner", 24, lambda r: r["full_name"]), ("Email", 30, lambda r: r["email"]),
        ("Why", 22, lambda r: r["why"]), ("Agency", 22, lambda r: r["agency"]), ("Cars", 4, lambda r: r["cars"])])


if __name__ == "__main__":
    asyncio.run(main())
