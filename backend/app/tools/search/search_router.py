from typing import Any, Dict, List
from app.core.config import settings
from app.core.logging import logger
from app.core.cache import cache_manager
from app.core.rate_limiter import provider_rate_limiter
from app.tools.search.tavily_client import TavilySearchClient
from app.tools.search.brave_client import BraveSearchClient
from app.tools.search.ddg_client import LiveWebSearchClient


class SearchRouter:
    """
    Intelligent router for live web searches with TTL caching and outbound rate limiting.
    Prioritizes Tavily -> Brave -> Live Web search.
    Never uses mock data.
    """
    def __init__(self):
        self.tavily = TavilySearchClient() if settings.TAVILY_API_KEY else None
        self.brave = BraveSearchClient() if settings.BRAVE_SEARCH_API_KEY else None
        self.live_web = LiveWebSearchClient()

    async def search(self, query: str, max_results: int = 5) -> List[Dict[str, Any]]:
        cache_key = cache_manager.make_key("web_search", query, max_results)
        cached = await cache_manager.get(cache_key)
        if cached is not None:
            logger.info(f"Cache HIT for web search: {query}")
            return [dict(item) for item in cached]

        results: List[Dict[str, Any]] = []

        if self.tavily:
            try:
                await provider_rate_limiter.acquire("tavily")
                logger.info(f"Searching via Tavily: {query}")
                results = await self.tavily.search(query, max_results=max_results)
                if results:
                    await cache_manager.set(cache_key, results, ttl_seconds=settings.SEARCH_CACHE_TTL_SECONDS)
                return results
            except Exception as e:
                logger.warning(f"Tavily search failed, attempting fallback: {e}")

        if self.brave:
            try:
                await provider_rate_limiter.acquire("brave")
                logger.info(f"Searching via Brave: {query}")
                results = await self.brave.search(query, count=max_results)
                if results:
                    await cache_manager.set(cache_key, results, ttl_seconds=settings.SEARCH_CACHE_TTL_SECONDS)
                return results
            except Exception as e:
                logger.warning(f"Brave search failed, attempting fallback: {e}")

        await provider_rate_limiter.acquire("live_web")
        logger.info(f"Searching via live web search: {query}")
        results = await self.live_web.search(query, max_results=max_results)
        if results:
            await cache_manager.set(cache_key, results, ttl_seconds=settings.SEARCH_CACHE_TTL_SECONDS)
        return results
