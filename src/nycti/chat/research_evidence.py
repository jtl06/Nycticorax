"""Pure deep-research evidence processing: normalize, rank, ground, validate reductions, render."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Iterable, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from nycti.llm.payloads import parse_json_object_payload
from nycti.tavily.models import TavilyExtractResult, TavilySearchResult

MAX_OUTCOME_SOURCE_EXCERPT_CHARS = 700
_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_SOURCE_ID_RE = re.compile(r"\[(S\d{1,2})\]", re.IGNORECASE)
_PRIMARY_PATH_TERMS = (
    "/docs", "/documentation", "/filing", "/investor", "/newsroom",
    "/press-release", "/publication", "/research", "/report",
)
_PRIMARY_TITLE_TERMS = ("annual report", "documentation", "official", "press release", "research paper")
_SECONDARY_HOST_TERMS = (
    "community.", "discuss.", "forum.", "forums.", "medium.com",
    "reddit.com", "substack.com", "wikipedia.org",
)


@dataclass(frozen=True, slots=True)
class ResearchSource:
    title: str
    url: str
    canonical_url: str
    snippet: str
    published_date: str
    score: float
    discovery_order: int


@dataclass(frozen=True, slots=True)
class RankedSources:
    """Globally ranked unique sources plus each query's top-ranked share of them."""

    ranked: tuple[ResearchSource, ...]
    per_query: tuple[tuple[ResearchSource, ...], ...]
    focus_query: Mapping[str, str]


def normalize_sources(
    results: Sequence[TavilySearchResult], query_index: int, *, max_results_per_query: int, max_excerpt_chars: int,
) -> tuple[ResearchSource, ...]:
    sources: dict[str, ResearchSource] = {}
    for index, result in enumerate(results):
        canonical = canonical_url(result.url)
        if canonical is None or canonical in sources:
            continue
        sources[canonical] = ResearchSource(
            title=cap_text(compact(result.title), 240) or "Untitled source",
            url=result.url.strip(),
            canonical_url=canonical,
            snippet=cap_text(compact(result.content), max_excerpt_chars),
            published_date=cap_text(compact(result.published_date), 64),
            score=float(result.score) if result.score is not None else 0.0,
            discovery_order=(query_index * max_results_per_query) + index,
        )
    return tuple(sources.values())


def source_rank(source: ResearchSource) -> tuple[int, float, int, int]:
    parsed = urlsplit(source.canonical_url)
    host, path, title = (parsed.hostname or "").casefold(), parsed.path.casefold(), source.title.casefold()
    primary = (
        6 * (host.endswith((".gov", ".edu")) or host in {"sec.gov", "www.sec.gov"})
        + 3 * any(term in path for term in _PRIMARY_PATH_TERMS)
        + 2 * any(term in title for term in _PRIMARY_TITLE_TERMS)
        - 4 * any(term in host for term in _SECONDARY_HOST_TERMS)
    )
    return primary, source.score, len(source.snippet), -source.discovery_order


def rank_sources(
    queries: Sequence[str], per_query_sources: Sequence[tuple[ResearchSource, ...]], max_sources_per_query: int,
) -> RankedSources:
    """Rank unique sources globally; each query keeps its top-ranked sources and the first query focuses each."""
    best: dict[str, ResearchSource] = {}
    focus: dict[str, str] = {}
    for query, sources in zip(queries, per_query_sources):
        for source in sources:
            focus.setdefault(source.canonical_url, query)
            current = best.get(source.canonical_url)
            if current is None or source_rank(source) > source_rank(current):
                best[source.canonical_url] = source
    ranked = tuple(sorted(best.values(), key=source_rank, reverse=True))
    position = {source.canonical_url: rank for rank, source in enumerate(ranked)}
    per_query = tuple(
        tuple(best[url] for url in sorted(
            {s.canonical_url for s in sources}, key=position.__getitem__,
        )[:max_sources_per_query])
        for sources in per_query_sources
    )
    return RankedSources(ranked, per_query, focus)


def extracted_content(
    results: Sequence[TavilyExtractResult], source: ResearchSource, max_chars: int,
) -> str:
    """Never attribute a different page's text to this source. Empty means use its snippet."""
    matching = next(
        (entry for entry in results if canonical_url(entry.url) == source.canonical_url),
        None,
    )
    return cap_text(compact(matching.raw_content if matching is not None else ""), max_chars)


def evidence_excerpt(source: ResearchSource, extracted: Mapping[str, str]) -> str:
    """Extracted content when available; the search snippet is the fallback evidence."""
    return extracted.get(source.canonical_url) or source.snippet


def _json_len(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def source_payload(
    sources: Sequence[ResearchSource], extracted: Mapping[str, str], max_chars: int,
) -> list[dict[str, str]]:
    """Build reducer evidence JSON; the first overflowing entry is trimmed (>=120 chars) or dropped."""
    payload: list[dict[str, str]] = []
    for index, source in enumerate(sources, start=1):
        excerpt = evidence_excerpt(source, extracted)
        entry = {
            "source_id": f"S{index}",
            "title": source.title,
            "published_date": source.published_date,
            "excerpt": excerpt,
        }
        if _json_len([*payload, entry]) <= max_chars:
            payload.append(entry)
            continue
        remaining = max_chars - _json_len([*payload, {**entry, "excerpt": ""}])
        if remaining >= 120:
            entry["excerpt"] = cap_text(excerpt, remaining)
            while (size := _json_len([*payload, entry])) > max_chars and len(entry["excerpt"]) > 120:
                entry["excerpt"] = cap_text(
                    entry["excerpt"], max(len(entry["excerpt"]) - (size - max_chars), 120),
                )
            if _json_len([*payload, entry]) <= max_chars:
                payload.append(entry)
        break
    return payload


def parse_reduction(text: str, known_ids: Iterable[str], max_chars: int) -> tuple[str, tuple[str, ...]]:
    """Accept a URL-free summary whose citations are all among the selected, known source IDs."""
    payload = parse_json_object_payload(text)
    if payload is None:
        return "", ()
    summary = cap_text(compact(str(payload.get("summary", ""))), max_chars)
    raw_ids = payload.get("source_ids")
    if not summary or _URL_RE.search(summary) or not isinstance(raw_ids, list):
        return "", ()
    known = {value.upper() for value in known_ids}
    selected = tuple(dict.fromkeys(
        value for value in (str(raw).strip().upper() for raw in raw_ids) if value in known
    ))
    cited = {match.group(1).upper() for match in _SOURCE_ID_RE.finditer(summary)}
    if not selected or not cited or not cited.issubset(selected):
        return "", ()
    return summary, selected


def select_sources(
    sources: tuple[ResearchSource, ...], selected_ids: Iterable[str],
) -> tuple[ResearchSource, ...]:
    """Ground selected `S<n>` IDs to sources; with no valid selection every source is kept."""
    wanted = {int(source_id[1:]) - 1 for source_id in selected_ids if source_id[1:].isdigit()}
    return tuple(s for i, s in enumerate(sources) if i in wanted) or sources


def render_evidence(
    query: str,
    all_sources: tuple[ResearchSource, ...],
    selected: tuple[ResearchSource, ...],
    extracted: Mapping[str, str],
    summary: str,
    max_chars: int,
) -> tuple[str, tuple[ResearchSource, ...]]:
    """Render cited evidence; drop the reduction summary if it crowds out selected sources."""
    included: tuple[ResearchSource, ...]
    content, included = "", ()
    for candidate_summary in dict.fromkeys((summary, "")):
        lines = [f"Deep research evidence for: {query}"]
        if candidate_summary:
            lines.extend(("Economy-model reduction:", candidate_summary))
        lines.append("Provenance evidence:")
        kept: list[ResearchSource] = []
        for source in selected:
            header = [f"[S{all_sources.index(source) + 1}] {source.title}", f"URL: {source.url}"]
            if source.published_date:
                header.append(f"Published: {source.published_date}")
            block_prefix = "\n".join((*header, "Excerpt: "))
            remaining = max_chars - len("\n\n".join(lines)) - 2 - len(block_prefix)
            if remaining < 80:
                break
            excerpt = evidence_excerpt(source, extracted)
            block = block_prefix + cap_text(excerpt, min(remaining, MAX_OUTCOME_SOURCE_EXCERPT_CHARS))
            if len("\n\n".join((*lines, block))) > max_chars:
                break
            lines.append(block)
            kept.append(source)
        content, included = "\n\n".join(lines), tuple(kept)
        if len(included) == len(selected):
            break
    return content, included


def canonical_url(value: str) -> str | None:
    try:
        parsed = urlsplit(value.strip())
        hostname = parsed.hostname.casefold() if parsed.hostname else ""
        port = parsed.port
    except (AttributeError, ValueError):
        return None
    scheme = parsed.scheme.casefold()
    if scheme not in {"http", "https"} or not hostname:
        return None
    if port is not None and (scheme, port) not in {("http", 80), ("https", 443)}:
        hostname = f"{hostname}:{port}"
    query = urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=True)), doseq=True)
    return urlunsplit((scheme, hostname, parsed.path.rstrip("/") or "/", query, ""))


def compact(value: str) -> str:
    return " ".join(value.split())


def cap_text(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    shortened = value[: max_chars - 3].rsplit(" ", 1)[0].rstrip()
    return f"{shortened or value[: max_chars - 3].rstrip()}..."
