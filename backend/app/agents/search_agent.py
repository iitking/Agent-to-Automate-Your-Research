import asyncio
import uuid
from typing import Any, Dict, List
from app.core.config import settings
from app.core.logging import logger
from app.core.cache import cache_manager
from app.core.rate_limiter import provider_rate_limiter
from app.tools.search.search_router import SearchRouter
from app.tools.academic.arxiv_client import ArxivClient
from app.tools.academic.semantic_scholar_client import SemanticScholarClient
from app.tools.academic.crossref_client import CrossrefClient
from app.tools.validation.url_validator import normalize_url


class ResearchSearchAgent:
    """
    Research Search Agent:
    - Executes actual API calls against live web and academic engines.
    - Enforces outbound provider rate limits and caches results by query.
    - Normalizes results into a common schema and eliminates duplicate URLs.
    """
    def __init__(self):
        self.web_router = SearchRouter()
        self.arxiv = ArxivClient()
        self.semantic_scholar = SemanticScholarClient()
        self.crossref = CrossrefClient()

    async def _cached_academic_search(self, provider: str, query: str, limit: int) -> List[Dict[str, Any]]:
        cache_key = cache_manager.make_key(f"academic_{provider}", query, limit)
        cached = await cache_manager.get(cache_key)
        if cached is not None:
            logger.info(f"Cache HIT for {provider}: {query}")
            return [dict(item) for item in cached]

        await provider_rate_limiter.acquire(provider)
        if provider == "arxiv":
            results = await self.arxiv.search(query, max_results=limit)
        elif provider == "crossref":
            results = await self.crossref.search(query, limit=limit)
        elif provider == "semantic_scholar":
            results = await self.semantic_scholar.search(query, limit=limit)
        else:
            results = []

        if results:
            await cache_manager.set(cache_key, results, ttl_seconds=settings.SEARCH_CACHE_TTL_SECONDS)
        return results

    async def execute_search(
        self,
        queries: List[str],
        include_academic: bool = True,
        max_sources: int = 20,
    ) -> List[Dict[str, Any]]:
        logger.info(f"Search Agent executing queries across web and academic providers (max: {max_sources})")

        collected_sources: List[Dict[str, Any]] = []
        seen_urls: set[str] = set()

        # Deduplicate and limit queries
        target_queries = list(dict.fromkeys(queries))[:settings.MAX_SEARCH_QUERIES]

        for query in target_queries:
            if len(collected_sources) >= max_sources:
                break

            tasks = [self.web_router.search(query, max_results=4)]
            if include_academic:
                tasks.append(self._cached_academic_search("arxiv", query, 3))
                tasks.append(self._cached_academic_search("crossref", query, 3))
                if settings.SEMANTIC_SCHOLAR_API_KEY:
                    tasks.append(self._cached_academic_search("semantic_scholar", query, 3))

            results_groups = await asyncio.gather(*tasks, return_exceptions=True)

            for group in results_groups:
                if isinstance(group, Exception):
                    logger.warning(f"Search query error: {group}")
                    continue
                for item in group:
                    url = item.get("url")
                    if not url:
                        continue
                    clean_url = normalize_url(url)
                    if clean_url in seen_urls:
                        continue

                    seen_urls.add(clean_url)
                    item["id"] = str(uuid.uuid4())
                    item["url"] = clean_url
                    collected_sources.append(item)

                    if len(collected_sources) >= max_sources:
                        break

        logger.info(f"Search Agent collected {len(collected_sources)} unique real sources.")
        return collected_sources
