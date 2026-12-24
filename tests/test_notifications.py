"""Dismiss and "Clear all" in the notification panel."""
import pytest
import pytest_asyncio
from sqlalchemy import select, text

from _realdb import fresh_database, requires_test_db

pytestmark = [pytest.mark.asyncio, requires_test_db]


@pytest_asyncio.fixture
async def db():
    import app.models  # noqa: F401
    import app.models.airport_transfer  # noqa: F401  (Booking refers to it by name)
    import app.models.notifications  # noqa: F401  (not exported by app.models)

    async with fresh_database(["notifications"], autoflush=False) as (session, _engine):
        await session.execute(text("insert into tenants (id, name, email) values (1, 'Agency', 'a@x.io')"))
        await session.execute(
            text(
                "insert into users (id, full_name, email, tenant_id) values "
                "(1, 'Me', 'me@x.io', 1), (2, 'Colleague', 'c@x.io', 1)"
            )
        )
        await session.commit()
        yield session


async def _notify(db, user_id, count=1):
    from app.models.notifications import NotificationType
    from app.services.notification import NotificationService

    made = []
    for i in range(count):
        made += await NotificationService.create(db, 1, user_id, NotificationType.booking, f"N{i}", "Message")
    await db.commit()
    return made


async def test_dismiss_returns_a_response_the_app_can_read(db):
    """It used to save, then crash building the reply, so the app showed "Unable to dismiss"."""
    from app.schemas.notification import NotificationOut
    from app.services.notification import NotificationService

    [n] = await _notify(db, 1)
    out = NotificationOut.model_validate(await NotificationService.archive(db, 1, n.id))
    assert out.is_archived and out.updated_at is not None
    counts = await NotificationService.get_counts(db, 1)
    assert counts.total_count == 0


async def test_clear_all_empties_only_my_feed(db):
    from app.models.notifications import Notification
    from app.services.notification import NotificationService

    mine = await _notify(db, 1, 3)
    await NotificationService.mark_as_read(db, 1, mine[0].id)
    await _notify(db, 2, 2)

    assert await NotificationService.archive_all(db, 1) == 3
    assert (await NotificationService.get_counts(db, 1)).total_count == 0
    assert (await NotificationService.get_counts(db, 2)).total_count == 2
    archived = (await db.execute(select(Notification).where(Notification.user_id == 1))).scalars().all()
    assert all(n.archived_at is not None for n in archived)


async def test_clear_all_route_is_mounted():
    from app.routers.notifications import router

    assert any(r.path == "/notifications/clear-all" and "POST" in r.methods for r in router.routes)
