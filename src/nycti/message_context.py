"""Fetch, permission-check and format bounded Discord context for one triggered message."""
from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Iterable
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar
from urllib.parse import urlparse

try:
    import discord
except ModuleNotFoundError:  # pragma: no cover - test environments may not install discord.py
    class _DiscordStub:
        class Message:  # type: ignore[empty-body]
            pass

        class NotFound(Exception):
            pass

        class Forbidden(Exception):
            pass

        class HTTPException(Exception):
            pass

        class abc:
            class Messageable:  # type: ignore[empty-body]
                pass

    discord = _DiscordStub()

from nycti.discord.channel_access import member_can_view_channel
from nycti.discord.invocation import strip_explicit_name_prefix
from nycti.formatting import extract_image_attachment_urls, parse_discord_message_links
from nycti.market_receipts import visible_report_context
from nycti.market_report_images import IMAGE_PREFIX
from nycti.text_attachments import collect_text_attachments
from nycti.timing import elapsed_ms

T = TypeVar("T")

DEFAULT_CONTEXT_LINE_TEXT_CHAR_LIMIT = 280
EXPANDED_CONTEXT_LINE_TEXT_CHAR_LIMIT = 560
DEFAULT_RECENT_CONTEXT_MAX_AGE = timedelta(hours=24)
_FETCH_ERRORS = (discord.NotFound, discord.Forbidden, discord.HTTPException)
_VISUAL_CALLBACK_RE = re.compile(
    r"\b(?:that|this|last|above|previous|the)\s+(?:image|photo|pic|picture|screenshot|chart|meme)\b", re.I,
)
_REPORT_SYMBOL_RE = re.compile(r"^- (?:[^\w\n]+ )?([A-Z^][A-Z0-9.^=/:-]{0,19}): ", re.MULTILINE)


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

    async def build_message_context(
        self,
        message: discord.Message,
        *,
        requester: object | None = None,
    ) -> tuple[list[str], list[str], list[str]]:
        lines, image_urls, image_lines, _members = await self.build_message_context_with_members(
            message, requester=requester,
        )
        return lines, image_urls, image_lines

    async def build_message_context_with_members(
        self,
        message: discord.Message,
        *,
        timing_metrics: dict[str, int] | None = None,
        requester: object | None = None,
    ) -> tuple[list[str], list[str], list[str], list[object]]:
        metrics = timing_metrics
        started_at = time.perf_counter()
        bot_id = _bot_user_id(self.bot)
        async with asyncio.TaskGroup() as group:
            # Recent history and the reply chain are independent Discord reads.
            history_task = group.create_task(_timed(self._fetch_context_messages(message.channel, before=message)))
            reply_task = group.create_task(_timed(self._collect_reply_chain_messages(message)))
            replies, reply_fetch_ms = await reply_task
            attachment_task = group.create_task(collect_text_attachments([message, *replies]))
            stage = time.perf_counter()
            reply_lines = _format_lines(
                ((f"reply depth {depth}", item) for depth, item in enumerate(replies, start=1)), bot_user_id=bot_id,
            )
            _record(metrics, "ctx_reply_ms", stage, offset_ms=reply_fetch_ms)

            stage = time.perf_counter()
            linked = await self._collect_linked_messages(
                message, reply_chain_messages=replies,
                requester=requester if requester is not None else message.author,
            )
            linked_lines = _format_lines(("linked message", item) for item in linked)
            _record(metrics, "ctx_links_ms", stage)

            history, history_fetch_ms = await history_task
            stage = time.perf_counter()
            anchors = await self._collect_anchor_context_messages(
                message, anchor_messages=[*replies, *linked], known_messages=history,
            )
            anchor_lines = _format_lines(("anchor context", item) for item in anchors)
            _record(metrics, "ctx_anchor_ms", stage)

        stage = time.perf_counter()
        recent = [item for item in history if is_within_recent_context_window(item, reference=message)]
        recent_lines = [
            format_message_line(item, bot_user_id=bot_id) for item in recent if message_has_visible_content(item)
        ]
        if message_has_visible_content(message):
            recent_lines.append(format_message_line(message))
        _record(metrics, "ctx_recent_ms", stage, offset_ms=history_fetch_ms)

        stage = time.perf_counter()
        context_lines = _select_context_lines(
            self.channel_context_limit, direct=reply_lines + linked_lines, anchor=anchor_lines, recent=recent_lines,
        )
        covered_report_ids: set[int] = set()
        receipts = await visible_report_context(
            self.bot, [*replies, *linked, *reversed(recent)], covered_message_ids=covered_report_ids,
        )
        # Receipts and attachment text ride on the last line so they never consume the message budget.
        for extra_lines in (receipts, attachment_task.result()):
            if extra_lines and context_lines:
                context_lines[-1] += "\n" + "\n".join(extra_lines)
            else:
                context_lines.extend(extra_lines)
        image_refs = dedupe_image_refs(
            self._collect_image_refs(
                message=message, history_messages=history, reply_chain_messages=replies,
                linked_messages=linked, anchor_context_messages=anchors, covered_report_ids=covered_report_ids,
            ),
            max_count=self.max_context_image_count,
        )
        image_lines = [f"- image {index}: {label}" for index, (label, _) in enumerate(image_refs, start=1)]
        members = collect_message_members([message, *history, *replies, *linked, *anchors])
        _record(metrics, "ctx_msg_format_ms", stage)
        _record(metrics, "ctx_discord_ms", started_at)
        return context_lines, [url for _, url in image_refs], image_lines, members

    def _collect_image_refs(
        self,
        *,
        message: discord.Message,
        history_messages: list[discord.Message],
        reply_chain_messages: list[discord.Message],
        linked_messages: list[discord.Message],
        anchor_context_messages: list[discord.Message],
        covered_report_ids: set[int] | None = None,
    ) -> list[tuple[str, str]]:
        sources: list[tuple[str, Any]] = [
            ("current message", message),
            *((f"reply depth {depth}", item) for depth, item in enumerate(reply_chain_messages, start=1)),
            *(("linked message", item) for item in linked_messages),
        ]
        # Only fall back to an unrelated message for an explicit visual callback.
        if _VISUAL_CALLBACK_RE.search(getattr(message, "content", "")):
            nearby = sorted(history_messages + anchor_context_messages, key=lambda item: item.id, reverse=True)
            sources.extend(("recent context", item) for item in nearby)
        bot_id = _bot_user_id(self.bot)
        refs: list[tuple[str, str]] = []
        for label, item in sources:
            if label == "recent context" and refs:
                break
            # A permission-checked receipt already carries our own chart's exact values; skip re-reading it.
            skip_urls: set[str] = set()
            if getattr(item, "id", None) in (covered_report_ids or set()) and _author_id(item) == bot_id:
                skip_urls = {attachment.url for attachment in getattr(item, "attachments", ())
                             if getattr(attachment, "filename", "").startswith(IMAGE_PREFIX)}
            refs.extend(
                ref for ref in image_refs_for_message(item, label=label, image_limit=self.max_context_image_count)
                if ref[1] not in skip_urls
            )
        return refs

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


def _select_context_lines(limit: int, *, direct: list[str], anchor: list[str], recent: list[str]) -> list[str]:
    """Pin reply/link lines and their neighbors, reserving one slot for the newest recent line."""
    direct, anchor, recent = dedupe_lines(direct), dedupe_lines(anchor), dedupe_lines(recent)
    pinned_budget = max(limit - (1 if recent else 0), 0)
    direct_budget = min(len(direct), pinned_budget - 1 if anchor and pinned_budget > 1 else pinned_budget)
    pinned = dedupe_lines(direct[:direct_budget] + anchor[: max(pinned_budget - direct_budget, 0)])
    remaining = limit - len(pinned)
    return dedupe_lines(pinned + (recent[-remaining:] if remaining > 0 else []))


def _format_lines(labeled: Iterable[tuple[str, Any]], *, bot_user_id: int | None = None) -> list[str]:
    return [
        format_message_line(item, prefix=label, include_timestamp=True, bot_user_id=bot_user_id)
        for label, item in labeled
        if message_has_visible_content(item)
    ]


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


def _author_id(message: object) -> object:
    return getattr(getattr(message, "author", None), "id", None)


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


def message_has_visible_content(message: discord.Message) -> bool:
    return bool(message.content.strip() or message.attachments or getattr(message, "embeds", []))


def format_message_line(
    message: discord.Message,
    *,
    prefix: str | None = None,
    include_timestamp: bool = False,
    content_char_limit: int = DEFAULT_CONTEXT_LINE_TEXT_CHAR_LIMIT,
    bot_user_id: int | None = None,
) -> str:
    content = expand_user_mentions(" ".join(message.content.split()), getattr(message, "mentions", []))
    if not content and message.attachments:
        content = f"[{len(message.attachments)} attachment(s)]"
    if embed_preview := _format_embed_preview(message):
        content = f"{content} [embed: {embed_preview}]" if content else f"[embed: {embed_preview}]"
    limit = max(content_char_limit, 16)
    if len(content) > limit:
        content = f"{content[: max(limit - 3, 1)]}..."
    created_at = message_created_at(message) if include_timestamp else None
    label = (f"[{prefix}] " if prefix else "") + (f"[{created_at:%Y-%m-%d %H:%M} UTC] " if created_at else "")
    scope = ""
    if (bot_user_id is not None and _author_id(message) == bot_user_id
            and message.content.startswith(("Quotes:", "Quotes ("))):
        # Preserve public rendered row identities when the prose preview is truncated.
        if symbols := _REPORT_SYMBOL_RE.findall(message.content):
            scope = " [visible report symbols: " + ", ".join(dict.fromkeys(symbols[:40])) + "]"
    return f"{label}{message.author.display_name}: {content}{scope}"


def expand_user_mentions(text: str, mentions: list[object] | tuple[object, ...]) -> str:
    for user in mentions:
        user_id = getattr(user, "id", None)
        if user_id is not None:
            text = re.sub(rf"<@!?{re.escape(str(user_id))}>", f"@{_mention_label(user)} (user_id={user_id})", text)
    return text


def _mention_label(user: object) -> str:
    for attribute in ("display_name", "global_name", "name"):
        if value := getattr(user, attribute, None):
            return str(value)
    return str(getattr(user, "id", "unknown"))


def dedupe_lines(lines: list[str]) -> list[str]:
    return list(dict.fromkeys(lines))


def image_refs_for_message(message: discord.Message, *, label: str, image_limit: int) -> list[tuple[str, str]]:
    return [
        (f"{label} from {message.author.display_name}", url)
        for url in extract_image_attachment_urls(message.attachments, limit=image_limit)
    ]


def dedupe_image_refs(image_refs: list[tuple[str, str]], *, max_count: int) -> list[tuple[str, str]]:
    deduped: dict[str, str] = {}
    for label, url in image_refs:
        if url and url not in deduped:
            deduped[url] = label
            if len(deduped) >= max_count:
                break
    return [(label, url) for url, label in deduped.items()]


def collect_message_members(messages: list[object]) -> list[object]:
    members: dict[int, object] = {}
    for message in messages:
        for member in [getattr(message, "author", None), *getattr(message, "mentions", [])]:
            user_id = getattr(member, "id", None)
            if isinstance(user_id, int):
                members.setdefault(user_id, member)
    return list(members.values())


async def fetch_older_context_lines(
    channel: discord.abc.Messageable,
    *,
    before: discord.Message,
    recent_limit: int,
    limit: int,
    content_char_limit: int = DEFAULT_CONTEXT_LINE_TEXT_CHAR_LIMIT,
) -> list[str]:
    if limit <= 0:
        return []
    history = [item async for item in channel.history(limit=limit + recent_limit, before=before, oldest_first=False)]
    history.reverse()
    if len(history) <= recent_limit:
        return []
    return [
        format_message_line(item, include_timestamp=True, content_char_limit=content_char_limit)
        for item in history[:-recent_limit][-limit:]
        if message_has_visible_content(item)
    ]


def is_within_recent_context_window(message: object, *, reference: object) -> bool:
    created_at, reference_created_at = message_created_at(message), message_created_at(reference)
    if created_at is None or reference_created_at is None:
        return True
    return created_at >= reference_created_at - DEFAULT_RECENT_CONTEXT_MAX_AGE


def message_created_at(message: object) -> datetime | None:
    created_at = getattr(message, "created_at", None)
    if not isinstance(created_at, datetime):
        return None
    return created_at.replace(tzinfo=timezone.utc) if created_at.tzinfo is None else created_at.astimezone(timezone.utc)


def _format_embed_preview(message: discord.Message, *, max_embeds: int = 2, max_chars: int = 180) -> str:
    previews = []
    for embed in list(getattr(message, "embeds", []) or [])[:max_embeds]:
        url = _embed_text(getattr(embed, "url", None))
        domain = urlparse(url).netloc.lower().removeprefix("www.") if url else ""
        header = " - ".join(part for part in (
            _embed_text(getattr(getattr(embed, "provider", None), "name", None)) or domain,
            _embed_text(getattr(getattr(embed, "author", None), "name", None)),
        ) if part)
        body = " — ".join(part for part in (
            _embed_text(getattr(embed, "title", None)), _embed_text(getattr(embed, "description", None)),
        ) if part)
        text = f"{header}: {body}" if header and body else body or header
        if text:
            previews.append(text[:117].rstrip() + "..." if len(text) > 120 else text)
    joined = " | ".join(previews)
    return joined[: max_chars - 3].rstrip() + "..." if len(joined) > max_chars else joined


def _embed_text(value: object) -> str:
    return "" if value is None else " ".join(str(value).split())
