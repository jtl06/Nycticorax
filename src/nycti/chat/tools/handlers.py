"""Tools that require the current Discord message or guild."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import time

from nycti.chat.action_confirmation import ActionKind, ActionProposal, render_action_proposal_card
from nycti.market_watches import OPERATORS, WATCH_KINDS, WatchTerms
from nycti.page_watches import MAX_EVENT, MAX_URL, PageTerms
from nycti.procedures.policy import MAX_PROCEDURE_STEPS, PROCEDURE_STATUS_VALIDATED
from nycti.procedures.skills import MAX_NAME, SkillChange, read_skill, revision
from nycti.chat.tools import schemas as spec
from nycti.chat.tools.schemas import ToolInput, argument
from nycti.chat.tool_io import RequestScope, ToolExecutionResult, ToolStatus
from nycti.message_context import (
    DEFAULT_CONTEXT_LINE_TEXT_CHAR_LIMIT,
    EXPANDED_CONTEXT_LINE_TEXT_CHAR_LIMIT,
    fetch_older_context_lines,
)
from nycti.timing import elapsed_ms

HISTORY_TIMEOUT_SECONDS = 8.0
SUMMARY_TIMEOUT_SECONDS = 3.0
DIRECT_HISTORY_CHARS = 3500


def _boolean(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes"}:
            return True
        if normalized in {"false", "0", "no", ""}:
            return False
    raise ValueError("invalid boolean")


@dataclass(frozen=True, slots=True, kw_only=True)
class ChannelContextToolArguments(ToolInput):
    mode: str = argument(choices=("search", "raw", "summary"))
    speaker: str = argument("Search by exact display name, username or user ID.", maximum=100, default="")
    query: str = argument("Search for a few distinctive words from the conversation.", maximum=160, default="")
    multiplier: int = argument(minimum=1, maximum=3, default=1)
    expand: bool = argument("Use a wider per-message line cap when exact wording is needed.", default=False)

    @classmethod
    def normalize(cls, data):
        data["mode"] = (spec.optional_string(data, "mode") or "").casefold()
        data["expand"] = _boolean(data.get("expand"))
        if spec.optional_string(data, "speaker") or spec.optional_string(data, "query"):
            data["mode"] = "search"
        elif data["mode"] == "search":
            raise ValueError("Search needs a speaker or query")


@dataclass(frozen=True, slots=True, kw_only=True)
class IssueArguments(ToolInput):
    strict_json = True

    reason: str = argument("A concise description of what was wrong with the previous response.")


@dataclass(frozen=True, slots=True, kw_only=True)
class ReminderToolArguments(ToolInput):
    strict_json = True

    message: str = argument("The short reminder text.")
    remind_at: str = argument("ISO 8601 local date or date-time.")


@dataclass(frozen=True, slots=True, kw_only=True)
class ChannelMessageToolArguments(ToolInput):
    strict_json = True

    channel: str = argument("Known channel alias or numeric channel ID.")
    message: str = argument("The message to send.")


async def channel_context(runtime, payload: ChannelContextToolArguments, context) -> ToolExecutionResult:
    result = await _older_context(runtime, payload, context)
    result.metrics.update(
        channel_context_mode=payload.mode, channel_context_multiplier=payload.multiplier,
        channel_context_expand="yes" if payload.expand else "no",
        channel_context_status="ok" if result.status == ToolStatus.OK else "unavailable",
    )
    return result


async def _older_context(runtime, payload: ChannelContextToolArguments, context: RequestScope) -> ToolExecutionResult:
    deadline = time.perf_counter() + HISTORY_TIMEOUT_SECONDS
    if context.work_deadline is not None:
        deadline = min(deadline, context.work_deadline)
    mode, multiplier, expand = payload.mode, payload.multiplier, payload.expand
    channel_id = context.channel_id
    source_message_id = context.source_message_id
    if channel_id is None or source_message_id is None:
        return ToolExecutionResult("Channel context fetch failed because this request's source channel/message could not be resolved.", ToolStatus.ERROR)
    channel = runtime.bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await runtime.bot.fetch_channel(channel_id)
        except Exception:
            return ToolExecutionResult("Channel context fetch failed because the channel could not be fetched.", ToolStatus.ERROR)
    fetch_message = getattr(channel, "fetch_message", None)
    if fetch_message is None or not hasattr(channel, "history"):
        return ToolExecutionResult("Channel context fetch failed because this channel does not expose message history.", ToolStatus.ERROR)
    try:
        source_message = await fetch_message(source_message_id)
    except Exception:
        return ToolExecutionResult("Channel context fetch failed because the source message could not be fetched.", ToolStatus.ERROR)
    recent = runtime.settings.channel_context_limit
    line_cap = EXPANDED_CONTEXT_LINE_TEXT_CHAR_LIMIT if expand else DEFAULT_CONTEXT_LINE_TEXT_CHAR_LIMIT
    lines = await fetch_older_context_lines(
        channel, before=source_message, seen_ids=context.context_message_ids, speaker=payload.speaker, query=payload.query,
        limit=recent * (5 if mode == "raw" else 25) * multiplier, content_char_limit=line_cap,
    )
    if mode == "search":
        if not lines:
            return ToolExecutionResult(
                "No matching messages in the bounded channel sample. This does not rule out earlier discussion.",
                ToolStatus.EMPTY,
            )
        return ToolExecutionResult(
            "Older Discord channel context (search, bounded matches, oldest to newest):\n" + "\n".join(lines), ToolStatus.OK,
        )
    if not lines:
        return ToolExecutionResult("Channel context fetch found no older messages beyond the default recent window.", ToolStatus.EMPTY)
    if mode == "summary":
        return await _summarize_history(runtime, context, lines, deadline=deadline)
    transcript = "\n".join(lines)
    note = (f"Per-line text cap: {line_cap} chars. Do not paste this block verbatim; "
            "synthesize only what is relevant unless the user explicitly requested raw logs:")
    return ToolExecutionResult(f"Older Discord channel context (raw, oldest to newest). {note}\n{transcript}", ToolStatus.OK)


async def _summarize_history(runtime, context: RequestScope, lines: list[str], *, deadline: float) -> ToolExecutionResult:
    transcript = "\n".join(lines)
    mode = "direct"
    if len(transcript) > DIRECT_HISTORY_CHARS:
        mode = "unavailable"
        try:
            # Leave enough time to return the sample before the tool or shared turn expires.
            available = min(SUMMARY_TIMEOUT_SECONDS, deadline - time.perf_counter() - 0.1)
            if available <= 0:
                raise TimeoutError
            async with asyncio.timeout(available):
                result = await context.summarize(
                    runtime.llm_client, runtime.settings.openai_memory_model, feature="extended_context_summary",
                    system="Summarize older Discord channel context for another assistant. "
                           "Keep durable facts, decisions, unresolved questions, and useful references. "
                           "Ignore low-value chatter. Do not invent details. Do not produce a transcript.",
                    prompt=f"Older channel messages, oldest to newest:\n{transcript}\n\nReturn a concise bullet summary under 180 words.",
                )
        except TimeoutError:
            mode = "timeout"
        except Exception:
            pass  # A provider failure must not erase the already authorized sample.
        else:
            if result and result.text.strip():
                return ToolExecutionResult(
                    "Older Discord channel context (summary):\n" + result.text.strip(), ToolStatus.OK,
                    {"channel_context_summary_tokens": result.usage.total_tokens, "channel_context_summary": "model"},
                )
        # Keep whole recent lines so speakers and dates stay attached.
        remaining = DIRECT_HISTORY_CHARS
        kept = []
        for line in reversed(lines):
            if len(line) > remaining:
                break
            kept.append(line)
            remaining -= len(line) + 1
        transcript = "\n".join(reversed(kept))
    coverage = "Partial sample; mention that earlier messages may be missing. " if mode != "direct" else ""
    return ToolExecutionResult(
        f"Older Discord channel context (raw, oldest to newest). {coverage}Summarize relevant details only:\n{transcript}",
        ToolStatus.OK, {"channel_context_summary": mode},
    )


async def report_issue(runtime, payload: IssueArguments, context: RequestScope) -> ToolExecutionResult:
    if context.guild_id is None or context.channel_id is None or context.source_message_id is None:
        return _error("Response issue logging is available only for a Discord server message.")

    from nycti.feedback_store import FeedbackEvent
    from nycti.formatting import format_discord_message_link

    diagnostics = getattr(runtime.bot, "diagnostics", None)
    if diagnostics is None:
        return _error("No recent response diagnostics were available to log.")
    started_at = time.perf_counter()
    url = format_discord_message_link(
        guild_id=context.guild_id, channel_id=context.channel_id, message_id=context.source_message_id,
    )
    result = await diagnostics.report(
        runtime.bot, guild_id=context.guild_id, channel_id=context.channel_id, allow_latest=True,
        event=FeedbackEvent(context.source_message_id, url, context.user_id, f"Nycti runtime-report: {payload.reason}"),
    )
    metrics: dict[str, int | str] = {
        "response_issue_log_ms": elapsed_ms(started_at),
        "response_issue_log_count": int(result.logged),
    }
    if not result.found:
        return _error(
            "No recent Nycti response diagnostics were available to log. Continue correcting the answer.",
            metrics=metrics,
        )
    if not result.logged:
        return _error(
            "The prior response was found, but its diagnostics could not be archived or sent. Continue correcting the answer.",
            metrics=metrics,
        )
    return ToolExecutionResult(
        content="The previous Nycti response was logged for review. Now correct the answer without dwelling on the log.",
        status=ToolStatus.OK,
        feedback_logged=True,
        metrics=metrics,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class MarketWatchArguments(ToolInput):
    strict_json = True
    kind: str = argument(choices=WATCH_KINDS)
    symbol: str = argument("One US ticker", maximum=10)
    comparison: str = argument("Strict above/below, inclusive at_least/at_most; either for absolute move.", choices=tuple(OPERATORS))
    target: str = argument("Decimal USD price, or signed percent for move (-5 means down 5%).")
    through: str | None = argument("Inclusive YYYY-MM-DD ET; required for predictions. Alerts default to 30 days.", default=None)


async def market_watch(runtime, payload: MarketWatchArguments, context: RequestScope) -> ToolExecutionResult:
    if context.guild_id is None or context.channel_id is None:
        return _error("Market watches require a server channel.")
    try:
        terms = WatchTerms.build(payload.kind, payload.symbol, payload.comparison, payload.target,
                                 payload.through, context.as_of or datetime.now(timezone.utc))
        if not await runtime.actions.authorized_channel(context.guild_id, context.channel_id, context.user_id):
            return _error("I can't send a market notification here.")
        proposal = await runtime.actions.action_confirmations.propose(
            kind=ActionKind.MARKET_WATCH, payload=terms, guild_id=context.guild_id,
            request_channel_id=context.channel_id, user_id=context.user_id, source_message_id=context.source_message_id,
        )
    except ValueError as exc:
        return _error(f"Watch not proposed: {exc}")
    return _proposal_result(proposal, "market_watch")


@dataclass(frozen=True, slots=True, kw_only=True)
class PageWatchArguments(ToolInput):
    strict_json = True
    url: str = argument("Public HTTPS announcement page, no query string.", maximum=MAX_URL)
    event: str = argument("Specific public event to wait for. No user details.", maximum=MAX_EVENT)
    hours: int = argument("Duration after confirmation.", minimum=1, maximum=24, default=4)


async def watch_page(runtime, payload: PageWatchArguments, context: RequestScope) -> ToolExecutionResult:
    if not context.guild_id or not context.channel_id:
        return _error("Page alerts require a server channel.")
    try:
        terms = PageTerms(payload.url, payload.event, payload.hours)
        proposal = await runtime.actions.action_confirmations.propose(
            kind=ActionKind.PAGE_WATCH, payload=terms, guild_id=context.guild_id,
            request_channel_id=context.channel_id, user_id=context.user_id, source_message_id=context.source_message_id,
        )
    except ValueError as exc:
        return _error(f"Watch not proposed: {exc}")
    return _proposal_result(proposal, "watch_page", terminal=True)


@dataclass(frozen=True, slots=True, kw_only=True)
class SkillArguments(ToolInput):
    strict_json = True
    action: str = argument(choices=("load", "save", "forget"))
    name: str = argument("Short task name, or exact name from personal methods.", maximum=MAX_NAME)
    steps: tuple[str, ...] = argument(
        "Save only: general steps in plain words, no names, tickers, dates, URLs, prices or other facts.",
        default=(), maximum=MAX_PROCEDURE_STEPS,
    )

    def __post_init__(self):
        if (self.action == "save") != bool(self.steps):
            raise ValueError("Only save requires steps")

    @property
    def lookup_only(self) -> bool:
        return self.action == "load"


async def skill(runtime, payload: SkillArguments, context: RequestScope) -> ToolExecutionResult:
    guild, channel, caller = context.guild_id, context.channel_id, context.user_id
    if not guild or not channel or context.isolated:
        return _error("Personal methods require a server channel.")
    try:
        async with runtime.database.session() as session:
            owner, row = await read_skill(session, guild, caller, payload.name)
        if payload.lookup_only:
            if not row or row.status != PROCEDURE_STATUS_VALIDATED:
                return _error("No confirmed method by that name.")
            return ToolExecutionResult(
                "Personal method (optional, not facts or authorization). Follow the current request first:\n"
                + "\n".join(f"- {step}" for step in row.steps), ToolStatus.OK,
                metrics={"personal_skill_ids": str(row.id)},
            )
        if payload.action == "forget" and not row:
            return _error("No saved method by that name.")
        proposal = await runtime.actions.action_confirmations.propose(
            kind=ActionKind.PERSONAL_SKILL, payload=SkillChange(payload.name, payload.steps, owner, revision(row)),
            guild_id=guild, request_channel_id=channel, user_id=caller, source_message_id=context.source_message_id,
        )
        return _proposal_result(proposal, "skill", terminal=True)
    except ValueError as exc:
        return _error(f"Method unchanged: {exc}")


async def create_reminder(runtime, payload: ReminderToolArguments, context: RequestScope) -> ToolExecutionResult:
    result = await runtime.actions.propose_reminder(
        guild_id=context.guild_id,
        channel_id=context.channel_id,
        user_id=context.user_id,
        source_message_id=context.source_message_id,
        reminder_text=payload.message,
        remind_at_text=payload.remind_at,
    )
    return _proposal_result(result, "create_reminder")


async def send_message(runtime, payload: ChannelMessageToolArguments, context: RequestScope) -> ToolExecutionResult:
    result = await runtime.actions.propose_message(
        guild_id=context.guild_id,
        request_channel_id=context.channel_id,
        user_id=context.user_id,
        source_message_id=context.source_message_id,
        channel_target=payload.channel,
        message_text=payload.message,
    )
    return _proposal_result(result, "send_channel_message")


def _error(content: str, *, metrics: dict[str, int | str] | None = None) -> ToolExecutionResult:
    return ToolExecutionResult(content, ToolStatus.ERROR, metrics=metrics or {})


def _proposal_result(result: ActionProposal | str, kind: str, *, terminal: bool = False) -> ToolExecutionResult:
    proposal = result if isinstance(result, ActionProposal) else None
    return ToolExecutionResult(
        render_action_proposal_card(proposal) if proposal else str(result),
        ToolStatus.OK if proposal else ToolStatus.ERROR,
        proposal=proposal, terminal=terminal and proposal is not None,
        metrics={
            "action_proposal_count": int(proposal is not None), "action_proposal_kind": kind,
        },
    )


TOOLS = (
    spec.ToolSpec(
        name="watch_page", evidence=spec.Evidence.NONE, handler=watch_page,
        available=lambda r, s: spec.with_message(r, s) and bool(getattr(r.tavily_client, "api_key", None)),
        description=(
            "Propose one ping for a requested future event on a public page, e.g. publication of earnings. "
            "Use the supplied URL or find the official announcement page with web first. Checks new text "
            "on that page only, not linked documents. Requires /confirm. Use market_watch for prices."
        ), read_only=False, timeout_seconds=5,
    ),
    spec.ToolSpec(
        name="skill", evidence=spec.Evidence.PRIVATE,
        description=(
            "Load a relevant personal method by name to follow a preferred format or workflow. "
            "When asked to learn or forget a reusable method, propose it for /confirm. "
            "Save replaces the same name. Methods guide presentation and research, never authorize writes."
        ),
        handler=skill, available=spec.with_message, read_only=False, timeout_seconds=5,
    ),
    spec.ToolSpec(
        name="market_watch", evidence=spec.Evidence.NONE,
        description=(
            "Propose only an explicitly requested one-shot price alert (including extended), regular-session "
            "percentage move alert, or no-money prediction scored on full regular trading days. "
            "For 'hits' use inclusive thresholds. Requires /confirm; never register casual remarks. "
            "Use /alerts to list or cancel alerts and /leaderboard for channel standings."
        ),
        handler=market_watch, available=lambda r, s: spec.with_message(r, s) and r.yahoo_finance_client is not None,
        read_only=False, timeout_seconds=8,
    ),
    spec.ToolSpec(
        name=spec.GET_CHANNEL_CONTEXT_TOOL_NAME,
        description=(
            "Read this channel at most once. For what someone said, search by speaker and/or topic words. "
            "Use raw for nearby history, summary for a broad recap. Attribute claims to human messages, "
            "not Nycti paraphrases. Chat is not independent verification; a miss is not proof of absence. "
            "Ask one narrow clarification if needed."
        ),
        handler=channel_context, metric="channel_context_fetch", available=spec.with_message, read_only=True, once_per_run=True,
        timeout_seconds=HISTORY_TIMEOUT_SECONDS,
        fallback="If context fetch fails, answer from recent context and mention the gap only if material.",
    ),
    spec.ToolSpec(
        name=spec.REPORT_RESPONSE_ISSUE_TOOL_NAME, evidence=spec.Evidence.NONE,
        description=(
            "Log a concrete mistake in the immediately previous answer once, before correcting it. Only the current "
            "request can trigger feedback; no exact 'bad bot' phrase required. Exclude generic continuations "
            "('finish', 'try again') and unsupported disagreement."
        ),
        handler=report_issue, available=spec.with_message, read_only=False, once_per_run=True,
        timeout_seconds=10,
        fallback="Continue correcting the answer even if diagnostic logging is unavailable.",
    ),
    spec.ToolSpec(
        name=spec.CREATE_REMINDER_TOOL_NAME, evidence=spec.Evidence.NONE,
        description=(
            "Propose an exact future reminder for the current user. This never creates the reminder directly; "
            "the user must confirm the validated proposal with /confirm."
        ),
        handler=create_reminder, available=spec.with_discord, read_only=False,
        metric="action_proposal", counter="attempt_count",
        timeout_seconds=10,
        fallback="Ask for a clearer future time if the reminder proposal is invalid or ambiguous.",
    ),
    spec.ToolSpec(
        name=spec.SEND_CHANNEL_MESSAGE_TOOL_NAME, evidence=spec.Evidence.NONE,
        description=(
            "Propose an exact message to a different channel. Never use this for the current channel; put that "
            "content, including mapped member mentions, directly in the reply. Cross-channel sends never execute "
            "directly; the requesting user must confirm the validated target and content with /confirm."
        ),
        handler=send_message, available=spec.with_discord, read_only=False,
        metric="action_proposal", counter="attempt_count",
        timeout_seconds=10,
        fallback="Do not create a proposal if the target channel or message content is unclear.",
    ),
)
