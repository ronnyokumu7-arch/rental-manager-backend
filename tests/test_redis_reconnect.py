"""Redis going away must not switch caching and the scheduled jobs off until a restart."""
import pytest

from app.core import redis_client


class FakeRedis:
    up = True
    pings = 0

    async def ping(self):
        self.pings += 1
        if not self.up:
            raise ConnectionError("down")


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(redis_client.time, "monotonic", lambda: now[0])
    return now


@pytest.mark.asyncio
async def test_comes_back_by_itself(monkeypatch, clock):
    redis = FakeRedis()
    monkeypatch.setattr(redis_client, "_redis_client", redis)
    monkeypatch.setattr(redis_client, "_redis_available", True)
    monkeypatch.setattr(redis_client, "_next_try", 0.0)

    redis.up = False
    assert await redis_client.get_redis() is None
    tried = redis.pings
    assert await redis_client.get_redis() is None
    assert redis.pings == tried  # not on every request while it is down

    redis.up = True
    clock[0] += redis_client.RETRY_SECONDS
    assert await redis_client.get_redis() is redis
    assert redis_client.is_redis_available()


@pytest.mark.asyncio
async def test_down_at_startup_is_tried_again(monkeypatch, clock):
    redis = FakeRedis()
    redis.up = False
    monkeypatch.setattr(redis_client, "_redis_client", None)
    monkeypatch.setattr(redis_client, "_redis_available", False)
    monkeypatch.setattr(redis_client, "_next_try", 0.0)
    monkeypatch.setattr(redis_client.aioredis, "from_url", lambda *_a, **_k: redis)

    await redis_client.init_redis()
    assert await redis_client.get_redis() is None
    redis.up = True
    clock[0] += redis_client.RETRY_SECONDS
    assert await redis_client.get_redis() is redis
