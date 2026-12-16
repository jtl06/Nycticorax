from __future__ import annotations

from io import BytesIO
import logging

import discord

from nycti.diagnostics import one_line, text_block
from nycti.discord.rate_limits import DISCORD_OUTBOUND_CIRCUIT_BREAKER

LOGGER = logging.getLogger(__name__)
ERROR_DEBUG_MESSAGE_LIMIT = 1900
_DEBUG_METRIC_KEYS = (
    "active_chat_model",
    "chat_model",
    "exposed_tools",
    "tool_call_count",
    "chat_empty_turn_feature",
    "agent_final_status",
    "agent_final_failure_reason",
)


async def send_error_debug_message(
    bot: discord.Client,
    *,
    channel_id: int | None,
    content: str,
    attachment_text: str | None = None,
    attachment_filename: str = "nycti-debug-request.json",
) -> bool:
    if channel_id is None or DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
        return False
    try:
        channel = bot.get_channel(channel_id)
        if channel is None:
            channel = await bot.fetch_channel(channel_id)
        send = getattr(channel, "send", None)
        if send is None:
            LOGGER.warning("Error debug channel %s does not support send().", channel_id)
            return False
        if attachment_text is None:
            await send(content[:2000])
        else:
            file = discord.File(BytesIO(attachment_text.encode("utf-8")), filename=attachment_filename)
            await send(content[:2000], file=file)
        return True
    except (discord.Forbidden, discord.HTTPException, discord.NotFound) as exc:
        DISCORD_OUTBOUND_CIRCUIT_BREAKER.record_exception(exc)
        LOGGER.warning("Failed to send error debug message into channel %s.", channel_id, exc_info=True)
        return False


async def send_reply_diagnostics(
    bot: discord.Client, *, channel_id: int | None, message: discord.Message,
    metrics: dict[str, int | str] | None = None, exc: Exception | None = None,
) -> None:
    """Failures before generation and provider notices share one delivery boundary."""
    if channel_id is None:
        return

    async def notify(kind: str, detail: str, payload: str | None = None, label: str = "debug-request") -> None:
        content = format_error_debug_message(
            kind=kind, detail=detail, metrics=metrics, source_channel_id=message.channel.id,
            source_message_id=message.id, source_user_id=message.author.id, source_message_url=message.jump_url,
        )
        await send_error_debug_message(
            bot, channel_id=channel_id, content=content, attachment_text=payload,
            attachment_filename=f"nycti-{label}-{message.id}.json",
        )

    if exc is not None:
        await notify("reply_generation_failed", summarize_debug_exception(exc), _exception_request_json(exc), "failed-request")
    if not metrics:
        return
    if "provider_recovery_notice" in metrics:
        payload = str(metrics.get("provider_recovery_request_json", "") or "").strip() or None
        await notify("provider_recovery", str(metrics["provider_recovery_notice"]), payload, "provider-request")
    if reason := str(metrics.get("chat_final_failure_reason") or "").strip():
        detail = metrics.get("chat_final_failure_error") or metrics.get("chat_final_raw_output_kind") or reason
        await notify("finalization_fallback", str(detail))


def format_error_debug_message(
    *,
    kind: str,
    source_channel_id: int,
    source_message_id: int,
    source_user_id: int,
    source_message_url: str,
    detail: str,
    metrics: dict[str, int | str] | None = None,
) -> str:
    metrics = metrics or {}
    lines = [
        "nycti_error_debug",
        f"type: {one_line(kind, 300)}",
        f"source_channel_id: {source_channel_id}",
        f"source_message_id: {source_message_id}",
        f"source_user_id: {source_user_id}",
        f"source_message_url: {one_line(source_message_url, 300)}",
        f"detail: {one_line(detail, 700)}",
        *(f"{key}: {one_line(str(metrics[key]), 300)}" for key in _DEBUG_METRIC_KEYS if key in metrics),
    ]
    body = "\n".join(lines)
    if len(body) > ERROR_DEBUG_MESSAGE_LIMIT:
        body = body[: ERROR_DEBUG_MESSAGE_LIMIT - 3].rstrip() + "..."
    return text_block(body)


def summarize_debug_exception(exc: Exception) -> str:
    text = " ".join(str(exc).split()) or "(no exception message)"
    return f"{type(exc).__name__}: {text}"


def _exception_request_json(exc: BaseException | None) -> str | None:
    """Find the first captured provider request on the exception's cause/context chain."""
    seen: set[int] = set()
    while isinstance(exc, Exception) and id(exc) not in seen:
        seen.add(id(exc))
        request_json = getattr(exc, "nycti_request_json", None)
        if isinstance(request_json, str) and request_json.strip():
            return request_json
        exc = exc.__cause__ if isinstance(exc.__cause__, Exception) else exc.__context__
    return None
