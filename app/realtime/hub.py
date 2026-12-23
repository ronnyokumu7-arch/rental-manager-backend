# app/realtime/hub.py
"""Hear committed change notices from Postgres and hand them to open streams.

One dedicated connection LISTENs on the change channel for the whole process.
Each open stream registers a Subscriber with a filter saying which notices its
viewer may hear about. When the listening connection drops, every stream is
told to re-sync (re-read everything), because notices sent meanwhile are lost.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from app.realtime.changes import CHANNEL

logger = logging.getLogger(__name__)

Notice = dict[str, Any]

# Render closes idle Postgres connections after ~5 minutes; ping well inside that.
_KEEPALIVE_SECONDS = 60
_QUEUE_SIZE = 200


@dataclass(eq=False)
class Subscriber:
    """One open stream: what its viewer may hear, and what is waiting to be sent."""

    wants: Callable[[Notice], bool]
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=_QUEUE_SIZE))
    resync: bool = False

    def offer(self, notices: list[Notice]) -> None:
        for notice in notices:
            try:
                if not self.wants(notice):
                    continue
            except Exception:
                continue
            try:
                self.queue.put_nowait(notice)
            except asyncio.QueueFull:
                # Too far behind: drop the backlog and ask the screen to re-read everything.
                self.resync = True
                self._drain()
                self.queue.put_nowait({"k": "*"})
                return

    def tell_resync(self) -> None:
        self.resync = True
        self._drain()
        try:
            self.queue.put_nowait({"k": "*"})
        except asyncio.QueueFull:
            pass

    def _drain(self) -> None:
        while not self.queue.empty():
            self.queue.get_nowait()


class Hub:
    def __init__(self) -> None:
        self._subscribers: set[Subscriber] = set()
        self._task: asyncio.Task | None = None
        self._dsn: str | None = None

    # ── subscribers ──────────────────────────────────────────────────────
    def add(self, subscriber: Subscriber) -> None:
        self._subscribers.add(subscriber)

    def remove(self, subscriber: Subscriber) -> None:
        self._subscribers.discard(subscriber)

    @property
    def listeners(self) -> int:
        return len(self._subscribers)

    def publish(self, notices: list[Notice]) -> None:
        """Hand notices to every stream allowed to hear them."""
        for subscriber in list(self._subscribers):
            subscriber.offer(notices)

    def resync_all(self) -> None:
        for subscriber in list(self._subscribers):
            subscriber.tell_resync()

    def _on_notify(self, _conn: Any, _pid: int, _channel: str, payload: str) -> None:
        try:
            notices = json.loads(payload)
        except ValueError:
            return
        if isinstance(notices, list):
            self.publish([n for n in notices if isinstance(n, dict)])

    # ── the listening connection ─────────────────────────────────────────
    def start(self, dsn: str) -> None:
        if self._task is None:
            self._dsn = dsn
            self._task = asyncio.create_task(self._run(), name="realtime-hub")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def _run(self) -> None:
        import asyncpg

        delay = 1.0
        while True:
            conn = None
            try:
                conn = await asyncpg.connect(self._dsn)
                await conn.add_listener(CHANNEL, self._on_notify)
                logger.info("realtime: listening for changes")
                # Anything sent while we weren't listening is lost: have screens re-read.
                self.resync_all()
                delay = 1.0
                while True:
                    await asyncio.sleep(_KEEPALIVE_SECONDS)
                    await conn.execute("SELECT 1")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("realtime: listener lost (%s); retrying in %.0fs", type(exc).__name__, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)
            finally:
                if conn is not None:
                    try:
                        await conn.close()
                    except Exception:
                        pass


hub = Hub()


def listen_dsn(database_url: str) -> str:
    """The app's database URL in the plain form asyncpg.connect accepts."""
    for prefix in ("postgresql+asyncpg://", "postgres://"):
        if database_url.startswith(prefix):
            return "postgresql://" + database_url[len(prefix):]
    return database_url
