from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace
from typing import Any

from nycti.bot_support import build_isolated_benchmark_context
from nycti.live_benchmarks import (
    LIVE_BENCHMARK_FIXTURE_NOW,
    LiveBenchmarkCase,
    LiveBenchmarkDiscordMessage,
    LiveBenchmarkExecution,
    LiveBenchmarkManifest,
    LiveBenchmarkMode,
    build_live_benchmark_fixture_tool_runner,
    load_live_benchmark_image_data_uri,
)
from nycti.timing import elapsed_ms
from nycti.message_context import MessageContextCollector
from nycti.live_benchmark_scenarios import benchmark_actor_id


@dataclass(frozen=True, slots=True)
class LiveBenchmarkMessageContext:
    context_lines: tuple[str, ...] = ()
    image_attachment_urls: tuple[str, ...] = ()
    image_context_lines: tuple[str, ...] = ()
    timing_metrics: dict[str, int] | None = None


async def execute_benchmark_case(bot: Any, manifest: LiveBenchmarkManifest, case: LiveBenchmarkCase) -> LiveBenchmarkExecution:
    case_started_at = time.perf_counter()
    fixture_now = (
        LIVE_BENCHMARK_FIXTURE_NOW
        if case.mode == LiveBenchmarkMode.FIXTURES
        else None
    )
    message_context = await build_live_benchmark_message_context(
        case,
        template_collector=getattr(bot, "_message_context_collector", None),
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
    reply, metrics = await bot._generate_reply(
        guild_id=None,
        channel_id=None,
        user_id=benchmark_actor_id(case.discord.requester),
        user_name=case.discord.requester,
        user_global_name=case.discord.requester,
        mentioned_user_ids=[],
        prompt=case.prompt,
        context_lines=[],
        image_attachment_urls=image_attachment_urls,
        image_context_lines=image_context_lines,
        source_message_id=None,
        request_started_at=time.perf_counter(),
        collect_latency_debug=True,
        include_memories=False,
        tool_runner=(
            build_live_benchmark_fixture_tool_runner(case.tool_fixtures, market_watchlist_symbols=tuple(
                s.strip() for s in case.context.market_watchlist.split(",") if s.strip()))
            if case.mode == LiveBenchmarkMode.FIXTURES
            else None
        ),
        isolated_benchmark=True,
        isolated_benchmark_now=fixture_now,
        isolated_benchmark_context=build_isolated_benchmark_context(
            now=fixture_now,
            personal_profile_block=case.context.personal_profile,
            memories_block=case.context.memories,
            memory_snapshot_block=case.context.memory_snapshot,
            market_watchlist_block=case.context.market_watchlist,
        ),
        isolated_benchmark_context_lines=list(message_context.context_lines),
    )
    timings = message_context.timing_metrics or {}
    combined_metrics = {**timings, **(metrics or {})}
    combined_metrics["context_fetch_ms"] = timings.get("ctx_discord_ms", 0)
    combined_metrics["end_to_end_ms"] = elapsed_ms(case_started_at)
    return LiveBenchmarkExecution(answer=reply, metrics=combined_metrics)


async def build_live_benchmark_message_context(
    case: LiveBenchmarkCase,
    *,
    template_collector: MessageContextCollector | None,
    now: datetime,
) -> LiveBenchmarkMessageContext:
    """Run synthetic messages through the same collector used by Discord traffic."""
    if case.discord.is_empty:
        return LiveBenchmarkMessageContext(timing_metrics={})
    if template_collector is None:
        raise ValueError(
            f"Benchmark case {case.case_id} requires a Discord context collector"
        )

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

    channel.set_messages([*recent, *reply_chain])
    fake_bot = _SyntheticBot(channel=channel)
    fake_bot.user = author("Nycti")
    from nycti.feedback import ResponseDiagnosticCache, ResponseDiagnosticSnapshot
    from nycti.market_receipts import RECEIPTS_KEY
    fake_bot._response_diagnostic_cache = ResponseDiagnosticCache()
    for spec, item in zip([*case.discord.recent_messages, *case.discord.reply_chain], [*recent, *reply_chain]):
        if spec.report_receipts_json and item.author.id == fake_bot.user.id:
            snapshot = ResponseDiagnosticSnapshot(
                captured_at=datetime.now(timezone.utc), guild_id=guild.id, channel_id=channel.id,
                source_message_id=item.id, source_message_url="", source_user_id=current_author.id,
                prompt="", context_lines=(), image_context_lines=(), reply_text=item.content,
                metrics={RECEIPTS_KEY: spec.report_receipts_json},
            )
            fake_bot._response_diagnostic_cache.record(snapshot, bot_message_ids=[item.id])
    collector = MessageContextCollector(
        bot=fake_bot,
        channel_context_limit=template_collector.channel_context_limit,
        max_reply_chain_depth=template_collector.max_reply_chain_depth,
        max_linked_message_count=template_collector.max_linked_message_count,
        max_context_image_count=template_collector.max_context_image_count,
        anchor_context_per_side=template_collector.anchor_context_per_side,
    )
    timings: dict[str, int] = {}
    context_lines, image_urls, image_context_lines, _members = (
        await collector.build_message_context_with_members(
            current,
            timing_metrics=timings,
        )
    )
    return LiveBenchmarkMessageContext(
        context_lines=tuple(context_lines),
        image_attachment_urls=tuple(image_urls),
        image_context_lines=tuple(image_context_lines),
        timing_metrics=timings,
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
    ):  # type: ignore[no-untyped-def]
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
    def __init__(self, *, channel: _SyntheticChannel) -> None:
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
