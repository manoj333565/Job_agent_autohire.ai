"""
scrapers/tavily_scraper.py — Tavily AI Search Job Discovery Channel (F1 Bonus)
==============================================================================
Uses the Tavily Search API (when TAVILY_API_KEY is configured) to discover
recent public AI/ML & Python job postings across ATS boards and career pages.
Gracefully marks itself unavailable when TAVILY_API_KEY is not configured.
"""

import logging
from typing import Any, Dict, List

import config as cfg
from scrapers.base_scraper import BaseScraper

logger = logging.getLogger("CareerPilot.Scrapers.Tavily")


class TavilyJobScraper(BaseScraper):
    """Optional AI-powered job discovery scraper backed by Tavily Search API."""

    def __init__(self, timeout_seconds: int = 20, mock_mode: bool = False):
        super().__init__(name="tavily", timeout_seconds=timeout_seconds, mock_mode=mock_mode)

    def scrape(self, max_jobs: int = 10) -> List[Dict[str, Any]]:
        if self.mock_mode:
            return self.get_mock_jobs(count=max_jobs)

        api_key = getattr(cfg, "TAVILY_API_KEY", "")
        if not api_key:
            self.last_status = "protected_unavailable"
            self.last_status_reason = "tavily_api_key_unconfigured"
            logger.info("[TAVILY] TAVILY_API_KEY not configured; skipping Tavily job discovery.")
            return []

        try:
            from tavily import TavilyClient
        except ImportError:
            self.last_status = "protected_unavailable"
            self.last_status_reason = "tavily_package_not_installed"
            logger.warning("[TAVILY] tavily-python package not installed.")
            return []

        keywords = getattr(cfg, "SEARCH_KEYWORDS", None) or ["Python AI Engineer", "Machine Learning Engineer"]
        locations = getattr(cfg, "SEARCH_LOCATIONS", None) or ["Remote", "India"]
        query = f"{keywords[0]} jobs {locations[0]} site:boards.greenhouse.io OR site:jobs.lever.co"

        client = TavilyClient(api_key=api_key)
        response = client.search(query=query, max_results=min(max_jobs, 10))
        results = response.get("results", []) if isinstance(response, dict) else []

        jobs: List[Dict[str, Any]] = []
        seen_urls = set()
        for item in results:
            if len(jobs) >= max_jobs:
                break
            url = self.canonicalize_url(item.get("url", ""))
            title = (item.get("title") or "").strip()
            snippet = (item.get("content") or "").strip()
            if not url or not title or url in seen_urls:
                continue
            seen_urls.add(url)
            jobs.append(
                self.normalize_job(
                    title=title[:120],
                    company=item.get("company") or "Tavily Discovered Employer",
                    location=locations[0],
                    job_url=url,
                    description=snippet or f"{title} discovered via Tavily AI search.",
                    experience="0-2 years",
                    posted_date="Recent",
                    application_url=url,
                )
            )
        return jobs

    def get_mock_jobs(self, count: int = 5) -> List[Dict[str, Any]]:
        mock_data = [
            {
                "title": "Junior AI Engineer (RAG & LangGraph)",
                "company": "Tavily Discovery Labs",
                "location": "Remote",
                "job_url": "https://boards.greenhouse.io/tavilylabs/jobs/mock-tavily-901",
                "description": "Build LLM agent workflows using Python, LangGraph, RAG, and FastAPI.",
                "experience": "0-2 years",
                "posted_date": "Today",
                "skills_required": ["Python", "LangGraph", "RAG", "FastAPI"],
                "application_url": "https://boards.greenhouse.io/tavilylabs/jobs/mock-tavily-901",
            }
        ]
        return [self.normalize_job(**item) for item in mock_data[:count]]
