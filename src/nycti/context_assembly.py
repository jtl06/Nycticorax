"""Deterministic assembly of already-fetched Discord messages into bounded prompt context.

Nothing here performs I/O, awaits, or checks permissions: callers pass only messages the requester may see.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from nycti.formatting import extract_image_attachment_urls
from nycti.market_report_images import IMAGE_PREFIX

DEFAULT_CONTEXT_LINE_TEXT_CHAR_LIMIT = 280
DEFAULT_RECENT_CONTEXT_MAX_AGE = timedelta(hours=24)
_VISUAL_CALLBACK_RE = re.compile(
    r"\b(?:that|this|last|above|previous|the)\s+(?:image|photo|pic|picture|screenshot|chart|meme)\b", re.I,
)
_REPORT_SYMBOL_RE = re.compile(r"^- (?:[^\w\n]+ )?([A-Z^][A-Z0-9.^=/:-]{0,19}): ", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class ContextAssemblyInput:
    """Permission-checked messages for one triggered message, plus the budgets that bound them."""

    message: Any
    history: Sequence[Any]
    replies: Sequence[Any]
    linked: Sequence[Any]
    anchors: Sequence[Any]
    bot_user_id: int | None
    line_limit: int
    image_limit: int

    recent: tuple[Any, ...] = field(init=False)

    def __post_init__(self) -> None:
        # Use the same bounded set for receipt lookup and chat text.
        object.__setattr__(self, "recent", tuple(
            item for item in self.history if is_within_recent_context_window(item, reference=self.message)
        ))


@dataclass(frozen=True, slots=True)
class AssembledContext:
    lines: list[str] = field(default_factory=list)
    image_urls: list[str] = field(default_factory=list)
    image_lines: list[str] = field(default_factory=list)
    members: list[object] = field(default_factory=list)
    message_ids: frozenset[int] = frozenset()
    reply_report_symbols: tuple[str, ...] = ()
    caller_history: tuple[str, ...] = field(default=(), repr=False)


def assemble_context(
    inputs: ContextAssemblyInput,
    *,
    report_receipts: Sequence[str] = (),
    attachment_lines: Sequence[str] = (),
    covered_report_ids: frozenset[int] | set[int] = frozenset(),
    reply_report_symbols: tuple[str, ...] = (),
) -> AssembledContext:
    message, bot_id = inputs.message, inputs.bot_user_id
    selected = _select_messages(inputs)
    # Bind evidence to Discord authors, not names in rendered lines, links or attachments.
    visible_ids = frozenset(item.id for _, item in selected if item.id != message.id)
    caller = author_id(message)
    caller_history = tuple(
        " ".join(item.content.split())[:DEFAULT_CONTEXT_LINE_TEXT_CHAR_LIMIT]
        for item in inputs.recent
        if caller is not None and author_id(item) == caller and item.id in visible_ids
        and item.content and not getattr(item, "edited_at", None)
    )
    lines = [
        format_message_line(item, prefix=label, include_timestamp=label is not None, bot_user_id=bot_id)
        for label, item in selected
    ]
    # Receipts and attachment text ride on the last line so they never consume the message budget.
    for extra_lines in (list(report_receipts), list(attachment_lines)):
        if extra_lines and lines:
            lines[-1] += "\n" + "\n".join(extra_lines)
        else:
            lines.extend(extra_lines)
    image_refs = dedupe_image_refs(
        collect_image_refs(inputs, covered_report_ids=covered_report_ids),
        max_count=inputs.image_limit,
    )
    return AssembledContext(
        lines=lines,
        caller_history=caller_history,
        reply_report_symbols=reply_report_symbols,
        message_ids=visible_ids,
        image_urls=[url for _, url in image_refs],
        image_lines=[f"- image {index}: {label}" for index, (label, _) in enumerate(image_refs, start=1)],
        members=collect_message_members(
            [message, *inputs.history, *inputs.replies, *inputs.linked, *inputs.anchors],
        ),
    )


def collect_image_refs(
    inputs: ContextAssemblyInput, *, covered_report_ids: frozenset[int] | set[int] = frozenset(),
) -> list[tuple[str, str]]:
    message = inputs.message
    sources: list[tuple[str, Any]] = [
        ("current message", message),
        *((f"reply depth {depth}", item) for depth, item in enumerate(inputs.replies, start=1)),
        *(("linked message", item) for item in inputs.linked),
    ]
    # Only fall back to an unrelated message for an explicit visual callback.
    if _VISUAL_CALLBACK_RE.search(getattr(message, "content", "")):
        nearby = sorted([*inputs.history, *inputs.anchors], key=lambda item: item.id, reverse=True)
        sources.extend(("recent context", item) for item in nearby)
    refs: list[tuple[str, str]] = []
    for label, item in sources:
        if label == "recent context" and refs:
            break
        # A permission-checked receipt already carries our own chart's exact values; skip re-reading it.
        skip_urls: set[str] = set()
        if getattr(item, "id", None) in covered_report_ids and author_id(item) == inputs.bot_user_id:
            skip_urls = {attachment.url for attachment in getattr(item, "attachments", ())
                         if getattr(attachment, "filename", "").startswith(IMAGE_PREFIX)}
        refs.extend(
            ref for ref in image_refs_for_message(item, label=label, image_limit=inputs.image_limit)
            if ref[1] not in skip_urls
        )
    return refs


def _select_messages(inputs: ContextAssemblyInput) -> list[tuple[str | None, Any]]:
    """Pin direct references and neighbors, then fill with the newest distinct messages."""
    direct: dict[int, tuple[str | None, Any]] = {}
    for depth, item in enumerate(inputs.replies, start=1):
        if message_has_visible_content(item):
            direct.setdefault(item.id, (f"reply depth {depth}", item))
    for item in inputs.linked:
        if message_has_visible_content(item):
            direct.setdefault(item.id, ("linked message", item))
    anchors = {
        item.id: ("anchor context", item) for item in inputs.anchors
        if item.id not in direct and message_has_visible_content(item)
    }
    recent = {item.id: item for item in (*inputs.recent, inputs.message) if message_has_visible_content(item)}
    pinned_budget = max(inputs.line_limit - bool(recent), 0)
    direct_budget = pinned_budget - int(bool(anchors) and pinned_budget > 1)
    pinned = list(direct.values())[:direct_budget]
    pinned.extend(list(anchors.values())[:pinned_budget - len(pinned)])
    for _, item in pinned:
        recent.pop(item.id, None)
    remaining = inputs.line_limit - len(pinned)
    if remaining > 0:
        pinned.extend((None, item) for item in list(recent.values())[-remaining:])
    return pinned


def author_id(message: object) -> object:
    return getattr(getattr(message, "author", None), "id", None)


def message_has_visible_content(message: Any) -> bool:
    return bool(message.content.strip() or message.attachments or getattr(message, "embeds", []))


def format_message_line(
    message: Any,
    *,
    prefix: str | None = None,
    include_timestamp: bool = False,
    content_char_limit: int = DEFAULT_CONTEXT_LINE_TEXT_CHAR_LIMIT,
    focus: str = "",
    bot_user_id: int | None = None,
) -> str:
    content = expand_user_mentions(" ".join(message.content.split()), getattr(message, "mentions", []))
    if not content and message.attachments:
        content = f"[{len(message.attachments)} attachment(s)]"
    if embed_preview := _format_embed_preview(message):
        content = f"{content} [embed: {embed_preview}]" if content else f"[embed: {embed_preview}]"
    limit = max(content_char_limit, 16)
    if focus and len(content) > limit:
        pos = content.casefold().find(focus)
        if pos + len(focus) >= limit - 3 and pos >= 0:
            content = "..." + content[max(0, pos - limit // 3):]
    if len(content) > limit:
        content = f"{content[:limit - 3]}..."
    created_at = message_created_at(message) if include_timestamp else None
    label = (f"[{prefix}] " if prefix else "") + (f"[{created_at:%Y-%m-%d %H:%M} UTC] " if created_at else "")
    scope = ""
    if (bot_user_id is not None and author_id(message) == bot_user_id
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


def image_refs_for_message(message: Any, *, label: str, image_limit: int) -> list[tuple[str, str]]:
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


def _format_embed_preview(message: Any, *, max_embeds: int = 2, max_chars: int = 180) -> str:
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
