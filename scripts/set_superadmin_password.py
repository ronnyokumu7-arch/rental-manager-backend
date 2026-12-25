"""
Set a new password for a super-admin, from the server's shell.

Use it when the super-admin can't sign in and "Forgot password" doesn't help.
On Render: open the backend service, go to the Shell tab and run

    python scripts/set_superadmin_password.py

It asks for the super-admin's email, then the new password twice (nothing is
shown while you type), and asks you to confirm. It only touches a super-admin
account, and does what changing the password in My Profile does:

- saves the new password (stored scrambled, never as typed)
- signs that account out everywhere
- clears any lock from too many wrong passwords

The SUPERADMIN_PASSWORD setting on Render is not used for this (or for signing
in): it only matters when scripts/seed_superadmin.py first creates the account.
"""
import asyncio
import getpass
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import select, update  # noqa: E402

import importlib  # noqa: E402
import pkgutil  # noqa: E402

import app.models  # noqa: E402

# Load every model file so SQLAlchemy knows all tables and their links.
for _mod in pkgutil.iter_modules(app.models.__path__):
    importlib.import_module(f"app.models.{_mod.name}")
from app.core.security import get_password_hash  # noqa: E402
from app.db.database import AsyncSessionLocal, set_system_rls_context  # noqa: E402
from app.models.refresh_tokens import RefreshToken  # noqa: E402
from app.models.users import User, UserRole  # noqa: E402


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


async def main() -> int:
    email = input("Super-admin email: ").strip().lower()

    async with AsyncSessionLocal() as db:
        await set_system_rls_context(db)
        admins = (await db.scalars(select(User).where(User.role == UserRole.super_admin))).all()
        user = next((u for u in admins if (u.email or "").strip().lower() == email), None)
        if user is None:
            print("\nNo super-admin has that email. Super-admin emails on this database:")
            for u in admins:
                print(f"  - {u.email}")
            return 1

        while True:
            first = getpass.getpass("New password (hidden): ")
            problem = password_problem(first)
            if problem:
                print(f"  {problem} Try again.")
                continue
            if getpass.getpass("Type it again (hidden): ") != first:
                print("  The two didn't match. Try again.")
                continue
            break

        answer = input(f"\nChange the password for {user.email} and sign it out everywhere? Type yes: ")
        if answer.strip().lower() != "yes":
            print("Nothing changed.")
            return 1

        now = datetime.now(timezone.utc)
        user.password_hash = await asyncio.to_thread(get_password_hash, first)
        user.password_changed_at = now  # sign-ins from before now stop working
        user.failed_login_attempts = 0
        user.account_locked_until = None
        await db.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user.id, RefreshToken.revoked.is_(False))
            .values(revoked=True, revoked_at=now)
            .execution_options(synchronize_session=False)
        )
        await db.commit()

    print(f"\nDone. {user.email} can now sign in with the new password (plus the emailed code).")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
