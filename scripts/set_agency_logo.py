"""Put a logo on one agency's account, as if its admin had uploaded it in
Settings > Business Profile (same size limit: longest side 512 px, kept as PNG).

SAFE BY DEFAULT: without --confirm everything happens inside ONE transaction, is
printed, then ROLLED BACK. Only that agency's logo changes. It refuses (and changes
nothing) unless exactly one active agency has that name and its business profile
exists. If the agency already has a different logo, it also needs --replace, and the
old logo is first kept as a file beside the new one.

From the backend folder:
  read -rsp "Database address: " DATABASE_URL; echo; export DATABASE_URL
  .venv/bin/python scripts/set_agency_logo.py --name="AGENCY NAME" --file=/path/logo.png              # practice run
  .venv/bin/python scripts/set_agency_logo.py --name="AGENCY NAME" --file=/path/logo.png --confirm    # for real
"""
import asyncio
import base64
import io
import os
import sys
from urllib.parse import parse_qs, urlparse

import asyncpg
from PIL import Image

LONGEST_SIDE = 512  # as the app does (useBusinessSettings.ts, fileToDataUrl)


def option(name):
    return next((a.split("=", 1)[1].strip() for a in sys.argv[1:] if a.startswith(f"--{name}=")), "")


def data_url(path):
    image = Image.open(path).convert("RGBA")
    image.thumbnail((LONGEST_SIDE, LONGEST_SIDE), Image.LANCZOS)
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode(), image.size


def keep_old(logo, path, agency):
    """Save the logo being replaced beside the new one; never over an earlier copy."""
    base = os.path.join(os.path.dirname(os.path.abspath(path)), "old-logo-" + "-".join(agency.lower().split()))
    picture = logo.startswith("data:image/") and ";base64," in logo
    kind = logo[len("data:image/"):logo.index(";")].split("+")[0] if picture else "txt"
    content = base64.b64decode(logo.split(",", 1)[1]) if picture else logo.encode()
    target, n = f"{base}.{kind}", 2
    while os.path.exists(target):
        target, n = f"{base}-{n}.{kind}", n + 1
    with open(target, "xb") as f:
        f.write(content)
    return target


async def connect(url):
    """Always a secure connection, except to a database on this computer. Without this,
    asyncpg retries a wrong password unsecured and only reports "SSL/TLS required"."""
    try:
        parts = urlparse(url)
        host = parts.hostname or parse_qs(parts.query).get("host", [""])[0]
    except ValueError:
        host = ""
    if not url.startswith(("postgresql://", "postgres://")) or not host:
        sys.exit("Nothing done: that is not a full database address. It starts with postgresql://")
    local = host in ("localhost", "127.0.0.1", "::1") or host.startswith("/")
    secure = {} if local else {"ssl": "require"}
    try:
        return await asyncpg.connect(url, server_settings={"app.is_system": "true"}, timeout=30, **secure)
    except asyncpg.InvalidPasswordError:
        sys.exit("Nothing done: the database refused the user name or password in the address. Copy the whole address again.")
    except asyncpg.InvalidCatalogNameError:
        sys.exit("Nothing done: the database name at the end of the address is wrong. Copy the whole address again.")
    except asyncpg.PostgresConnectionError:
        sys.exit("Nothing done: the database answered, then hung up before checking the password. Usually this "
                 "computer's internet address is not on the database's allowed list (Render: the database > "
                 "Networking), or it has changed.")
    except (asyncpg.InvalidAuthorizationSpecificationError, OSError, TimeoutError, ValueError) as e:
        sys.exit(f"Nothing done: could not connect ({type(e).__name__}). Check that you copied the EXTERNAL database "
                 "address, and that this computer's internet address is allowed on the database.")


async def everything_else(conn, agency):
    """A fingerprint of every profile, leaving out this agency's logo and change time."""
    return await conn.fetchval(
        """select md5(string_agg(case when tenant_id = $1
                    then (to_jsonb(p) - 'logo_url' - 'updated_at')::text
                    else to_jsonb(p)::text end, '|' order by id))
             from tenant_profiles p""", agency)


async def main():
    confirm, replace = "--confirm" in sys.argv, "--replace" in sys.argv
    name, path = option("name"), os.path.expanduser(option("file"))
    if not name or not path:
        sys.exit(__doc__)
    if not os.path.isfile(path):
        sys.exit(f"Refused, nothing done: there is no file at {path}")
    logo, size = data_url(path)
    url = os.environ.get("DATABASE_URL", "").replace("postgresql+asyncpg://", "postgresql://")
    if not url:
        sys.exit("Set DATABASE_URL first (see the top of this file).")

    conn = await connect(url)
    try:
        found = await conn.fetch(
            """select t.id, t.name, t.is_archived, p.id as profile, p.logo_url
                 from tenants t left join tenant_profiles p on p.tenant_id = t.id
                where upper(t.name) = upper($1)""", name)
        if len(found) != 1:
            near = await conn.fetch("select name from tenants where name ilike $1 order by 1", f"%{name.split()[0]}%")
            hint = "  Similar names: " + ", ".join(r["name"] for r in near) if near else ""
            sys.exit(f'Refused, nothing done: {len(found)} agencies are called "{name}".{hint}')
        agency = found[0]
        if agency["is_archived"]:
            sys.exit(f"Refused, nothing done: {agency['name']} is archived.")
        if agency["profile"] is None:
            sys.exit(f"Refused, nothing done: {agency['name']} has not set up its business profile yet.")
        if agency["logo_url"] == logo:
            sys.exit(f"Nothing to do: {agency['name']} already has this logo.")
        if agency["logo_url"] and not replace:
            sys.exit(f"Refused, nothing done: {agency['name']} already has another logo. Add --replace to change it.")

        print(("CONFIRMED" if confirm else "PRACTICE RUN (nothing will change)") + f": {agency['name']}")
        print(f"  logo now  {'another logo' if agency['logo_url'] else 'none'}")
        print(f"  new logo  {os.path.basename(path)}, {size[0]} x {size[1]} pixels")

        tx = conn.transaction()
        await tx.start()
        try:
            before = await everything_else(conn, agency["id"])
            await conn.execute(
                "update tenant_profiles set logo_url = $1, updated_at = now() where id = $2", logo, agency["profile"])
            saved = await conn.fetchval("select logo_url from tenant_profiles where id = $1", agency["profile"])
            if saved != logo:
                raise RuntimeError("The logo was not saved.")
            if await everything_else(conn, agency["id"]) != before:
                raise RuntimeError("Something other than this logo would change.")
        except Exception:
            await tx.rollback()
            print("\nSomething failed, so NOTHING was changed:")
            raise
        print("Everything else: unchanged")
        if confirm:
            if agency["logo_url"]:
                print(f"Old logo kept: {keep_old(agency['logo_url'], path, agency['name'])}")
            await tx.commit()
            print("\nDone: the logo is saved.")
        else:
            await tx.rollback()
            print("\nNothing was changed. This was a practice run: add --confirm to save for real.")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
