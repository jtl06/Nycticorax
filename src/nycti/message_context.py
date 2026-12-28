"""Fetch and permission-check bounded Discord context for one triggered message.

Deterministic formatting, budgeting and image selection live in `nycti.context_assembly`.
"""
from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar

import discord

from nycti.context_assembly import (
    DEFAULT_CONTEXT_LINE_TEXT_CHAR_LIMIT,
    AssembledContext,
    ContextAssemblyInput,
    assemble_context,
    author_id,
    expand_user_mentions,
    format_message_line,
    is_within_recent_context_window,
    message_created_at,
    message_has_visible_content,
)
from nycti.discord.channel_access import member_can_view_channel
from nycti.discord.invocation import strip_explicit_name_prefix
from nycti.formatting import parse_discord_message_links
from nycti.market_receipts import visible_report_context
from nycti.text_attachments import collect_text_attachments
from nycti.timing import elapsed_ms

T = TypeVar("T")

EXPANDED_CONTEXT_LINE_TEXT_CHAR_LIMIT = 560
_FETCH_ERRORS = (discord.NotFound, discord.Forbidden, discord.HTTPException)


class MessageContextCollector:
    """Assemble bounded, permission-checked Discord messages and images into prompt-ready context."""

    def __init__(
        self,
        *,
        bot: discord.Client,
        channel_context_limit: int,
        max_reply_chain_depth: int = 3,
        max_linked_message_count: int = 3,
        max_context_image_count: int = 3,
        anchor_context_per_side: int = 1,
    ) -> None:
        self.bot = bot
        self.channel_context_limit = channel_context_limit
        self.max_reply_chain_depth = max_reply_chain_depth
        self.max_linked_message_count = max_linked_message_count
        self.max_context_image_count = max_context_image_count
        self.anchor_context_per_side = anchor_context_per_side
        self._anchor_fetch_limit = asyncio.Semaphore(2)

    async def collect(
        self,
        message: discord.Message,
        *,
        timing_metrics: dict[str, int] | None = None,
        requester: object | None = None,
    ) -> AssembledContext:
        metrics = timing_metrics
        started_at = time.perf_counter()
        async with asyncio.TaskGroup() as group:
            # Recent history and the reply chain are independent Discord reads.
            history_task = group.create_task(_timed(self._fetch_context_messages(message.channel, before=message)))
            reply_task = group.create_task(_timed(self._collect_reply_chain_messages(message)))
            replies, reply_fetch_ms = await reply_task
            attachment_task = group.create_task(collect_text_attachments([message, *replies]))
            _record(metrics, "ctx_reply_ms", time.perf_counter(), offset_ms=reply_fetch_ms)

            stage = time.perf_counter()
            linked = await self._collect_linked_messages(
                message, reply_chain_messages=replies,
                requester=requester if requester is not None else message.author,
            )
            _record(metrics, "ctx_links_ms", stage)

            history, history_fetch_ms = await history_task
            stage = time.perf_counter()
            anchors = await self._collect_anchor_context_messages(
                message, anchor_messages=[*replies, *linked], known_messages=history,
            )
            _record(metrics, "ctx_anchor_ms", stage)

        stage = time.perf_counter()
        inputs = ContextAssemblyInput(
            message=message, history=history, replies=replies, linked=linked, anchors=anchors,
            bot_user_id=_bot_user_id(self.bot), line_limit=self.channel_context_limit,
            image_limit=self.max_context_image_count,
        )
        recent = inputs.recent
        _record(metrics, "ctx_recent_ms", stage, offset_ms=history_fetch_ms)

        stage = time.perf_counter()
        baskets: dict[int, tuple[str, ...]] = {}
        receipts = await visible_report_context(
            self.bot, [*replies, *linked, *reversed(recent)], report_baskets=baskets,
        )
        # Only a direct reply binds a copy. Links, ancestors and recent charts are read context only.
        symbols: tuple[str, ...] = ()
        reference = getattr(message, "reference", None)
        if replies and reference and getattr(message, "type", discord.MessageType.reply) == discord.MessageType.reply:
            target = replies[0]
            if _is_target(target, reference.message_id, message.channel, _guild_id(message)):
                symbols = baskets.get(target.id, ())
        assembled = assemble_context(
            inputs, report_receipts=receipts, attachment_lines=attachment_task.result(),
            covered_report_ids=set(baskets), reply_report_symbols=symbols,
            previous_prompt=_previous_prompt(inputs),
        )
        _record(metrics, "ctx_msg_format_ms", stage)
        _record(metrics, "ctx_discord_ms", started_at)
        return assembled

    async def _fetch_context_messages(
        self,
        channel: discord.abc.Messageable,
        *,
        before: discord.Message | None,
    ) -> list[discord.Message]:
        limit = self.channel_context_limit
        if limit <= 0:
            return []
        cached = sorted((
            item for item in self._cached_messages()
            if _in_channel(item, channel, _guild_id(channel, via_channel=False))
            and _precedes(item, before)
            and (before is None or is_within_recent_context_window(item, reference=before))
            and message_has_visible_content(item)
        ), key=_order_key)[-limit:]
        if len(cached) >= limit:
            return cached
        # Partial history before a read failure is still requester-visible channel context.
        history = await _read_history(channel, keep_partial=True, limit=limit, before=before, oldest_first=False)
        merged = {item.id: item for item in history}
        merged.update({item.id: item for item in cached})
        return sorted(merged.values(), key=_order_key)[-limit:]

    async def _collect_reply_chain_messages(self, message: discord.Message) -> list[discord.Message]:
        chain: list[discord.Message] = []
        current = message
        for _ in range(self.max_reply_chain_depth):
            referenced = await self._resolve_referenced_message(current)
            if referenced is None or any(item.id == referenced.id for item in chain):
                break
            chain.append(referenced)
            current = referenced
        return chain

    async def _resolve_referenced_message(self, message: discord.Message) -> discord.Message | None:
        reference = message.reference
        if reference is None or reference.message_id is None:
            return None
        guild_id = _guild_id(message, via_channel=False)
        for candidate in (getattr(reference, "resolved", None), getattr(reference, "cached_message", None)):
            if _is_target(candidate, reference.message_id, message.channel, guild_id):
                return candidate
        return await self._cached_or_fetched_message(reference.message_id, channel=message.channel, guild_id=guild_id)

    async def _collect_linked_messages(
        self,
        message: discord.Message,
        *,
        reply_chain_messages: list[discord.Message],
        requester: object,
    ) -> list[discord.Message]:
        linked: list[discord.Message] = []
        seen_ids = {message.id, *(item.id for item in reply_chain_messages)}
        guild = message.guild
        for source in [message, *reply_chain_messages]:
            for channel_id, message_id in parse_discord_message_links(source.content, guild_id=getattr(guild, "id", None)):
                resolved = await self._fetch_linked_message(
                    guild=guild, fallback_channel=message.channel, requester=requester,
                    channel_id=channel_id, message_id=message_id,
                )
                if resolved is None or resolved.id in seen_ids:
                    continue
                seen_ids.add(resolved.id)
                linked.append(resolved)
                if len(linked) >= self.max_linked_message_count:
                    return linked
        return linked

    async def _fetch_linked_message(
        self,
        *,
        guild: discord.Guild | None,
        fallback_channel: discord.abc.Messageable,
        requester: object,
        channel_id: int,
        message_id: int,
    ) -> discord.Message | None:
        channel: Any = fallback_channel if getattr(fallback_channel, "id", None) == channel_id else None
        if channel is None:
            channel = _lookup(self.bot, "get_channel", channel_id)
        if channel is None:
            channel = await _fetch_or_none(self.bot, "fetch_channel", channel_id)
        if channel is None:
            return None
        # Same-guild only, and the requester (not the bot) must be able to view the target.
        guild_id = getattr(guild, "id", None)
        if guild is not None and (guild_id is None or _guild_id(channel, via_channel=False) != guild_id):
            return None
        if not await member_can_view_channel(channel, requester):
            return None
        return await self._cached_or_fetched_message(message_id, channel=channel, guild_id=guild_id)

    async def _cached_or_fetched_message(
        self,
        message_id: int,
        *,
        channel: Any,
        guild_id: object,
    ) -> discord.Message | None:
        for candidate in (_lookup(self.bot, "get_message", message_id), *self._cached_messages()):
            if _is_target(candidate, message_id, channel, guild_id):
                return candidate
        return await _fetch_or_none(channel, "fetch_message", message_id)

    async def _collect_anchor_context_messages(
        self,
        message: discord.Message,
        *,
        anchor_messages: list[discord.Message],
        known_messages: list[discord.Message] | None = None,
    ) -> list[discord.Message]:
        per_side = self.anchor_context_per_side
        if per_side <= 0:
            return []
        anchors = list({anchor.id: anchor for anchor in anchor_messages}.values())
        pool = [*(known_messages or []), *self._cached_messages(), message]
        groups: dict[object, list[discord.Message]] = {}
        for anchor in anchors:
            channel = getattr(anchor, "channel", None) or message.channel
            groups.setdefault(getattr(channel, "id", None) or id(channel), []).append(anchor)
        neighbors: dict[int, list[discord.Message]] = {}

        def sides(anchor: discord.Message, messages: list[Any]) -> list[discord.Message]:
            ordered = sorted(messages, key=lambda item: item.id)
            return ([item for item in ordered if item.id < anchor.id][-per_side:]
                    + [item for item in ordered if item.id > anchor.id][:per_side])

        async def collect_channel(channel_anchors: list[discord.Message]) -> None:
            channel = getattr(channel_anchors[0], "channel", None) or message.channel
            available = {item.id: item for item in pool if _in_channel(item, channel, _guild_id(channel, via_channel=False))}
            for anchor in channel_anchors:
                found = sides(anchor, list(available.values()))
                if anchor.id not in available or len(found) < 2 * per_side:
                    source = getattr(anchor, "channel", None) or channel
                    window: list[Any] = []
                    if getattr(source, "history", None) is not None:
                        async with self._anchor_fetch_limit:
                            # One extra neighbor per side lets adjacent reply anchors share a window.
                            window = await _read_history(
                                source, keep_partial=False, limit=min(99, 2 * per_side + 3),
                                around=anchor, oldest_first=True,
                            )
                    source_guild_id = _guild_id(source, via_channel=False)
                    window = [item for item in window if _in_channel(item, source, source_guild_id)]
                    available.update({item.id: item for item in window})
                    # A failed read must not fall back to potentially inaccessible partial cache.
                    found = sides(anchor, window)
                neighbors[anchor.id] = found

        # Same-channel anchors run sequentially to reuse windows; channels fetch concurrently
        # under one shared two-request limit.
        async with asyncio.TaskGroup() as group:
            for channel_anchors in groups.values():
                group.create_task(collect_channel(channel_anchors))
        seen_ids = {message.id, *(anchor.id for anchor in anchors)}
        nearby: list[discord.Message] = []
        for anchor in anchors:
            for item in neighbors[anchor.id]:
                if _precedes(item, message) and item.id not in seen_ids:
                    seen_ids.add(item.id)
                    nearby.append(item)
        return nearby

    def _cached_messages(self) -> list[Any]:
        return list(getattr(self.bot, "cached_messages", ()) or ())


async def _timed(awaitable: Awaitable[T]) -> tuple[T, int]:
    started_at = time.perf_counter()
    result = await awaitable
    return result, elapsed_ms(started_at)


def _record(metrics: dict[str, int] | None, key: str, started_at: float, *, offset_ms: int = 0) -> None:
    if metrics is not None:
        metrics[key] = offset_ms + elapsed_ms(started_at)


async def _read_history(channel: Any, *, keep_partial: bool, **options: Any) -> list[Any]:
    items: list[Any] = []
    try:
        async for item in channel.history(**options):
            items.append(item)
    except (*_FETCH_ERRORS, TypeError):
        return items if keep_partial else []
    return items


def _lookup(owner: object, method: str, object_id: int) -> Any:
    getter = getattr(owner, method, None)
    return getter(object_id) if getter is not None else None


async def _fetch_or_none(owner: object, method: str, object_id: int) -> Any:
    fetch = getattr(owner, method, None)
    if fetch is None:
        return None
    try:
        return await fetch(object_id)
    except _FETCH_ERRORS:
        return None


def _bot_user_id(bot: object) -> int | None:
    return getattr(getattr(bot, "user", None), "id", None)


def _guild_id(source: object, *, via_channel: bool = True) -> Any:
    """Guild id of a message or channel, optionally falling back to a message's channel guild."""
    guild_id = getattr(getattr(source, "guild", None), "id", None)
    if guild_id is None and via_channel:
        guild_id = getattr(getattr(getattr(source, "channel", None), "guild", None), "id", None)
    return guild_id


def _in_channel(message: object, channel: object, guild_id: object) -> bool:
    actual = getattr(message, "channel", None)
    actual_id, expected_id = getattr(actual, "id", None), getattr(channel, "id", None)
    if actual_id is not None and expected_id is not None:
        same_channel = actual_id == expected_id
    else:
        same_channel = actual is channel
    message_guild_id = _guild_id(message)
    return same_channel and (guild_id is None or message_guild_id is None or guild_id == message_guild_id)


def _is_target(message: object, message_id: int, channel: object, guild_id: object) -> bool:
    return message is not None and getattr(message, "id", None) == message_id and _in_channel(
        message, channel, guild_id,
    )


def _precedes(message: object, before: object | None) -> bool:
    if before is None:
        return True
    message_id, before_id = getattr(message, "id", None), getattr(before, "id", None)
    if isinstance(message_id, int) and isinstance(before_id, int):
        return message_id < before_id
    message_time, before_time = message_created_at(message), message_created_at(before)
    return message_time is not None and before_time is not None and message_time < before_time


def _order_key(message: object) -> tuple[datetime, int]:
    message_id = getattr(message, "id", 0)
    created_at = message_created_at(message) or datetime.min.replace(tzinfo=timezone.utc)
    return created_at, message_id if isinstance(message_id, int) else 0


def _previous_prompt(inputs: ContextAssemblyInput) -> str:
    """Only a recent, uninterrupted caller -> Nycti -> same caller exchange."""
    if len(inputs.recent) < 2 or inputs.bot_user_id is None:
        return ""
    previous, answer = inputs.recent[-2:]
    current = inputs.message
    if (author_id(previous) is None or author_id(previous) != author_id(current)
            or author_id(answer) != inputs.bot_user_id or getattr(previous, "edited_at", None)):
        return ""
    for item, parent in ((current, answer), (answer, previous)):
        reference = getattr(item, "reference", None)
        if reference is not None and reference.message_id != parent.id:
            return ""
    start, end = message_created_at(previous), message_created_at(current)
    if not start or not end or not timedelta(0) <= end - start <= timedelta(minutes=5):
        return ""
    return clean_trigger_content(previous, bot_user_id=inputs.bot_user_id)


def clean_trigger_content(
    message: discord.Message,
    *,
    bot_user_id: int | None,
    invocation_name: str = "Nycti",
    strip_invocation_name: bool = True,
) -> str:
    content = message.content
    if bot_user_id is not None:
        content = re.sub(rf"<@!?{re.escape(str(bot_user_id))}>(?:\s*[,;:!?\-—]+)?", " ", content)
    if strip_invocation_name:
        content = strip_explicit_name_prefix(content, invocation_name=invocation_name)
    content = expand_user_mentions(" ".join(content.split()), getattr(message, "mentions", []))
    return " ".join(content.split())


async def fetch_older_context_lines(
    channel: discord.abc.Messageable,
    *,
    before: discord.Message,
    limit: int,
    seen_ids: frozenset[int] = frozenset(),
    content_char_limit: int = DEFAULT_CONTEXT_LINE_TEXT_CHAR_LIMIT,
    speaker: str = "",
    query: str = "",
) -> list[str]:
    """Read only the caller's channel. The recent prompt is not a contiguous history page."""
    if limit <= 0:
        return []
    focused = bool(speaker or query)
    query = " ".join(query.casefold().split())
    terms = set(re.findall(r"\w+", query))
    name = speaker.casefold().strip("<@!>")
    matches: list[tuple[int, discord.Message, str]] = []
    async for item in channel.history(limit=limit + len(seen_ids), before=before, oldest_first=False):
        if not message_has_visible_content(item):
            continue
        # A targeted lookup can recover words truncated in a recent preview.
        if item.id in seen_ids and not focused:
            continue
        if speaker and not any(name == str(value).casefold() for field in ("display_name", "global_name", "name", "id")
                               if (value := getattr(item.author, field, None)) is not None):
            continue
        focus = ""
        score = 0
        if query:
            text = " ".join(item.content.split()).casefold()
            hits = terms.intersection(re.findall(r"\w+", text))
            score = len(hits) + int(query in text)
            if not score:
                continue
            focus = query if query in text else max(hits, key=lambda word: (len(word), word))
        matches.append((score, item, focus))
        if len(matches) == (10 if speaker and not query else limit):
            break
    # Highest overlap first, breaking ties by recency; present the result chronologically.
    indices = range(len(matches))
    chosen = sorted(indices, key=lambda i: -matches[i][0])[:10] if focused else indices
    return [
        format_message_line(item, include_timestamp=True, content_char_limit=content_char_limit, focus=focus)
        for _, item, focus in (matches[i] for i in sorted(chosen, reverse=True))
    ]
