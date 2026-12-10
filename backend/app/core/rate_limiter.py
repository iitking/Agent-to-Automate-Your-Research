import asyncio
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Deque, Dict, Optional
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from app.core.config import settings
from app.core.logging import logger


@dataclass
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    reset_seconds: int
    retry_after: int = 0


class SlidingWindowRateLimiter:
    """
    Thread/async-safe sliding-window rate limiter keyed by client identifier and bucket.
    """

    def __init__(self):
        self._buckets: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()
        self._blocked_count = 0

    async def check(
        self,
        key: str,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision:
        if not settings.RATE_LIMIT_ENABLED or limit <= 0:
            return RateLimitDecision(
                allowed=True,
                limit=limit,
                remaining=limit,
                reset_seconds=window_seconds,
            )

        now = time.monotonic()
        cutoff = now - window_seconds

        async with self._lock:
            dq = self._buckets[key]
            while dq and dq[0] <= cutoff:
                dq.popleft()

            if len(dq) >= limit:
                oldest = dq[0]
                retry_after = max(1, int((oldest + window_seconds) - now) + 1)
                self._blocked_count += 1
                return RateLimitDecision(
                    allowed=False,
                    limit=limit,
                    remaining=0,
                    reset_seconds=retry_after,
                    retry_after=retry_after,
                )

            dq.append(now)
            remaining = max(0, limit - len(dq))
            reset_seconds = (
                max(1, int((dq[0] + window_seconds) - now) + 1)
                if dq
                else window_seconds
            )
            return RateLimitDecision(
                allowed=True,
                limit=limit,
                remaining=remaining,
                reset_seconds=reset_seconds,
            )

    def stats(self) -> Dict[str, int | bool]:
        return {
            "enabled": settings.RATE_LIMIT_ENABLED,
            "active_buckets": len(self._buckets),
            "blocked_requests": self._blocked_count,
        }


class ProviderRateLimiter:
    """
    Outbound async rate limiter to respect external API quotas (arXiv, Crossref, Tavily, etc.).
    Ensures minimum interval / max requests per second per provider.
    """

    def __init__(self):
        self._locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._last_call: Dict[str, float] = {}
        # Minimum spacing in seconds between outbound requests per provider
        self._min_intervals: Dict[str, float] = {
            "arxiv": 1.0,
            "semantic_scholar": 0.5,
            "crossref": 0.2,
            "tavily": 0.2,
            "brave": 0.2,
            "live_web": 0.5,
        }

    async def acquire(self, provider: str) -> None:
        min_interval = self._min_intervals.get(provider.lower(), 0.1)
        async with self._locks[provider]:
            now = time.monotonic()
            last = self._last_call.get(provider, 0.0)
            wait_time = min_interval - (now - last)
            if wait_time > 0:
                await asyncio.sleep(wait_time)
            self._last_call[provider] = time.monotonic()


api_rate_limiter = SlidingWindowRateLimiter()
provider_rate_limiter = ProviderRateLimiter()


def _extract_client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    FastAPI middleware applying sliding-window rate limits to /api/* routes.
    Applies stricter limits on POST /api/research creation requests.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path

        # Skip health checks and non-API static assets
        if not path.startswith("/api"):
            return await call_next(request)

        client_ip = _extract_client_ip(request)

        # Stricter rate limit for expensive research task creation
        if request.method == "POST" and path == "/api/research":
            bucket_key = f"research_create:{client_ip}"
            limit = settings.RESEARCH_CREATE_RATE_LIMIT
            window = settings.RESEARCH_CREATE_WINDOW_SECONDS
        else:
            bucket_key = f"api_general:{client_ip}"
            limit = settings.API_RATE_LIMIT_REQUESTS
            window = settings.API_RATE_LIMIT_WINDOW_SECONDS

        decision = await api_rate_limiter.check(bucket_key, limit=limit, window_seconds=window)

        if not decision.allowed:
            logger.warning(f"Rate limit exceeded for {client_ip} on {request.method} {path}")
            return JSONResponse(
                status_code=429,
                content={
                    "detail": f"Rate limit exceeded. Try again in {decision.retry_after} seconds.",
                    "retry_after": decision.retry_after,
                },
                headers={
                    "Retry-After": str(decision.retry_after),
                    "X-RateLimit-Limit": str(decision.limit),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(decision.reset_seconds),
                },
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(decision.limit)
        response.headers["X-RateLimit-Remaining"] = str(decision.remaining)
        response.headers["X-RateLimit-Reset"] = str(decision.reset_seconds)
        return response
