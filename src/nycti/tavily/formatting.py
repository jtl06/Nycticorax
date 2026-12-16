from __future__ import annotations

import re

from nycti.tavily.models import TavilyExtractResponse, TavilySearchResponse


def format_tavily_search_message(response: TavilySearchResponse, *, max_items: int = 5) -> str:
    if not response.results:
        return f"No web results found for: {response.query}"

    lines = [f"Tavily web results for: {response.query}"]
    for index, result in enumerate(response.results[:max_items], start=1):
        snippet = " ".join(result.content.split())
        if len(snippet) > 180:
            snippet = f"{snippet[:177]}..."
        line = f"{index}. {result.title}\n{result.url}"
        if result.published_date:
            line += f"\nPublished: {result.published_date}"
        if snippet:
            line += f"\n{snippet}"
        lines.append(line)
    return "\n\n".join(lines)


def format_search_fallback(response: TavilySearchResponse) -> str:
    """Brief display text only. The evidence ledger handles links in cited mode."""
    def excerpt(value: str, cap: int) -> str:
        text = re.sub(r"\[([^\]\n]+)\]\(https?://[^\s)]+\)", r"\1", value, flags=re.I)
        text = re.sub(r"https?://\S+", "", text, flags=re.I)
        clean = " ".join(text.split())
        return clean if len(clean) <= cap else clean[:cap - 3].rstrip() + "..."

    items = [": ".join(filter(None, (excerpt(r.title, 90), excerpt(r.content, 150))))
             for r in response.results[:3]]
    lines = [f"- {item}" for item in items if item]
    if not lines:
        return ""
    return "I couldn't finish the normal synthesis, but the search results point to:\n" + "\n".join(lines)


def format_tavily_image_search_message(response: TavilySearchResponse, *, max_items: int = 3) -> str:
    images = list(response.images or [])
    if not images:
        return f"No image results found for: {response.query}"
    lines = [
        f"Tavily image results for: {response.query}",
        "Use one direct image URL below if the user wants to see what it looks like.",
    ]
    for index, image_url in enumerate(images[:max_items], start=1):
        lines.append(f"{index}. {image_url}")
    return "\n".join(lines)


def format_tavily_extract_message(response: TavilyExtractResponse, *, max_chars: int = 1800) -> str:
    if not response.results:
        return f"No extractable content found for: {response.url}"
    result = response.results[0]
    content = " ".join(result.raw_content.split())
    if len(content) > max_chars:
        content = f"{content[: max_chars - 3].rstrip()}..."
    lines = [f"Tavily extract for: {result.url}"]
    if result.title:
        lines.append(f"Title: {result.title}")
    if response.query:
        lines.append(f"Focus: {response.query}")
    lines.append(content)
    return "\n".join(lines)
