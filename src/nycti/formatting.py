from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import json
import re
from typing import TYPE_CHECKING, Any, Iterable, Mapping
from zoneinfo import ZoneInfo

from nycti.timing import CONTEXT_PROFILE_TIMING_PARTS
from nycti.markdown_tables import replace_tables, table_rows

if TYPE_CHECKING:
    from nycti.db.models import ChannelAlias, Memory, Reminder

NO_IMAGE_ANALYSIS = "(no image analysis)"
IMAGE_ANALYSIS_UNAVAILABLE = "(image analysis unavailable)"
DISCORD_MESSAGE_LINK_RE = re.compile(
    r"https?://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/channels/([^/\s]+)/(\d+)/(\d+)",
    flags=re.IGNORECASE,
)
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
LATENCY_DEBUG_KEYS = (
    "chat_model",
    "vision_model",
    "active_chat_model",
    "memory_model",
    "deep_research_status",
    "deep_research_model",
    "deep_research_query_count",
    "deep_research_successful_query_count",
    "deep_research_source_count",
    "deep_research_search_failure_count",
    "deep_research_extract_count",
    "deep_research_extract_failure_count",
    "deep_research_snippet_fallback_count",
    "deep_research_model_call_count",
    "deep_research_model_failure_count",
    "deep_research_used_fallback",
    "deep_research_total_tokens",
    "deep_research_llm_ms",
    "deep_research_ms",
    "chat_prompt_tokens",
    "chat_completion_tokens",
    "chat_total_tokens",
    "end_to_end_ms",
    "context_fetch_ms",
    *CONTEXT_PROFILE_TIMING_PARTS,
    "channel_context_mode",
    "channel_context_multiplier",
    "channel_context_status",
    "channel_context_fetch_count",
    "channel_context_fetch_ms",
    "channel_context_summary_tokens",
    "memory_retrieval_ms",
    "procedure_memory_count",
    "procedure_memory_ids",
    "procedure_memory_chars",
    "procedure_learning_queued",
    "image_attachment_count",
    "vision_summary_ms",
    "exposed_tool_count",
    "exposed_tools",
    "provider_recovery_notice",
    "provider_attempt_count",
    "provider_request_ms",
    "provider_parse_ms",
    "tool_call_count",
    "tool_execution_wall_ms",
    "market_data_provider",
    "stock_quote_symbols",
    "stock_quote_symbol_count",
    "stock_quote_status",
    "stock_quote_error",
    "stock_quote_count",
    "stock_quote_ms",
    "price_history_symbol",
    "price_history_interval",
    "price_history_status",
    "price_history_error",
    "price_history_count",
    "price_history_ms",
    "web_search_query_count",
    "web_search_topic",
    "web_search_time_range",
    "web_search_ms",
    "image_search_query_count",
    "image_search_ms",
    "url_extract_count",
    "url_extract_ms",
    "reminder_create_count",
    "reminder_create_ms",
    "channel_send_count",
    "channel_send_ms",
    "python_exec_count",
    "python_exec_status",
    "python_exec_ms",
    "chat_length_finish_count",
    "chat_continuation_count",
    "duplicate_tool_call_count",
    "unauthorized_tool_call_count",
    "chat_empty_turn_count",
    "chat_empty_turn_feature",
    "chat_empty_final_count",
    "chat_final_failure_count",
    "chat_final_failure_reason",
    "chat_final_failure_error",
    "chat_final_raw_output_kind",
    "chat_llm_ms",
    "chat_usage_write_ms",
    "chat_commit_ms",
    "reply_generation_ms",
    "agent_run_id",
    "agent_model_turn_count",
    "agent_tool_call_count",
    "agent_correction_count",
    "agent_correction_categories",
    "agent_continuation_count",
    "agent_stop_reason",
    "agent_final_status",
    "agent_successful_tool_sequence",
    "agent_final_failure_reason",
    "agent_trace",
)


def format_ping_message(latency_seconds: float) -> str:
    return f"Pong! `{round(max(latency_seconds, 0.0) * 1000)} ms`"


def extract_image_attachment_urls(attachments: Iterable[object], *, limit: int = 3) -> list[str]:
    urls: list[str] = []
    for attachment in attachments:
        content_type = str(getattr(attachment, "content_type", "") or "").lower()
        filename = str(getattr(attachment, "filename", "") or "").lower()
        url = str(getattr(attachment, "url", "") or "").strip()
        if url and (content_type.startswith("image/") or filename.endswith(IMAGE_EXTENSIONS)):
            urls.append(url)
            if len(urls) >= limit:
                break
    return urls


def _clean_urls(image_urls: Iterable[str]) -> list[str]:
    return [url.strip() for url in image_urls if url and url.strip()]


def build_multimodal_user_content(prompt_text: str, image_urls: Iterable[str]) -> str | list[dict[str, object]]:
    normalized_prompt = prompt_text.strip()
    normalized_urls = _clean_urls(image_urls)
    if not normalized_urls:
        return normalized_prompt
    content: list[dict[str, object]] = [{"type": "text", "text": normalized_prompt}]
    content.extend({"type": "image_url", "image_url": {"url": url}} for url in normalized_urls)
    return content


def should_include_images_in_chat_request(
    image_urls: Iterable[str],
    *,
    vision_model: str | None,
    vision_context_block: str,
    chat_model: str | None = None,
) -> bool:
    if not _clean_urls(image_urls):
        return False
    # A separately configured vision model owns image decoding. Keep the main
    # agent and any text-only provider fallback on the bounded text result.
    return not vision_model or bool(chat_model and chat_model.strip().casefold() == vision_model.strip().casefold())


def model_requires_data_uri_image_input(model: str | None) -> bool:
    return str(model or "").strip().casefold().startswith("https://clarifai.com/gcp/generate/models/gemini")


def _code_block(body: str) -> str:
    return "```text\n" + body + "\n```"


def format_latency_debug_block(metrics: Mapping[str, int | str]) -> str:
    lines = ["latency_debug_ms", *(f"{key}: {metrics[key]}" for key in LATENCY_DEBUG_KEYS if key in metrics)]
    chat_llm_ms = int(metrics.get("chat_llm_ms", 0))
    chat_completion_tokens = int(metrics.get("chat_completion_tokens", 0))
    if chat_llm_ms > 0 and chat_completion_tokens > 0:
        lines.append(f"chat_tokens_per_s: {round(chat_completion_tokens / (chat_llm_ms / 1000), 1)}")
    lines.append("memory_extraction: background")
    raw_tool_trace = str(metrics.get("raw_tool_trace", "")).strip()
    if raw_tool_trace:
        lines.extend(("", "raw_tool_trace", raw_tool_trace))
    return _code_block("\n".join(lines))


def format_memory_debug_block(
    *,
    memory_enabled: bool,
    memory_retrieval_ms: int,
    embedding_model: str | None,
    embedding_api_key_mode: str,
    embedding_base_url_mode: str,
    memories: Iterable[Memory],
) -> str:
    rendered = []
    for memory in memories:
        kind = getattr(memory, "memory_kind", "fact") or "fact"
        status = getattr(memory, "status", "active") or "active"
        predicate = getattr(memory, "predicate", None)
        key_suffix = f" key={predicate}" if predicate else ""
        rendered.append(f"- [{kind}/{status}/{memory.category}{key_suffix}] {memory.summary}")
    lines = [
        "memory_debug",
        f"memory_enabled: {'yes' if memory_enabled else 'no'}",
        f"memory_retrieval_ms: {memory_retrieval_ms}",
        f"embedding_model: {embedding_model or '(none)'}",
        f"embedding_api_key: {embedding_api_key_mode}",
        f"embedding_base_url: {embedding_base_url_mode}",
        f"retrieved_memory_count: {len(rendered)}",
    ]
    if rendered:
        lines.extend(("", "retrieved_memories", *rendered))
    lines.extend(("", "memory_extraction: background"))
    return _code_block("\n".join(lines))


def extract_think_content(text: str) -> list[str]:
    blocks = re.findall(r"<think>(.*?)</think>", text, flags=re.IGNORECASE | re.DOTALL)
    return [block.strip() for block in blocks if block.strip()]


def format_thinking_block(reasoning_parts: list[str]) -> str:
    if not reasoning_parts:
        return ""
    combined = "\n\n".join(reasoning_parts)
    quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in combined.splitlines())
    return f"-# reasoning\n{quoted}"


def append_debug_block(reply_text: str, debug_block: str, limit: int | None = 1900) -> str:
    suffix = "\n\n" + debug_block
    if limit is None or len(reply_text) + len(suffix) <= limit:
        return reply_text + suffix
    trim_target = max(0, limit - len(suffix))
    if trim_target <= 3:
        return debug_block[:limit]
    return f"{reply_text[: trim_target - 3].rstrip()}...{suffix}"


def _pack_chunks(parts: Iterable[str], separator: str, limit: int, split_oversized: Callable[[str], list[str]]) -> list[str]:
    """Greedily join parts up to ``limit``; an oversized part is split and its tail keeps packing."""
    chunks: list[str] = []
    current = ""
    for part in parts:
        candidate = f"{current}{separator}{part}" if current else part
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        pieces = [part] if len(part) <= limit else split_oversized(part)
        chunks.extend(pieces[:-1])
        current = pieces[-1]
    if current:
        chunks.append(current)
    return chunks


def split_message_chunks(text: str, limit: int = 1900) -> list[str]:
    cleaned = text.strip()
    if not cleaned:
        return [""]

    def hard_slices(line: str) -> list[str]:
        return [line[start:start + limit] for start in range(0, len(line), limit)]

    def split_lines(block: str) -> list[str]:
        return _pack_chunks(block.splitlines(), "\n", limit, hard_slices)

    blocks = (block.strip() for block in cleaned.split("\n\n"))
    return _pack_chunks((block for block in blocks if block), "\n\n", limit, split_lines) or [cleaned[:limit]]


def normalize_discord_tables(text: str) -> str:
    return replace_tables(text, _render_discord_table_block)


def normalize_discord_math(text: str) -> str:
    normalized: list[str] = []
    math_lines: list[str] = []
    in_math_block = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped in {r"\]", "$$"} and in_math_block:
            content = "\n".join(math_line.rstrip() for math_line in math_lines).strip()
            if content:
                normalized.append(_code_block(content))
            in_math_block = False
        elif stripped in {r"\[", "$$"} and not in_math_block:
            in_math_block = True
            math_lines = []
        elif in_math_block:
            math_lines.append(line)
        else:
            normalized.append(line)
    if in_math_block:
        normalized.extend((r"\[", *math_lines))
    return "\n".join(normalized)


def strip_think_blocks(text: str) -> str:
    return re.sub(r"<think>.*?</think>\s*", "", text, flags=re.IGNORECASE | re.DOTALL).strip()


def render_custom_emoji_aliases(text: str, replacements: Mapping[str, str]) -> str:
    if not replacements:
        return text
    normalized_replacements = {str(alias).casefold(): rendered for alias, rendered in replacements.items()}
    by_id = {}
    for token in normalized_replacements.values():
        match = re.fullmatch(r"<a?:\w+:(\d+)>", token)
        if match:
            by_id[match[1]] = token

    def replace_native(match: re.Match[str]) -> str:
        return by_id.get(match[2], normalized_replacements.get(match[1].casefold(), match[0]))

    def replace_alias(match: re.Match[str]) -> str:
        return normalized_replacements.get((match[1] or match[2]).casefold(), match[0])

    # Process native tokens atomically; leave code and URLs literal. Only repair a
    # missing closing colon for an exact known name, never a fuzzy word match.
    chunks = re.split(r"(```[\s\S]*?```|`[^`\n]*`|https?://\S+|<a?:\w+:\d+>)", text)
    for index, chunk in enumerate(chunks):
        if chunk.startswith(("`", "http://", "https://")):
            continue
        if re.fullmatch(r"<a?:\w+:\d+>", chunk):
            chunks[index] = re.sub(r"<a?:(\w+):(\d+)>", replace_native, chunk)
        else:
            chunks[index] = re.sub(
                r"(?<![</]):([A-Za-z0-9_]+):|(?<![\w<:/]):([A-Za-z0-9_]+)(?=$|[\s.,!?;)])",
                replace_alias,
                chunk,
            )
    return "".join(chunks)


def _local_time(now: datetime, timezone_name: str | None) -> datetime:
    return now.astimezone(ZoneInfo(timezone_name)) if timezone_name else now.astimezone()


def format_current_datetime_context(now: datetime, timezone_name: str | None = None) -> str:
    local_now = _local_time(now, timezone_name)
    timezone_label = local_now.tzname() or local_now.strftime("%z")
    return local_now.strftime(f"%A, %B %d, %Y at %I:%M %p {timezone_label}").replace(" 0", " ")


def format_current_date_context(now: datetime, timezone_name: str | None = None) -> str:
    return _local_time(now, timezone_name).strftime("%A, %B %d, %Y").replace(" 0", " ")


def format_discord_message_link(*, guild_id: int | None, channel_id: int, message_id: int) -> str:
    guild_segment = str(guild_id) if guild_id is not None else "@me"
    return f"https://discord.com/channels/{guild_segment}/{channel_id}/{message_id}"


def parse_discord_message_links(text: str, *, guild_id: int | None) -> list[tuple[int, int]]:
    links: list[tuple[int, int]] = []
    for match in DISCORD_MESSAGE_LINK_RE.finditer(text):
        guild_segment, channel_id_text, message_id_text = match.groups()
        if guild_segment == "@me" or (guild_id is not None and guild_segment != str(guild_id)):
            continue
        resolved = (int(channel_id_text), int(message_id_text))
        if resolved not in links:
            links.append(resolved)
    return links


def format_reminder_list(reminders: Iterable[Reminder], *, timezone_name: str, include_owner: bool = False) -> str:
    rendered: list[str] = []
    tz = ZoneInfo(timezone_name)
    for reminder in reminders:
        remind_at = reminder.remind_at.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z")
        owner = f" <@{reminder.user_id}> in <#{reminder.channel_id}>" if include_owner else ""
        line = f"`{reminder.id}`{owner} {remind_at} - {reminder.reminder_text}"
        if reminder.source_message_id is not None:
            jump_link = format_discord_message_link(
                guild_id=reminder.guild_id,
                channel_id=reminder.channel_id,
                message_id=reminder.source_message_id,
            )
            line += f" ({jump_link})"
        rendered.append(line)
    return "\n".join(rendered)


def format_channel_alias_list(aliases: Iterable[ChannelAlias]) -> str:
    rendered = [f"`{alias.alias}` -> <#{alias.channel_id}> (`{alias.channel_id}`)" for alias in aliases]
    return "\n".join(rendered) if rendered else "No channel aliases configured yet."


def parse_json_object_payload(text: str) -> dict[str, Any] | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        try:
            payload = json.loads(match.group(0)) if match else None
        except json.JSONDecodeError:
            return None
    return payload if isinstance(payload, dict) else None


def _render_discord_table_block(lines: list[str]) -> str:
    rows = table_rows(lines)
    widths = [max(len(cell) for cell in column) for column in zip(*rows)]
    rendered = [" | ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows]
    rendered.insert(1, "-+-".join("-" * width for width in widths))
    return _code_block("\n".join(rendered).rstrip())
