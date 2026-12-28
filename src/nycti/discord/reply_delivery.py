from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from io import BytesIO
import logging
import re
from typing import TypedDict, TypeVar

import discord

from nycti.discord.progress import DiscordResponseProgress
from nycti.discord.rate_limits import DISCORD_OUTBOUND_CIRCUIT_BREAKER, try_discord_request
from nycti.formatting import (
    normalize_discord_math,
    normalize_discord_tables,
    split_message_chunks,
)
from nycti.table_images import TableImage, extract_markdown_tables_as_images
from nycti.market_reports import MarketReceipt
from nycti.market_report_images import render_receipt_images
from nycti.chat.contracts import render_reply_text


LOGGER = logging.getLogger(__name__)
DISCORD_USER_MENTION_RE = re.compile(r"<@!?(\d+)>")
T = TypeVar("T")


class _ViewKwargs(TypedDict, total=False):
    view: discord.ui.View


class _AttachmentKwargs(TypedDict, total=False):
    attachments: list[discord.File]


@dataclass(frozen=True, slots=True)
class DiscordReplyDelivery:
    messages: tuple[discord.Message, ...]
    complete: bool


async def _replace_progress(
    progress: DiscordResponseProgress | None, request: Callable[[], Awaitable[T]],
) -> T | None:
    try:
        completed, result = await DISCORD_OUTBOUND_CIRCUIT_BREAKER.request(request)
    except discord.HTTPException:
        return None  # A fresh reply may still succeed after a failed edit or delete.
    if completed and progress is not None:
        progress.mark_resolved()
    return result


async def _render_reply(
    text: str, receipts: tuple[str | MarketReceipt, ...], *, can_attach: bool,
) -> tuple[str, list[TableImage]]:
    images = []
    if can_attach and any(isinstance(item, MarketReceipt) and item.display == "image" for item in receipts):
        try:
            market = await asyncio.to_thread(render_receipt_images, text, receipts)
            text, images = market.text, market.images
            receipts = ()
        except Exception:
            LOGGER.warning("Watchlist image rendering failed; retaining text report.", exc_info=True)
    text = normalize_discord_math(render_reply_text(text, receipts))
    if "|" in text and can_attach:
        try:
            tables = await asyncio.to_thread(extract_markdown_tables_as_images, text)
            if tables.images:
                return tables.text or text, [*images, *tables.images]
        except Exception:
            LOGGER.warning("Table image rendering failed; retaining text table.", exc_info=True)
    return normalize_discord_tables(text), images


def _files(images: list[TableImage]) -> list[discord.File]:
    # A failed edit can consume or close its files before the fallback send.
    return [discord.File(BytesIO(image.data), filename=image.filename) for image in images]


async def send_private_report(interaction: discord.Interaction, receipt: MarketReceipt) -> None:
    """Never attach a clicker's personal basket to the message they clicked."""
    can_attach = getattr(getattr(interaction, "app_permissions", None), "attach_files", True)
    text, images = await _render_reply("", (receipt,), can_attach=can_attach)
    if images:
        try:
            await try_discord_request(lambda: interaction.followup.send(
                files=_files(images), ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            ))
            return
        except discord.Forbidden:
            text = receipt.text
    await send_interaction_reply_chunks(interaction, text, ephemeral=True)


async def send_message_reply_chunks(
    bot: object,
    message: discord.Message,
    text: str,
    *,
    progress_message: discord.Message | None = None,
    progress: DiscordResponseProgress | None = None,
    receipts: tuple[str | MarketReceipt, ...] = (),
    view: discord.ui.View | None = None,
) -> DiscordReplyDelivery:
    if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
        LOGGER.warning(
            "Skipping final Discord reply because the outbound rate-limit cooldown is active."
        )
        return DiscordReplyDelivery((), complete=False)
    guild_member = getattr(getattr(message, "guild", None), "me", None)
    permissions_for = getattr(message.channel, "permissions_for", None)
    can_attach = not (guild_member is not None and callable(permissions_for)
                      and not permissions_for(guild_member).attach_files)
    text, images = await _render_reply(text, receipts, can_attach=can_attach)
    chunks = split_message_chunks(text)
    bot_user_id = getattr(getattr(bot, "user", None), "id", None)
    user_mention_ids = {
        int(match.group(1))
        for match in DISCORD_USER_MENTION_RE.finditer(text)
        if int(match.group(1)) != bot_user_id
    }
    allowed_mentions = (
        discord.AllowedMentions(
            everyone=False,
            roles=False,
            users=[discord.Object(id=user_id) for user_id in sorted(user_mention_ids)],
            replied_user=False,
        )
        if user_mention_ids
        else discord.AllowedMentions.none()
    )

    controls: _ViewKwargs = {"view": view} if view is not None else {}
    first = (chunks[0] if chunks else text) or None
    sent_messages: list[discord.Message] = []
    if progress_message is not None:
        # Fresh replies are required for user pings; edits never notify mentioned users.
        if user_mention_ids:
            await _replace_progress(progress, progress_message.delete)
        else:
            attachments: _AttachmentKwargs = {"attachments": _files(images)} if images else {}
            edit = partial(progress_message.edit, content=first, allowed_mentions=allowed_mentions, **attachments, **controls)
            edited = await _replace_progress(progress, edit)
            if edited is not None:
                sent_messages.append(edited)
    if not sent_messages:
        _, sent = await DISCORD_OUTBOUND_CIRCUIT_BREAKER.request(lambda: message.reply(
            first, mention_author=False, files=_files(images), allowed_mentions=allowed_mentions, **controls,
        ))
        if sent is None:
            return DiscordReplyDelivery((), complete=False)
        sent_messages.append(sent)
    for chunk in chunks[1:]:
        _, sent = await DISCORD_OUTBOUND_CIRCUIT_BREAKER.request(lambda: message.channel.send(chunk, allowed_mentions=allowed_mentions))
        if sent is None:
            return DiscordReplyDelivery(tuple(sent_messages), complete=False)
        sent_messages.append(sent)
    return DiscordReplyDelivery(tuple(sent_messages), complete=True)


async def send_interaction_reply_chunks(
    interaction: discord.Interaction,
    text: str,
    *,
    ephemeral: bool = False,
) -> None:
    allowed_mentions = discord.AllowedMentions.none()
    # An empty split still sends the raw text once, matching the previous behavior.
    for chunk in split_message_chunks(text) or [text]:
        if not await try_discord_request(
            lambda: interaction.followup.send(chunk, ephemeral=ephemeral, allowed_mentions=allowed_mentions),
            circuit_breaker=DISCORD_OUTBOUND_CIRCUIT_BREAKER,
        ):
            return


async def edit_progress_or_reply(
    source_message: discord.Message,
    progress_message: discord.Message | None,
    content: str,
    *,
    progress: DiscordResponseProgress | None = None,
    view: discord.ui.View | None = None,
) -> discord.Message | None:
    controls: _ViewKwargs = {"view": view} if view is not None else {}
    if progress_message is not None:
        edited = await _replace_progress(progress, partial(progress_message.edit, content=content, **controls))
        if edited is not None:
            return edited
    _, sent = await DISCORD_OUTBOUND_CIRCUIT_BREAKER.request(
        lambda: source_message.reply(content, mention_author=False, **controls))
    return sent
