"""
Change a super-admin's sign-in email and/or password, from the server's shell.

Use it when the super-admin can't fix this in My Profile: for example the
account's email is an address nobody can read (like admin@example.com), so the
sign-in code and "Forgot password" emails never arrive. On Render: open the
backend service, go to the Shell tab and run

    python scripts/superadmin_login.py

It asks for the super-admin's current email, then a new email and a new
password (press Enter on either to keep it; the password is hidden as you
type), shows what will change and asks you to confirm. It only touches a
super-admin account, and then:

- saves the new email (it must be one you can read: sign-in codes go there)
- saves the new password (stored scrambled, never as typed)
- signs that account out everywhere
- clears any lock from too many wrong passwords or codes

The SUPERADMIN_EMAIL / SUPERADMIN_PASSWORD settings on Render are not used for
signing in: they only matter when scripts/seed_superadmin.py first creates the
account.
"""
import asyncio
import getpass
import importlib
import os
import pkgutil
import re
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import func, select, update  # noqa: E402

import app.models  # noqa: E402

# Load every model file so SQLAlchemy knows all tables and their links.
for _mod in pkgutil.iter_modules(app.models.__path__):
    importlib.import_module(f"app.models.{_mod.name}")

from app.core.security import get_password_hash, normalize_email  # noqa: E402
from app.db.database import AsyncSessionLocal, set_system_rls_context  # noqa: E402
from app.models.refresh_tokens import RefreshToken  # noqa: E402
from app.models.users import User, UserRole  # noqa: E402

EMAIL_SHAPE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def password_problem(pw: str) -> str | None:
    """The same rules as the app's reset-password form."""
    if not 8 <= len(pw) <= 128:
        return "It must be 8 to 128 characters long."
    if not any(c.isupper() for c in pw):
        return "It needs at least one capital letter."
    if not any(c.islower() for c in pw):
        return "It needs at least one small letter."
    if not any(c.isdigit() for c in pw):
        return "It needs at least one number."
    return None


async def ask_new_email(db, user: User) -> str | None:
    while True:
        typed = input(f"New email (Enter keeps {user.email}): ").strip()
        if not typed:
            return None
        new = normalize_email(typed)
        if not EMAIL_SHAPE.match(new) or len(new) > 255:
            print("  That doesn't look like an email address. Try again.")
            continue
        if new.endswith("@example.com"):
            print("  example.com addresses can't receive mail. Use one you can read.")
            continue
        if new == normalize_email(user.email):
            return None
        taken = await db.scalar(
            select(User.id).where(func.lower(User.email) == new, User.id != user.id)
        )
        if taken:
            print("  Another account already uses that email. Choose a different one.")
            continue
        return new


def ask_new_password() -> str | None:
    while True:
        first = getpass.getpass("New password (hidden; Enter keeps the current one): ")
        if not first:
            return None
        problem = password_problem(first)
        if problem:
            print(f"  {problem} Try again.")
            continue
        if getpass.getpass("Type it again (hidden): ") != first:
            print("  The two didn't match. Try again.")
            continue
        return first


async def main() -> int:
    current = normalize_email(input("Super-admin's current email: "))

    async with AsyncSessionLocal() as db:
        await set_system_rls_context(db)
        admins = (await db.scalars(select(User).where(User.role == UserRole.super_admin))).all()
        user = next((u for u in admins if normalize_email(u.email or "") == current), None)
        if user is None:
            print("\nNo super-admin has that email. Super-admin emails on this database:")
            for u in admins:
                print(f"  - {u.email}")
            return 1

        new_email = await ask_new_email(db, user)
        new_password = ask_new_password()
        if not new_email and not new_password:
            print("\nNothing to change.")
            return 1

        print("\nAbout to change:")
        if new_email:
            print(f"  email     {user.email}  ->  {new_email}")
        if new_password:
            print("  password  (the new one you typed)")
        print("  and sign this account out everywhere.")
        if input("Type yes to go ahead: ").strip().lower() != "yes":
            print("Nothing changed.")
            return 1

        now = datetime.now(timezone.utc)
        if new_email:
            user.email = new_email
            user.email_verified = True  # chosen by someone with server access
        if new_password:
            user.password_hash = await asyncio.to_thread(get_password_hash, new_password)
        # Either change ends every earlier sign-in (the app does the same).
        user.password_changed_at = now
        user.failed_login_attempts = 0
        user.account_locked_until = None
        await db.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user.id, RefreshToken.revoked.is_(False))
            .values(revoked=True, revoked_at=now)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        final_email = user.email

    print(f"\nDone. Sign in at the app with {final_email}", end="")
    print(" and your new password." if new_password else " and your current password.", end="")
    print(" The sign-in code will go to that email.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
