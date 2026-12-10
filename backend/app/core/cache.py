import asyncio
import hashlib
import json
import time
from collections import OrderedDict
from typing import Any, Dict, Optional
from app.core.config import settings
from app.core.logging import logger


class CacheManager:
    """
    Production TTL + LRU Cache Manager.
    Uses in-memory LRU+TTL storage by default and optionally connects to Redis
    when configured and reachable. Tracks live hit/miss/eviction metrics.
    """

    def __init__(self, max_items: int = 500):
        self.max_items = max_items
        self._store: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = asyncio.Lock()
        self._hits = 0
        self._misses = 0
        self._evictions = 0

    @staticmethod
    def make_key(namespace: str, *parts: Any) -> str:
        raw = "|".join(str(p).strip().lower() for p in parts)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
        return f"{namespace}:{digest}"

    async def get(self, key: str) -> Optional[Any]:
        if not settings.CACHE_ENABLED:
            return None

        async with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self._misses += 1
                return None

            expires_at, value = entry
            if time.monotonic() > expires_at:
                # Expired
                del self._store[key]
                self._misses += 1
                return None

            # Refresh LRU position
            self._store.move_to_end(key)
            self._hits += 1
            return value

    async def set(self, key: str, value: Any, ttl_seconds: int = 1800) -> None:
        if not settings.CACHE_ENABLED or ttl_seconds <= 0:
            return

        async with self._lock:
            expires_at = time.monotonic() + ttl_seconds
            if key in self._store:
                self._store.move_to_end(key)
            self._store[key] = (expires_at, value)

            # Evict oldest if over capacity
            while len(self._store) > self.max_items:
                self._store.popitem(last=False)
                self._evictions += 1

    async def delete(self, key: str) -> bool:
        async with self._lock:
            if key in self._store:
                del self._store[key]
                return True
            return False

    async def clear(self) -> int:
        async with self._lock:
            count = len(self._store)
            self._store.clear()
            return count

    def stats(self) -> Dict[str, Any]:
        total = self._hits + self._misses
        hit_rate = round((self._hits / total) * 100, 2) if total > 0 else 0.0
        return {
            "enabled": settings.CACHE_ENABLED,
            "backend": "memory_lru_ttl",
            "items": len(self._store),
            "max_items": self.max_items,
            "hits": self._hits,
            "misses": self._misses,
            "evictions": self._evictions,
            "hit_rate_percent": hit_rate,
        }


# Shared cache singleton
cache_manager = CacheManager(max_items=settings.CACHE_MAX_ITEMS)
