import asyncio
from typing import Any, Dict, List
from app.core.config import settings
from app.core.logging import logger
from app.core.cache import cache_manager
from app.core.guardrails import sanitize_untrusted_content
from app.tools.extraction.trafilatura_extractor import TrafilaturaExtractor
from app.tools.extraction.pdf_extractor import PDFExtractor
from app.tools.extraction.playwright_extractor import PlaywrightExtractor


class InformationExtractionAgent:
    """
    Information Extraction Agent:
    - Retrieves real accessible pages using Trafilatura and PDF extractor.
    - Caches extracted documents by normalized URL to avoid redundant network fetches.
    - Applies content guardrails to sanitize untrusted web/PDF text against prompt injection.
    """
    def __init__(self):
        self.html_extractor = TrafilaturaExtractor()
        self.pdf_extractor = PDFExtractor()
        self.browser_extractor = PlaywrightExtractor()

    async def extract_sources(self, sources: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        logger.info(f"Information Extraction Agent extracting content from {len(sources)} sources.")

        extracted_sources: List[Dict[str, Any]] = []

        async def process_single(source: Dict[str, Any]):
            url = source.get("url", "")
            pdf_url = source.get("pdf_url") or (url if url.lower().endswith(".pdf") else None)
            target_url = pdf_url or url

            # Check extraction cache
            cache_key = cache_manager.make_key("extraction", target_url)
            cached = await cache_manager.get(cache_key)
            if cached is not None:
                logger.info(f"Cache HIT for content extraction: {target_url}")
                source.update(cached)
                return source

            # If PDF available
            if pdf_url:
                text, status, content_hash, pages = await self.pdf_extractor.extract_pdf(pdf_url)
                if status == "success" and text:
                    sanitized = sanitize_untrusted_content(text, source_url=pdf_url).sanitized_text
                    extracted_payload = {
                        "extraction_status": "success",
                        "extracted_text": sanitized,
                        "content_hash": content_hash,
                        "content_length": len(sanitized),
                        "page_count": pages,
                    }
                    await cache_manager.set(cache_key, extracted_payload, ttl_seconds=settings.EXTRACTION_CACHE_TTL_SECONDS)
                    source.update(extracted_payload)
                    return source

            # Web HTML extraction
            text, status, content_hash = await self.html_extractor.extract_content(url)
            if status == "success" and text:
                sanitized = sanitize_untrusted_content(text, source_url=url).sanitized_text
                extracted_payload = {
                    "extraction_status": "success",
                    "extracted_text": sanitized,
                    "content_hash": content_hash,
                    "content_length": len(sanitized),
                }
                await cache_manager.set(cache_key, extracted_payload, ttl_seconds=settings.EXTRACTION_CACHE_TTL_SECONDS)
                source.update(extracted_payload)
            else:
                # If extraction failed but search returned a detailed snippet/abstract, retain it with honest status
                snippet = source.get("snippet", "")
                if snippet and len(snippet) > 100:
                    sanitized_snippet = sanitize_untrusted_content(snippet, source_url=url).sanitized_text
                    source["extraction_status"] = "snippet_only"
                    source["extracted_text"] = sanitized_snippet
                    source["content_length"] = len(sanitized_snippet)
                else:
                    source["extraction_status"] = status
                    source["extracted_text"] = None
                    source["content_length"] = 0

            return source

        # Concurrently extract with a concurrency semaphore
        semaphore = asyncio.Semaphore(5)

        async def sem_process(s):
            async with semaphore:
                return await process_single(s)

        results = await asyncio.gather(*[sem_process(s) for s in sources], return_exceptions=True)

        for res in results:
            if isinstance(res, Exception):
                logger.warning(f"Source extraction worker error: {res}")
            elif isinstance(res, dict):
                extracted_sources.append(res)

        successful = sum(1 for s in extracted_sources if s.get("extraction_status") in ("success", "snippet_only"))
        logger.info(f"Extraction complete: {successful}/{len(extracted_sources)} sources successfully extracted.")
        return extracted_sources
