"""One evidence pipeline: raw outcomes -> ledger -> model view, guidance, audit, sanitization, sources."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from nycti.llm.tool_calls import argument_digest
from nycti.chat.run_state import ToolOutcome, ToolStatus
from nycti.chat.tools.parsing import QuoteArguments
from nycti.chat.tools.schemas import (
    CREATE_REMINDER_TOOL_NAME,
    REPORT_RESPONSE_ISSUE_TOOL_NAME,
    SEND_CHANNEL_MESSAGE_TOOL_NAME,
)

# A composite result and one follow-up search can legitimately contribute
# roughly a dozen sources each. Keep enough room for both so evidence IDs
# already shown to the model remain valid when a later precise extract arrives.
DEFAULT_MAX_EVIDENCE_ITEMS = 24
DEFAULT_MAX_EXCERPT_CHARS = 360
DEFAULT_MAX_GUIDANCE_CHARS = 6000
NON_EVIDENCE_TOOL_NAMES = frozenset(
    {CREATE_REMINDER_TOOL_NAME, REPORT_RESPONSE_ISSUE_TOOL_NAME, SEND_CHANNEL_MESSAGE_TOOL_NAME}
)
PUBLIC_SOURCE_TOOL_NAMES = frozenset({"web", "deep_research", "url_extract"})
READ_EVIDENCE_TOOLS = frozenset({
    "web", "url_extract", "deep_research", "quote",
    "price_hist", "annual_perf", "yt_transcript",
})
_LINK_TOOLS = READ_EVIDENCE_TOOLS | {"img_search"}
MIN_REPEATED_BLOCK_CHARS = 256

_URL_RE = re.compile(r"https?://[^\s<>\])]+", re.IGNORECASE)
_EVIDENCE_CITATION_RE = re.compile(r"\[(E-[A-Z0-9]{1,64})\]", re.IGNORECASE)
_TRAILING_URL_PUNCTUATION = ".,;:!?\"'"
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)", re.IGNORECASE)
_EVIDENCE_LINK_RE = re.compile(r"[ \t]*\[E-[A-Z0-9]{1,64}\]\(https?://[^\s)]+\)", re.IGNORECASE)
_EVIDENCE_MARKER_RE = re.compile(r"[ \t]*\[E-[A-Z0-9]{1,64}\]", re.IGNORECASE)
_SOURCE_SECTION_RE = re.compile(
    r"(?im)^\s{0,3}(?:#{1,6}\s*)?[*_]{0,2}(?:sources?|references?)"
    r"[*_]{0,2}\s*:?\s*[*_]{0,2}(?:\s*(?:[-*]\s*)?"
    r"(?:\[[^\]\n]+\]\(https?://[^\s)]+\)|https?://\S+).*)?$"
)


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    evidence_id: str
    tool_name: str
    source: str
    excerpt: str
    source_count: int = 1

    @property
    def is_external(self) -> bool:
        return self.source.casefold().startswith(("https://", "http://"))


@dataclass(frozen=True, slots=True)
class CitationAudit:
    researched: bool
    cited_ids: tuple[str, ...]
    unknown_citation_ids: tuple[str, ...]
    unprovenanced_urls: tuple[str, ...]
    lacks_citations: bool

    @property
    def valid(self) -> bool:
        return not (self.unknown_citation_ids or self.unprovenanced_urls or self.lacks_citations)

    def sanitize(self, answer: str) -> str:
        """Replace links and citations the ledger cannot vouch for."""
        bad_urls = set(self.unprovenanced_urls)
        cleaned = _MARKDOWN_LINK_RE.sub(
            lambda match: f"{match.group(1)} (unverified link omitted)"
            if match.group(2) in bad_urls else match.group(0),
            answer,
        )
        for url in sorted(bad_urls, key=len, reverse=True):
            cleaned = cleaned.replace(url, "[unverified link omitted]")
        for evidence_id in self.unknown_citation_ids:
            cleaned = re.sub(
                rf"\[{re.escape(evidence_id)}\]", "[unsupported citation omitted]", cleaned, flags=re.IGNORECASE
            )
        return cleaned

    def repair_problems(self) -> str:
        labelled = (
            ("unknown evidence IDs", self.unknown_citation_ids),
            ("URLs absent from tool provenance", self.unprovenanced_urls),
        )
        problems = [f"{label}: {', '.join(values)}" for label, values in labelled if values]
        if self.lacks_citations:
            problems.append("researched claims have no evidence citation")
        return "; ".join(problems)


@dataclass(frozen=True, slots=True)
class QuoteCoverage:
    attempted: frozenset[str] = frozenset()
    complete: tuple[str, ...] = ()
    largest_batch: int = 0
    timestamped: int = 0
    valuations: int = 0

    @classmethod
    def from_outcomes(cls, outcomes: Sequence[ToolOutcome]) -> QuoteCoverage:
        attempted: set[str] = set()
        complete: dict[str, None] = {}
        largest = timestamped = valuations = 0
        for outcome in outcomes:
            if outcome.call.name != "quote":
                continue
            payload = QuoteArguments.parse(outcome.call.arguments)
            symbols = payload.symbols if payload else ()
            attempted.update(symbols)
            if outcome.result.status != ToolStatus.OK:
                continue
            metrics = outcome.result.metrics
            if metrics.get("stock_quote_status") == "ok":
                complete.update(dict.fromkeys(symbols))
            # Batches can overlap. Keep timestamp coverage tied to the batch it describes.
            count = int(metrics.get("stock_quote_success_symbol_count", 0))
            if count >= largest:
                largest = count
                timestamped = min(count, int(metrics.get("stock_quote_timestamp_count", 0)))
            valuations = max(valuations, int(metrics.get("stock_quote_valuation_symbol_count", 0)))
        return cls(frozenset(attempted), tuple(complete), largest, timestamped, valuations)


@dataclass(frozen=True, slots=True)
class EvidenceLedger:
    items: tuple[EvidenceItem, ...]
    quotes: QuoteCoverage = QuoteCoverage()

    @classmethod
    def from_outcomes(
        cls,
        outcomes: Sequence[ToolOutcome],
        *,
        max_items: int = DEFAULT_MAX_EVIDENCE_ITEMS,
        max_excerpt_chars: int = DEFAULT_MAX_EXCERPT_CHARS,
    ) -> EvidenceLedger:
        if max_items < 1:
            raise ValueError("max_items must be at least 1")
        if max_excerpt_chars < 40:
            raise ValueError("max_excerpt_chars must be at least 40")
        # Dict order is first discovery; replacing a key keeps its position.
        found: dict[str, EvidenceItem] = {}
        for outcome in outcomes:
            if (
                outcome.call.name in NON_EVIDENCE_TOOL_NAMES
                or outcome.result.status != ToolStatus.OK
                or not outcome.result.content.strip()
            ):
                continue
            sources = _outcome_sources(outcome)
            for source in sources:
                key = _source_key(source)
                # A result dedicated to one source usually carries a more useful excerpt than a
                # broad result containing many URLs; newer equal-specificity results refresh.
                if key not in found or len(sources) <= found[key].source_count:
                    found[key] = EvidenceItem(
                        evidence_id=_stable_evidence_id(key),
                        tool_name=outcome.call.name,
                        source=source,
                        excerpt=_excerpt_for_source(outcome.result.content, source, max_chars=max_excerpt_chars),
                        source_count=len(sources),
                    )
        ranked = sorted(found.values(), key=lambda item: item.source_count)
        return cls(items=tuple(ranked[:max_items]), quotes=QuoteCoverage.from_outcomes(outcomes))

    @property
    def evidence_ids(self) -> tuple[str, ...]:
        return tuple(item.evidence_id for item in self.items)

    @property
    def public_sources(self) -> tuple[str, ...]:
        """Only links from public research tools may appear in reply controls."""
        sources = dict.fromkeys(
            item.source for item in self.items
            if item.tool_name in PUBLIC_SOURCE_TOOL_NAMES
            and item.is_external and len(item.source) <= 350 and not re.search(r"[\s<>]", item.source)
        )
        return tuple(sources)[:5]

    @property
    def provenance_urls(self) -> tuple[str, ...]:
        return tuple(item.source for item in self.items if item.is_external)

    @property
    def researched(self) -> bool:
        return bool(self.provenance_urls)

    def render_model_guidance(
        self, *, max_chars: int = DEFAULT_MAX_GUIDANCE_CHARS, include_citations: bool = True,
    ) -> str:
        return self.guidance_with_tools(max_chars=max_chars, include_citations=include_citations)[0]

    def guidance_with_tools(
        self,
        *,
        max_chars: int = DEFAULT_MAX_GUIDANCE_CHARS,
        include_citations: bool = True,
    ) -> tuple[str, set[str]]:
        """Bounded guidance; an item is listed only when its whole `[E-…]` line fits."""
        if not self.items:
            return "No successful tool evidence is available. Do not invent sources or URLs.", set()
        if max_chars < 200:
            raise ValueError("max_chars must be at least 200")
        lines = (
            [
                "Evidence ledger: cite supporting IDs exactly as `[E-…]` for researched claims.",
                "Use only the URLs listed here; never invent or alter a source URL. If evidence is insufficient or conflicts, say so.",
            ]
            if include_citations
            else [
                "Evidence ledger for internal grounding only. Do not include evidence IDs, citations, or an automatic source list in the reply.",
                "Use only supported facts. Include a listed URL only when the user explicitly asked for a link; never invent or alter one.",
            ]
        )
        # Raw tool results retain the facts. Spend the bounded guidance space
        # on source/ID coverage rather than repeating long excerpts.
        prefixes = [f"- [{item.evidence_id}] tool={item.tool_name}; source={item.source}; excerpt="
                    for item in self.items]
        available = max_chars - len("\n".join(lines))
        remaining = available - sum(len(prefix) + 1 for prefix in prefixes)
        limit = max(remaining // len(self.items), 0)
        tools: set[str] = set()
        for prefix, item in zip(prefixes, self.items):
            excerpt = item.excerpt
            if len(excerpt) > limit:
                excerpt = excerpt[:max(limit - 3, 0)] + ("..." if limit >= 3 else "")
            line = prefix + excerpt
            available -= 1 + len(line)
            if available < 0:
                break
            lines.append(line)
            tools.add(item.tool_name)
        return "\n".join(lines), tools

    def render_source_list(
        self,
        citation_ids: Iterable[str] | None = None,
        *,
        include_tool_evidence: bool = False,
    ) -> str:
        selected = {value.upper() for value in citation_ids} if citation_ids is not None else None
        lines: list[str] = []
        for item in self.items:
            if selected is not None and item.evidence_id.upper() not in selected:
                continue
            if item.is_external:
                lines.append(f"- [{item.evidence_id}] [{_source_label(item.source)}]({item.source})")
            elif include_tool_evidence:
                lines.append(f"- [{item.evidence_id}] `{item.tool_name}` tool result")
        return "Sources:\n" + "\n".join(lines) if lines else ""

    def delivery_source_list(self, audit: CitationAudit, answer: str) -> str:
        """Canonical source list unless every cited external source is already in the answer."""
        selected_ids = audit.cited_ids or None
        external = [item.source for item in self.items
                    if item.is_external and (selected_ids is None or item.evidence_id in selected_ids)]
        if external and all(source in answer for source in external):
            return ""
        return self.render_source_list(
            selected_ids, include_tool_evidence=audit.researched and not self.researched
        )

    def audit_answer(self, answer: str, *, researched: bool | None = None) -> CitationAudit:
        known_ids = {item.evidence_id.upper() for item in self.items}
        mentioned_ids = tuple(dict.fromkeys(value.upper() for value in _EVIDENCE_CITATION_RE.findall(answer)))
        cited_ids = tuple(value for value in mentioned_ids if value in known_ids)
        known_url_keys = {_source_key(url) for url in self.provenance_urls}
        answer_urls = tuple(dict.fromkeys(_extract_urls(answer)))
        unprovenanced = tuple(url for url in answer_urls if _source_key(url) not in known_url_keys)
        cited_known_url = len(unprovenanced) < len(answer_urls)
        researched = self.researched if researched is None else researched
        return CitationAudit(
            researched=researched,
            cited_ids=cited_ids,
            unknown_citation_ids=tuple(value for value in mentioned_ids if value not in known_ids),
            unprovenanced_urls=unprovenanced,
            lacks_citations=researched and not (cited_ids or cited_known_url),
        )


build_evidence_ledger = EvidenceLedger.from_outcomes


def compact_tool_content(outcome: ToolOutcome, previous: Sequence[ToolOutcome]) -> str:
    """Lossless model-view deduplication of repeated read-evidence blocks."""
    content = outcome.model_content()
    if not _compactable(outcome):
        return content
    originals: dict[str, str] = {}
    for prior in filter(_compactable, previous):
        for block in prior.model_content().split("\n\n"):
            if len(block) >= MIN_REPEATED_BLOCK_CHARS:
                originals.setdefault(block, prior.call.id)
    compact: list[str] = []
    for block in content.split("\n\n"):
        source = originals.get(block)
        reference = f"[Exact repeated evidence: see tool call {source}.]" if source else ""
        compact.append(reference if reference and len(reference) < len(block) else block)
        if len(block) >= MIN_REPEATED_BLOCK_CHARS:
            originals.setdefault(block, outcome.call.id)
    return "\n\n".join(compact)


def strip_evidence_display(answer: str) -> str:
    """Remove source sections and evidence markers for internally grounded replies."""
    if section := _SOURCE_SECTION_RE.search(answer):
        answer = answer[: section.start()].rstrip()
    cleaned = _EVIDENCE_MARKER_RE.sub("", _EVIDENCE_LINK_RE.sub("", answer))
    cleaned = re.sub(r"[ \t]+([.,;:!?])", r"\1", cleaned)
    return re.sub(r" {2,}", " ", cleaned)


def _compactable(outcome: ToolOutcome) -> bool:
    return (outcome.result.status == ToolStatus.OK and outcome.call.name in READ_EVIDENCE_TOOLS
            and "```" not in outcome.result.content and "~~~" not in outcome.result.content)


def tool_provenance(tool_name: str, content: str, explicit: tuple[str, ...]) -> tuple[str, ...]:
    """Do not turn links from private recall, channel context or code output into citations."""
    if tool_name not in _LINK_TOOLS:
        return ()
    return explicit or tuple(dict.fromkeys(_extract_urls(content)))


def _outcome_sources(outcome: ToolOutcome) -> tuple[str, ...]:
    sources: dict[str, str] = {}
    for value in tool_provenance(outcome.call.name, "", outcome.result.provenance):
        cleaned = value.strip().rstrip(_TRAILING_URL_PUNCTUATION)
        normalized = _normalize_url(cleaned)
        if normalized is not None:
            sources.setdefault(normalized, cleaned)
    if sources:
        return tuple(sources.values())
    digest = argument_digest(outcome.call.arguments)[:10]
    return (f"tool:{outcome.call.name}:{digest}",)


def _stable_evidence_id(source_key: str) -> str:
    return "E-" + hashlib.sha256(source_key.encode()).hexdigest()[:10].upper()


def _source_key(source: str) -> str:
    return _normalize_url(source) or source.strip().casefold()


def _normalize_url(value: str) -> str | None:
    try:
        parsed = urlsplit(value.strip().rstrip(_TRAILING_URL_PUNCTUATION))
        scheme = parsed.scheme.casefold()
        if scheme not in {"http", "https"} or not parsed.hostname:
            return None
        hostname = parsed.hostname.casefold()
        port = parsed.port
    except (AttributeError, ValueError):
        return None
    if port is not None and (scheme, port) not in {("http", 80), ("https", 443)}:
        hostname = f"{hostname}:{port}"
    path = parsed.path.rstrip("/") or "/"
    query = urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=True)), doseq=True)
    return urlunsplit((scheme, hostname, path, query, ""))


def _extract_urls(text: str) -> tuple[str, ...]:
    cleaned = (match.group(0).rstrip(_TRAILING_URL_PUNCTUATION) for match in _URL_RE.finditer(text))
    return tuple(url for url in cleaned if _normalize_url(url) is not None)


def _excerpt_for_source(content: str, source: str, *, max_chars: int) -> str:
    key = _source_key(source)
    blocks = (block.strip() for block in content.split("\n\n") if block.strip())
    matching_block = next(
        (block for block in blocks
         if source in block or any(_source_key(url) == key for url in _extract_urls(block))),
        content,
    )
    compact = " ".join(matching_block.split())
    if len(compact) <= max_chars:
        return compact
    shortened = compact[: max_chars - 3].rsplit(" ", 1)[0].rstrip()
    return f"{shortened or compact[: max_chars - 3].rstrip()}..."


def _source_label(source: str) -> str:
    parsed = urlsplit(source)
    label = f"{parsed.hostname or source}{parsed.path.rstrip('/')}"
    return f"{label[:69].rstrip()}..." if len(label) > 72 else label
