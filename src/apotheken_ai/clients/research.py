from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)


@dataclass
class ResearchSource:
    title: str
    url: str
    snippet: str
    source_type: str  # "europepmc" | "wikipedia" | "web"


async def search_europepmc(query: str, max_results: int = 5) -> list[ResearchSource]:
    """Search open scientific/medical literature via EuropePMC REST API."""
    url = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
    params = {
        "query": query,
        "format": "json",
        "pageSize": str(max_results),
        "resultType": "core",
    }
    sources: list[ResearchSource] = []
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(url, params=params)
            if resp.status_code != 200:
                return sources
            data = resp.json()
            for item in data.get("resultList", {}).get("result", [])[:max_results]:
                title = (item.get("title") or "").strip()
                pmid = item.get("pmid") or item.get("id") or ""
                abstract = re.sub(r"<[^>]+>", " ", item.get("abstractText") or "").strip()
                year = item.get("pubYear") or ""
                journal = item.get("journalTitle") or ""
                link = f"https://europepmc.org/article/MED/{pmid}" if pmid else "https://europepmc.org/"
                if title:
                    snippet = f"({journal}, {year}) {abstract[:700]}"
                    sources.append(ResearchSource(title=title, url=link, snippet=snippet, source_type="europepmc"))
    except Exception as exc:
        logger.warning("EuropePMC search failed: %s", exc)
    return sources


async def search_wikipedia_de(query: str, max_results: int = 3) -> list[ResearchSource]:
    """Search German Wikipedia summaries for quick clinical/pharmacy background context."""
    url = "https://de.wikipedia.org/w/api.php"
    params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "srlimit": str(max_results),
        "format": "json",
    }
    headers = {"User-Agent": "RiesingerApothekenAI/0.1 (internal pharmacy research)"}
    sources: list[ResearchSource] = []
    try:
        async with httpx.AsyncClient(timeout=15.0, headers=headers) as client:
            resp = await client.get(url, params=params)
            if resp.status_code != 200:
                return sources
            hits = resp.json().get("query", {}).get("search", [])
            for h in hits[:max_results]:
                title = h.get("title", "")
                if not title:
                    continue
                sum_resp = await client.get(
                    f"https://de.wikipedia.org/api/rest_v1/page/summary/{title.replace(' ', '_')}"
                )
                extract = ""
                page_url = f"https://de.wikipedia.org/wiki/{title.replace(' ', '_')}"
                if sum_resp.status_code == 200:
                    sjson = sum_resp.json()
                    extract = (sjson.get("extract") or "")[:700]
                    page_url = sjson.get("content_urls", {}).get("desktop", {}).get("page", page_url)
                sources.append(
                    ResearchSource(title=title, url=page_url, snippet=extract, source_type="wikipedia")
                )
    except Exception as exc:
        logger.warning("Wikipedia DE search failed: %s", exc)
    return sources


async def gather_topic_sources(topic: str) -> list[ResearchSource]:
    """Run external medical/general background searches in sequence."""
    epmc = await search_europepmc(topic, max_results=5)
    wiki = await search_wikipedia_de(topic, max_results=3)
    return epmc + wiki
