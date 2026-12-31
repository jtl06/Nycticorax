from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TavilySearchResult:
    title: str
    url: str
    content: str
    score: float | None = None
    published_date: str = ""


@dataclass(frozen=True, slots=True)
class TavilySearchResponse:
    query: str
    results: list[TavilySearchResult]
    images: list[str] | None = None
    provider: str = "Tavily"


@dataclass(frozen=True, slots=True)
class TavilyExtractResult:
    url: str
    raw_content: str
    title: str = ""


@dataclass(frozen=True, slots=True)
class TavilyExtractResponse:
    url: str
    results: list[TavilyExtractResult]
    query: str | None = None


class TavilyError(Exception):
    pass


class TavilyAPIKeyMissingError(TavilyError):
    pass


class TavilyHTTPError(TavilyError):
    pass


class TavilyDataError(TavilyError):
    pass
