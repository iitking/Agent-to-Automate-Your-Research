import asyncio
import pytest
from app.core.cache import CacheManager


@pytest.mark.asyncio
async def test_cache_set_get_and_stats():
    cache = CacheManager(max_items=3)
    key = cache.make_key("web_search", "Quantum Computing", 5)

    assert await cache.get(key) is None

    await cache.set(key, [{"title": "Result 1"}], ttl_seconds=60)
    hit = await cache.get(key)
    assert hit == [{"title": "Result 1"}]

    stats = cache.stats()
    assert stats["hits"] == 1
    assert stats["misses"] == 1
    assert stats["items"] == 1


@pytest.mark.asyncio
async def test_cache_lru_eviction():
    cache = CacheManager(max_items=2)
    await cache.set("k1", "v1", ttl_seconds=60)
    await cache.set("k2", "v2", ttl_seconds=60)
    # Access k1 so k2 becomes least-recently-used
    assert await cache.get("k1") == "v1"

    await cache.set("k3", "v3", ttl_seconds=60)
    assert await cache.get("k2") is None
    assert await cache.get("k1") == "v1"
    assert await cache.get("k3") == "v3"
    assert cache.stats()["evictions"] == 1


@pytest.mark.asyncio
async def test_cache_ttl_expiration():
    cache = CacheManager(max_items=10)
    await cache.set("short", "val", ttl_seconds=0.05)
    assert await cache.get("short") == "val"
    await asyncio.sleep(0.08)
    assert await cache.get("short") is None
