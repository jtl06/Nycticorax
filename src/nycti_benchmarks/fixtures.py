"""Exact-argument replay and offline dispatch to the production tool handlers for benchmark conversations."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
import typing

from nycti.llm.payloads import parse_json_object_payload

from nycti.chat.tool_io import IsolatedUserData, RequestScope, ToolExecutionResult, ToolStatus
from nycti.chat.tool_runner import ToolRunner
from nycti.chat.tools.registry import TOOL_SPECS
from nycti.chat.tools.schemas import (
    ANNUAL_PERFORMANCE_TOOL_NAME, DEEP_RESEARCH_TOOL_NAME, EXTRACT_URL_TOOL_NAME,
    GET_CHANNEL_CONTEXT_TOOL_NAME, IMAGE_SEARCH_TOOL_NAME, MARKET_REPORT_TOOL_NAME, MEMORY_SEARCH_TOOL_NAME,
    PRICE_HISTORY_TOOL_NAME, PROFILE_UPDATE_TOOL_NAME, PYTHON_EXEC_TOOL_NAME, STOCK_QUOTE_TOOL_NAME, WEB_SEARCH_TOOL_NAME,
    WATCHLIST_TOOL_NAME, YOUTUBE_TRANSCRIPT_TOOL_NAME,
)
from nycti_benchmarks.contracts import LIVE_BENCHMARK_FIXTURE_NOW, LiveBenchmarkToolFixture
from nycti_benchmarks.fixture_tools import (
    FixtureLedger, frozen_calc, frozen_memory_search, frozen_runtime,
)

if typing.TYPE_CHECKING:
    from nycti.chat.tools.executor import ChatToolExecutor
    from nycti_benchmarks.discord_context import _SyntheticBot
    from nycti_benchmarks.mock_discord import MockGuild

# Production handlers fed by frozen provider data.
_PRODUCTION_TOOLS = frozenset({
    WEB_SEARCH_TOOL_NAME, EXTRACT_URL_TOOL_NAME, IMAGE_SEARCH_TOOL_NAME,
    YOUTUBE_TRANSCRIPT_TOOL_NAME, DEEP_RESEARCH_TOOL_NAME, STOCK_QUOTE_TOOL_NAME, PRICE_HISTORY_TOOL_NAME,
    ANNUAL_PERFORMANCE_TOOL_NAME, MARKET_REPORT_TOOL_NAME, GET_CHANNEL_CONTEXT_TOOL_NAME,
})
# Canned stand-ins where production needs the Python sandbox, or the memory store.
_CANNED_TOOLS: dict[str, Callable[..., ToolExecutionResult]] = {
    PYTHON_EXEC_TOOL_NAME: frozen_calc,
    MEMORY_SEARCH_TOOL_NAME: frozen_memory_search,
}
LIVE_BENCHMARK_FIXTURE_TOOL_NAMES = _PRODUCTION_TOOLS | frozenset(_CANNED_TOOLS)
# The dated release/preview pair only exists in the clocked Discord corpus.
MOCK_TOOL_NAMES = LIVE_BENCHMARK_FIXTURE_TOOL_NAMES | {WATCHLIST_TOOL_NAME, PROFILE_UPDATE_TOOL_NAME, "earnings_card"}


@dataclass(frozen=True, slots=True)
class FixtureHistory:
    bot: _SyntheticBot
    scope: RequestScope
    limit: int


class LiveBenchmarkFixtureExecutor:
    """Deterministic evidence providers around a real foreground LLM call."""

    def __init__(
        self, fixtures: Sequence[LiveBenchmarkToolFixture] = (), *, market_watchlist_symbols: Sequence[str] = (),
        history: FixtureHistory | None = None,
        guild: MockGuild | None = None, minute: int = 0,
    ) -> None:
        self.history = history
        self.guild = guild
        self.minute = minute
        self.market_watchlist_symbols = market_watchlist_symbols
        self._frozen = bool(fixtures)
        self._fixtures = list(fixtures)
        self.market_snapshots = tuple(f.market_snapshot for f in fixtures if f.market_snapshot is not None)
        self._snapshot_feed = bool(fixtures) and all(
            f.tool == MARKET_REPORT_TOOL_NAME and f.market_snapshot is not None for f in fixtures
        )

    def available_tool_names(self, scope: RequestScope) -> frozenset[str]:
        return MOCK_TOOL_NAMES if self.guild is not None else LIVE_BENCHMARK_FIXTURE_TOOL_NAMES

    async def execute(
        self, *, tool_name: str, arguments: str, scope: RequestScope,
    ) -> ToolExecutionResult:
        replay = self._replay(tool_name, arguments)
        if replay is not None:
            return replay
        spec = TOOL_SPECS.get(tool_name) if tool_name in self.available_tool_names(scope) else None
        if spec is None:
            return ToolExecutionResult(
                content=f"{tool_name} is unavailable in the live benchmark fixture.",
                status=ToolStatus.ERROR,
                metrics={"live_benchmark_unexpected_tool_count": 1},
            )
        now = LIVE_BENCHMARK_FIXTURE_NOW + timedelta(minutes=self.minute)
        scope = replace(scope, isolated=IsolatedUserData(tuple(self.market_watchlist_symbols)), as_of=now)
        ledger = FixtureLedger()  # Per call: concurrent tool calls must not share accounting.
        if self.guild is not None and tool_name in {
            WATCHLIST_TOOL_NAME, MEMORY_SEARCH_TOOL_NAME, MARKET_REPORT_TOOL_NAME, PROFILE_UPDATE_TOOL_NAME,
        }:
            # Only these handlers see the mock DB. Preserve the caller's write tracker for committed receipts.
            runtime = frozen_runtime(ledger, self.market_snapshots)
            runtime.database, runtime.memory_service = self.guild.db, self.guild.memory
            scope = replace(scope, guild_id=9_001, channel_id=9_002, isolated=None,
                            reply_report_symbols=self.history.scope.reply_report_symbols if self.history else ())
            result = await spec.invoke(typing.cast("ChatToolExecutor", runtime), arguments, scope)
        elif canned := _CANNED_TOOLS.get(tool_name):
            payload = spec.parse_arguments(arguments)
            if payload is None:
                return ToolExecutionResult(
                    f"Tool arguments were invalid for `{tool_name}`.", ToolStatus.ERROR,
                    {"live_benchmark_invalid_tool_arguments_count": 1}, retryable=True,
                )
            result = canned(payload, scope, ledger)
        else:
            runtime = frozen_runtime(ledger, self.market_snapshots, minute=self.minute if self.guild else None)
            if tool_name == GET_CHANNEL_CONTEXT_TOOL_NAME:
                if self.history is None:
                    return ToolExecutionResult("No earlier messages in the synthetic channel.", ToolStatus.EMPTY)
                # Only the history handler gets a Discord scope, constructed from the synthetic channel.
                runtime.bot = self.history.bot
                runtime.settings.channel_context_limit = self.history.limit
                scope = self.history.scope
            result = await spec.invoke(typing.cast("ChatToolExecutor", runtime), arguments, scope)
            if result.metrics.get("invalid_tool_arguments_count"):
                result.metrics["live_benchmark_invalid_tool_arguments_count"] = 1
        return ledger.annotate(result)

    def _replay(self, tool_name: str, arguments: str) -> ToolExecutionResult | None:
        if not self._frozen or (tool_name == MARKET_REPORT_TOOL_NAME and self.market_snapshots):
            return None
        # A report-only feed can serve research too. Explicit replays stay exact and single-use.
        if tool_name == STOCK_QUOTE_TOOL_NAME and self._snapshot_feed:
            return None
        parsed = parse_json_object_payload(arguments, strict=True)
        for index, fixture in enumerate(self._fixtures):
            if fixture.tool == tool_name and fixture.arguments == parsed:
                self._fixtures.pop(index)
                break
        else:
            return ToolExecutionResult(
                f"Frozen {tool_name} fixture did not match the requested arguments.", ToolStatus.ERROR,
                metrics={"live_benchmark_fixture_argument_mismatch_count": 1},
            )
        if fixture.market_snapshot is not None:
            return None  # Typed data: the production handler renders the consumed fixture.
        return ToolExecutionResult(
            content=fixture.content,
            status=fixture.status,
            metrics={"live_benchmark_replayed_tool_count": 1},
            provenance=fixture.provenance,
        )


def build_live_benchmark_fixture_tool_runner(
    fixtures: Sequence[LiveBenchmarkToolFixture] = (),
    *, market_watchlist_symbols: tuple[str, ...] = (), history: FixtureHistory | None = None,
    guild: MockGuild | None = None, minute: int = 0,
) -> ToolRunner:
    return ToolRunner(LiveBenchmarkFixtureExecutor(
        fixtures, market_watchlist_symbols=market_watchlist_symbols, history=history, guild=guild, minute=minute,
    ))
