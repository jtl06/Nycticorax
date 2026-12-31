"""One text-search route for chat and deep research. Images and reads stay on Tavily."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx

from nycti.tavily.models import TavilyError, TavilySearchResponse, TavilySearchResult

if TYPE_CHECKING:
    from nycti.tavily.client import TavilyClient

LOGGER = logging.getLogger(__name__)
EXA_SEARCH_URL = "https://api.exa.ai/search"
# Leave room for a fallback within the existing 12s research and 15s chat deadlines.
EXA_TIMEOUT_SECONDS = 4.0
_WINDOWS = {"day": 1, "week": 7, "month": 30, "year": 365}


class SearchUnavailable(Exception):
    pass


def _request(query: str, limit: int, *, topic: str = "", time_range: str = "", country: str = "") -> dict:
    body: dict = {"type": "auto", "query": query, "numResults": limit, "contents": {"highlights": True}}
    if time_range:
        since = datetime.now(timezone.utc) - timedelta(days=_WINDOWS[time_range])
        body["startPublishedDate"] = since.isoformat()
    # Exa's legacy 'financial report' category excludes market news. Use ranking hints instead.
    if topic == "finance":
        body["objective"] = "Find financial evidence, prioritizing issuer disclosures and relevant market reporting."
    elif topic == "news":
        body["objective"] = "Find recent news reports and original announcements about this event."
    if country:
        if len(country) == 2 and country.isascii() and country.isalpha():
            body["userLocation"] = country.upper()
        else:
            body["objective"] = f"Prioritize local sources from {country}."
    return body


def _parse(query: str, data: object, limit: int) -> TavilySearchResponse:
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("Missing Exa results")
    results = []
    for item in data["results"]:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url or any(c.isspace() for c in url):
            continue
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
                continue
        except ValueError:
            continue
        highlights = item.get("highlights")
        text = " ".join(s for s in highlights if isinstance(s, str)).strip() if isinstance(highlights, list) else ""
        if not text and isinstance(item.get("text"), str):
            text = item["text"].strip()
        if not text:
            continue
        title, date = item.get("title"), item.get("publishedDate")
        results.append(TavilySearchResult(
            title=(" ".join(title.split()) if isinstance(title, str) else "") or parsed.hostname,
            url=url, content=text, published_date=date.strip() if isinstance(date, str) else "",
        ))
        if len(results) == limit:
            break
    return TavilySearchResponse(query, results, provider="Exa")


async def search_web(query: str, *, exa: httpx.AsyncClient | None, tavily: TavilyClient,
                     max_results: int, **options: str) -> TavilySearchResponse:
    if exa is not None:
        limit = max(1, min(max_results, 8))
        try:
            async with asyncio.timeout(EXA_TIMEOUT_SECONDS):
                response = await exa.post(EXA_SEARCH_URL, json=_request(query, limit, **options))
                response.raise_for_status()
                result = _parse(query, response.json(), limit)
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            # Provider bodies and exception strings can contain private query text.
            reason = str(exc.response.status_code) if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            LOGGER.warning("Exa search failed (%s).", reason)
            if not getattr(tavily, "api_key", None):
                raise SearchUnavailable from None
        else:
            if result.results or not getattr(tavily, "api_key", None):
                return result
    try:
        return await tavily.search(query=query, max_results=max_results, **options)
    except (TavilyError, OSError):
        raise SearchUnavailable from None
