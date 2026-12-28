from __future__ import annotations

from collections.abc import Collection
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    import discord

from nycti.agent import Agent
from nycti.chat.context import PreparedChatContext
from nycti.formatting import format_current_datetime_context
from nycti.chat.contracts import EvidenceMode
from nycti.chat.tool_io import IsolatedUserData, RequestScope
from nycti.replay import ReplayRequest, benchmark_actor_id
from nycti_benchmarks.contracts import (
    LIVE_BENCHMARK_FIXTURE_NOW,
    LiveBenchmarkCase,
    LiveBenchmarkDiscordMessage,
    LiveBenchmarkExecution,
    LiveBenchmarkManifest,
    LiveBenchmarkMode,
    LiveBenchmarkObserver,
    LiveBenchmarkSuiteResult,
)
from nycti_benchmarks.fixtures import (
    FixtureHistory, LIVE_BENCHMARK_FIXTURE_TOOL_NAMES, MOCK_TOOL_NAMES, build_live_benchmark_fixture_tool_runner,
)
from nycti_benchmarks.mock_discord import MockGuild, MockGuildRequest
from nycti_benchmarks.suite import load_live_benchmark_image_data_uri, run_live_benchmark_suite
from nycti.timing import elapsed_ms
from nycti.message_context import MessageContextCollector
from nycti.discord.reply_delivery import _render_reply
from nycti.market_report_images import IMAGE_PREFIX


@dataclass(frozen=True, slots=True)
class LiveBenchmarkMessageContext:
    context_lines: tuple[str, ...] = ()
    caller_history: tuple[str, ...] = ()
    image_attachment_urls: tuple[str, ...] = ()
    image_context_lines: tuple[str, ...] = ()
    timing_metrics: dict[str, int] | None = None
    history: FixtureHistory | None = None


def build_isolated_benchmark_context(
    *,
    now: datetime | None = None,
    personal_profile_block: str = "",
    memories_block: str = "",
    memory_snapshot_block: str = "",
    market_watchlist_block: str = "",
) -> PreparedChatContext:
    """Build evaluation context without consulting Discord or user storage."""
    return PreparedChatContext(
        current_datetime_text=format_current_datetime_context(
            now or datetime.now(timezone.utc),
            "UTC",
        ),
        memories_block=memories_block.strip() or "(none)",
        personal_profile_block=personal_profile_block.strip() or "(none)",
        channel_alias_block="(none configured)",
        member_alias_block="(none matched)",
        mentioned_user_memories_block="(none)",
        memory_snapshot_block=memory_snapshot_block.strip() or "(none)",
        memory_snapshot_source_count=(1 if memory_snapshot_block.strip() else 0),
        market_watchlist_block=market_watchlist_block.strip() or "(none)",
        market_watchlist_symbols=tuple(
            symbol.strip().upper()
            for symbol in market_watchlist_block.replace("\n", ",").split(",")
            if symbol.strip()
        ),
        memory_enabled=bool(
            personal_profile_block.strip()
            or memories_block.strip()
            or memory_snapshot_block.strip()
            or market_watchlist_block.strip()
        ),
        retrieved_memories=[],
        memory_retrieval_ms=0,
    )


async def run_agent_suite(
    agent: Agent, manifest: LiveBenchmarkManifest, *, mode: LiveBenchmarkMode | str,
    case_id: str | Collection[str] | None, repeats: int,
    on_attempt: LiveBenchmarkObserver | None = None, evidence_mode: EvidenceMode = EvidenceMode.CITED,
) -> LiveBenchmarkSuiteResult:
    """Discord and the CLI use the same capability check before paying for a turn."""
    def available(case: LiveBenchmarkCase) -> frozenset[str]:
        if case.mode == LiveBenchmarkMode.FIXTURES:
            return MOCK_TOOL_NAMES if case.scenario_minute is not None else LIVE_BENCHMARK_FIXTURE_TOOL_NAMES
        scope = RequestScope(user_id=benchmark_actor_id(case.discord.requester), isolated=IsolatedUserData())
        return agent.tools.available_tool_names(scope)

    async with AsyncExitStack() as stack:
        guilds: dict[tuple[str, int], MockGuild] = {}

        async def execute(case: LiveBenchmarkCase) -> LiveBenchmarkExecution:
            key = (case.scenario_id, case.scenario_repeat)
            if case.scenario_minute is not None and key not in guilds:
                guilds[key] = await stack.enter_async_context(MockGuild())
            return await execute_benchmark_case(agent, manifest, case, evidence_mode=evidence_mode, guild=guilds.get(key))

        return await run_live_benchmark_suite(
            execute_case=execute, manifest=manifest, mode=mode, case_id=case_id, repeats=repeats,
            on_attempt=on_attempt, available_tools=available,
        )


async def execute_benchmark_case(
    agent: Agent, manifest: LiveBenchmarkManifest, case: LiveBenchmarkCase, *, evidence_mode: EvidenceMode = EvidenceMode.CITED,
    guild: MockGuild | None = None,
) -> LiveBenchmarkExecution:
    case_started_at = time.perf_counter()
    fixture_now = (
        LIVE_BENCHMARK_FIXTURE_NOW + timedelta(minutes=case.scenario_minute or 0)
        if case.mode == LiveBenchmarkMode.FIXTURES
        else None
    )
    message_context = await build_live_benchmark_message_context(
        case,
        channel_context_limit=agent.settings.channel_context_limit,
        now=fixture_now or datetime.now(timezone.utc),
    )
    image_data_uri = load_live_benchmark_image_data_uri(manifest, case)
    image_attachment_urls = list(message_context.image_attachment_urls)
    image_context_lines = list(message_context.image_context_lines)
    if image_data_uri:
        image_attachment_urls.append(image_data_uri)
        image_context_lines.append(
            "- attached benchmark image: packaged vision fixture"
        )
    if guild is not None and fixture_now is not None:
        prepared = await guild.prepare(case, message_context.context_lines, fixture_now)
    else:
        prepared = build_isolated_benchmark_context(
            now=fixture_now, personal_profile_block=case.context.personal_profile,
            memories_block=case.context.memories, memory_snapshot_block=case.context.memory_snapshot,
            market_watchlist_block=case.context.market_watchlist,
        )
    runner = None
    if case.mode == LiveBenchmarkMode.FIXTURES:
        runner = build_live_benchmark_fixture_tool_runner(
            case.tool_fixtures, market_watchlist_symbols=prepared.market_watchlist_symbols, history=message_context.history,
            guild=guild, minute=case.scenario_minute or 0,
        )
    request = MockGuildRequest if guild else ReplayRequest
    reply = await agent.respond(request(
        prompt=case.prompt, actor=case.discord.requester, prepared=prepared, tools=runner,
        lines=message_context.context_lines, caller_history=message_context.caller_history,
        image_attachment_urls=tuple(image_attachment_urls),
        image_context_lines=tuple(image_context_lines), evidence_mode=evidence_mode, request_started_at=case_started_at,
    ))
    timings = message_context.timing_metrics or {}
    combined_metrics = {**timings, **(reply.metrics or {})}
    combined_metrics["benchmark_evidence_mode"] = evidence_mode.value
    if guild:
        symbols = await guild.watchlist(benchmark_actor_id(case.discord.requester))
        combined_metrics["mock_watchlist"] = ",".join(symbols)
    combined_metrics["context_fetch_ms"] = timings.get("ctx_discord_ms", 0)
    channel_content = None
    charts: tuple[bytes, ...] = ()
    if case.scenario_id and any(receipt.display == "image" for receipt in reply.reports):
        # Use the actual Discord delivery decision, including its text fallback.
        caption, images = await _render_reply(reply.answer, reply.receipts, can_attach=True)
        charts = tuple(image.data for image in images if image.filename.startswith(IMAGE_PREFIX))
        combined_metrics["benchmark_chart_count"] = len(charts)
        combined_metrics["benchmark_attachment_count"] = len(images)
        combined_metrics["benchmark_chart_caption_chars"] = len(caption.strip())
        if charts and len(reply.reports) == 1:
            combined_metrics["benchmark_chart_period"] = reply.reports[0].report.period
            combined_metrics["benchmark_chart_view"] = reply.reports[0].report.view
        channel_content = caption or f"[{len(images)} attachment(s)]"
    combined_metrics["end_to_end_ms"] = elapsed_ms(case_started_at)
    return LiveBenchmarkExecution(answer=reply.text, metrics=combined_metrics, channel_content=channel_content,
                                  chart_pngs=charts if guild else ())


async def build_live_benchmark_message_context(
    case: LiveBenchmarkCase,
    *,
    channel_context_limit: int,
    now: datetime,
) -> LiveBenchmarkMessageContext:
    """Run synthetic messages through the same collector used by Discord traffic."""
    if case.discord.is_empty:
        return LiveBenchmarkMessageContext(timing_metrics={})

    guild = SimpleNamespace(id=9_001)
    authors: dict[str, Any] = {}

    def author(name: str) -> Any:
        key = name.casefold()
        if key not in authors:
            author_id = benchmark_actor_id(name)
            authors[key] = SimpleNamespace(
                id=author_id,
                name=name,
                display_name=name,
                global_name=name,
            )
        return authors[key]

    channel = _SyntheticChannel(channel_id=9_002, guild=guild)
    recent = [
        _build_message(spec, message_id=1_000 + index, now=now, author=author(spec.author))
        for index, spec in enumerate(case.discord.recent_messages)
    ]
    reply_chain = [
        _build_message(spec, message_id=2_000 + index, now=now, author=author(spec.author))
        for index, spec in enumerate(case.discord.reply_chain)
    ]
    for index, message in enumerate(reply_chain[:-1]):
        referenced = reply_chain[index + 1]
        message.reference = SimpleNamespace(
            message_id=referenced.id,
            resolved=referenced,
            cached_message=referenced,
        )
    current_author = author(case.discord.requester)
    current = SimpleNamespace(
        id=9_999,
        content=case.prompt,
        attachments=[],
        embeds=[],
        mentions=[],
        author=current_author,
        created_at=now,
        edited_at=None,
        reference=None,
        guild=guild,
        channel=channel,
    )
    if reply_chain:
        current.reference = SimpleNamespace(
            message_id=reply_chain[0].id,
            resolved=reply_chain[0],
            cached_message=reply_chain[0],
        )

    channel.set_messages([*recent, *reply_chain, current])
    fake_bot = _SyntheticBot(channel=channel, user=author("Nycti"))
    from nycti.feedback import ResponseDiagnosticSnapshot
    from nycti.market_receipts import RECEIPTS_KEY
    for spec, item in zip([*case.discord.recent_messages, *case.discord.reply_chain], [*recent, *reply_chain]):
        if spec.report_receipts_json and item.author.id == fake_bot.user.id:
            snapshot = ResponseDiagnosticSnapshot(
                captured_at=datetime.now(timezone.utc), guild_id=guild.id, channel_id=channel.id,
                source_message_id=item.id, source_message_url="", source_user_id=current_author.id,
                prompt="", context_lines=(), image_context_lines=(), reply_text=item.content,
                metrics={RECEIPTS_KEY: spec.report_receipts_json},
            )
            fake_bot.diagnostics.record(snapshot, bot_message_ids=[item.id])
    # Only the adapter crosses from synthetic Discord objects to the real collector.
    collector = MessageContextCollector(bot=cast("discord.Client", fake_bot), channel_context_limit=channel_context_limit)
    timings: dict[str, int] = {}
    assembled = await collector.collect(cast("discord.Message", current), timing_metrics=timings)
    return LiveBenchmarkMessageContext(
        context_lines=tuple(assembled.lines),
        caller_history=assembled.caller_history,
        image_attachment_urls=tuple(assembled.image_urls),
        image_context_lines=tuple(assembled.image_lines),
        timing_metrics=timings,
        history=FixtureHistory(fake_bot, RequestScope(
            guild_id=guild.id, channel_id=channel.id, source_message_id=current.id, user_id=current_author.id,
            context_message_ids=assembled.message_ids, reply_report_symbols=assembled.reply_report_symbols,
        ), channel_context_limit),
    )


def _build_message(
    spec: LiveBenchmarkDiscordMessage,
    *,
    message_id: int,
    now: datetime,
    author: Any,
) -> Any:
    return SimpleNamespace(
        id=message_id,
        content=spec.content,
        attachments=[],
        embeds=[],
        mentions=[],
        author=author,
        created_at=now - timedelta(minutes=spec.minutes_ago),
        edited_at=None,
        reference=None,
        guild=None,
        channel=None,
    )


class _SyntheticChannel:
    def __init__(self, *, channel_id: int, guild: Any) -> None:
        self.id = channel_id
        self.guild = guild
        self._messages: list[Any] = []

    def set_messages(self, messages: list[Any]) -> None:
        self._messages = sorted(
            messages,
            key=lambda message: (message.created_at, message.id),
        )
        for message in self._messages:
            message.channel = self
            message.guild = self.guild

    async def history(
        self,
        *,
        limit: int,
        before: Any | None = None,
        after: Any | None = None,
        around: Any | None = None,
        oldest_first: bool,
    ):
        selected = list(self._messages)
        if around is not None:
            half = limit // 2
            selected = ([item for item in selected if item.id < around.id][-half:]
                        + [item for item in selected if item.id == around.id]
                        + [item for item in selected if item.id > around.id][:half])
        if before is not None:
            before_key = (before.created_at, before.id)
            selected = [
                item for item in selected if (item.created_at, item.id) < before_key
            ]
        if after is not None:
            after_key = (after.created_at, after.id)
            selected = [
                item for item in selected if (item.created_at, item.id) > after_key
            ]
        if not oldest_first:
            selected.reverse()
        for item in selected[:limit]:
            yield item

    async def fetch_message(self, message_id: int) -> Any:
        for message in self._messages:
            if message.id == message_id:
                return message
        raise LookupError(message_id)

    def permissions_for(self, _member: object) -> Any:
        return SimpleNamespace(view_channel=True, read_messages=True)


class _SyntheticBot:
    def __init__(self, *, channel: _SyntheticChannel, user: Any) -> None:
        from nycti.feedback import ResponseDiagnostics

        self.user = user
        self.diagnostics = ResponseDiagnostics()
        self._channel = channel
        self.cached_messages = list(channel._messages)

    def get_message(self, message_id: int) -> Any | None:
        return next(
            (message for message in self.cached_messages if message.id == message_id),
            None,
        )

    def get_channel(self, channel_id: int) -> _SyntheticChannel | None:
        return self._channel if channel_id == self._channel.id else None

    async def fetch_channel(self, channel_id: int) -> _SyntheticChannel | None:
        return self.get_channel(channel_id)
