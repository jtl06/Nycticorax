"""Caller-owned context and tool results. Handlers never need the mutable agent run."""
from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, StrEnum, auto
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from nycti.chat.action_confirmation import ActionProposal
    from nycti.llm.tool_calls import LLMToolCall
    from nycti.llm.types import LLMResult, LLMUsage, TextModel
    from nycti.market_models import MarketResult
    from nycti.market_reports import MarketReceipt
    from nycti.memory.undo import SettingsUndo
    from nycti.request_control import RequestUpdates


class Evidence(Enum):
    PRIVATE = auto()  # No URL harvesting or public buttons.
    NONE = auto()
    SOURCE = auto()
    PUBLIC = auto()
    IMAGE = auto()


class ToolStatus(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    ERROR = "error"


@dataclass(slots=True)
class ToolExecutionResult:
    content: str
    status: ToolStatus
    metrics: dict[str, int | str] = field(default_factory=dict)
    provenance: tuple[str, ...] = ()
    retryable: bool = False
    receipt: str | MarketReceipt = ""
    terminal: bool = False
    feedback_logged: bool = False
    proposal: ActionProposal | None = None
    fallback_reply: str = ""  # Optional user-facing copy; content is for the model only.
    market: dict[str, MarketResult] = field(default_factory=dict, repr=False)
    input_rejected: bool = False

    @classmethod
    def invalid_arguments(cls, detail: str) -> ToolExecutionResult:
        """Only for validation failures before any side effect or attempt to commit."""
        return cls(detail, ToolStatus.ERROR, {"invalid_tool_arguments_count": 1}, input_rejected=True)

    @property
    def direct_reply(self) -> str:
        return self.receipt if isinstance(self.receipt, str) else self.receipt.text


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    """Bind a handler's complete return value to the exact call that produced it."""
    call: LLMToolCall
    result: ToolExecutionResult
    latency_ms: int = 0
    evidence: Evidence = Evidence.PRIVATE

    def model_content(self) -> str:
        return self.result.content.strip() or f"{self.call.name} returned no usable result."


@dataclass(slots=True, repr=False)
class WriteReceipts:
    """Shared only with the caller of this request, including when delivery is interrupted."""
    latest: ToolExecutionResult | None = None
    undo: SettingsUndo | None = None

    @property
    def uncertain(self) -> bool:
        return self.latest is not None and self.latest.status == ToolStatus.ERROR

    async def commit(
        self, operation: Coroutine[Any, Any, None], receipt: ToolExecutionResult, *, unverified: str,
        undo: SettingsUndo | None = None,
    ) -> None:
        # A database worker may already be committing when /cancel arrives. Only
        # settle the in-flight commit; never shield a new edit or the whole batch.
        self.latest = ToolExecutionResult(unverified, ToolStatus.ERROR, receipt=unverified, terminal=True)
        self.undo = None
        task = asyncio.create_task(operation)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except Exception:
                pass  # Keep the conservative receipt if completion is ambiguous.
            else:
                self.latest = receipt
                self.undo = undo
            raise
        self.latest = receipt
        self.undo = undo

    def interrupted(self, notice: str) -> str:
        return f"{notice}\n{self.latest.direct_reply}" if self.latest else notice


@dataclass(frozen=True, slots=True, repr=False)
class IsolatedUserData:
    """Use only the supplied user data; never fill missing fields from persistent storage."""

    watchlist: tuple[str, ...] = ()


@dataclass(slots=True, repr=False)
class SearchRead:
    """Scoped to one request. Failed reads leave the lock available for a retry."""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    result: ToolExecutionResult | None = None
    hits: frozenset[tuple[str, ...]] = frozenset()


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestScope:
    """Trusted caller identity, separate from model arguments and permissions."""

    user_id: int
    guild_id: int | None = None
    channel_id: int | None = None
    source_message_id: int | None = None
    context_message_ids: frozenset[int] = frozenset()
    reply_report_symbols: tuple[str, ...] = ()
    isolated: IsolatedUserData | None = None
    as_of: datetime | None = None  # Trusted replay time; live tools use their actual observation time.
    profile_before: str | None = field(default=None, repr=False)
    writes: WriteReceipts = field(default_factory=WriteReceipts, repr=False, compare=False)
    updates: RequestUpdates | None = field(default=None, repr=False, compare=False)
    web_reads: dict[tuple, SearchRead] = field(default_factory=dict, repr=False, compare=False)
    # Actual provider excerpts only: never the model-supplied extract focus or search query.
    opened_pages: dict[str, tuple[str, str]] = field(default_factory=dict, repr=False, compare=False)
    # Nested calls must be accounted even if the outer tool is cancelled before returning a receipt.
    usage_records: list[LLMUsage] = field(default_factory=list, repr=False, compare=False)
    work_deadline: float | None = field(default=None, repr=False, compare=False)

    async def summarize(
        self, client: TextModel, model: str, *, feature: str, system: str, prompt: str,
    ) -> LLMResult | None:
        """Charge nested usage as soon as it returns. None means use the bounded raw evidence."""
        available = getattr(client, "is_model_available", None)
        if callable(available) and not available(model):
            return None
        result = await client.complete_chat(
            model=model, feature=feature, max_tokens=500, temperature=0.2,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        )
        self.usage_records.append(result.usage)
        return result
