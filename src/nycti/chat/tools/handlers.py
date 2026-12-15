from __future__ import annotations

from dataclasses import dataclass
import time

from nycti.chat.action_confirmation import ActionProposal, render_action_proposal_card
from nycti.chat.run_state import AgentPermissions, ToolExecutionResult, ToolStatus
from nycti.chat.tools.parsing import (
    ChannelMessageToolArguments, IssueArguments, ReminderToolArguments,
)
from nycti.timing import elapsed_ms


@dataclass(frozen=True, slots=True)
class ToolExecutionContext:
    guild_id: int | None
    channel_id: int | None
    user_id: int
    source_message_id: int | None
    permissions: AgentPermissions
    run_id: str
    step_index: int


async def report_issue(runtime, payload: IssueArguments, context: ToolExecutionContext) -> ToolExecutionResult:
    if context.guild_id is None or context.channel_id is None or context.source_message_id is None:
        return _error("Response issue logging is available only for a Discord server message.")

    from nycti.feedback import record_response_feedback
    from nycti.formatting import format_discord_message_link

    cache = getattr(runtime.bot, "_response_diagnostic_cache", None)
    if cache is None:
        return _error("No recent response diagnostics were available to log.")
    started_at = time.perf_counter()
    result = await record_response_feedback(
        runtime.bot,
        database=runtime.database,
        debug_channel_id=getattr(runtime.settings, "error_debug_channel_id", None),
        persist_snapshots=bool(
            getattr(runtime.settings, "persist_bad_bot_diagnostics", False)
        ),
        cache=cache,
        guild_id=context.guild_id,
        channel_id=context.channel_id,
        feedback_message_id=context.source_message_id,
        feedback_message_url=format_discord_message_link(
            guild_id=context.guild_id,
            channel_id=context.channel_id,
            message_id=context.source_message_id,
        ),
        feedback_user_id=context.user_id,
        feedback_text=f"Nycti runtime-report: {payload.reason}",
        allow_latest=True,
    )
    metrics = {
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
        metrics=metrics,
    )


async def create_reminder(runtime, payload: ReminderToolArguments, context: ToolExecutionContext) -> ToolExecutionResult:
    started_at = time.perf_counter()
    result = await runtime.actions.propose_reminder(
        guild_id=context.guild_id,
        channel_id=context.channel_id,
        user_id=context.user_id,
        source_message_id=context.source_message_id,
        reminder_text=payload.message,
        remind_at_text=payload.remind_at,
    )
    return _proposal_result(result, "create_reminder", started_at)


async def send_message(runtime, payload: ChannelMessageToolArguments, context: ToolExecutionContext) -> ToolExecutionResult:
    started_at = time.perf_counter()
    result = await runtime.actions.propose_message(
        guild_id=context.guild_id,
        request_channel_id=context.channel_id,
        user_id=context.user_id,
        source_message_id=context.source_message_id,
        channel_target=payload.channel,
        message_text=payload.message,
    )
    return _proposal_result(result, "send_channel_message", started_at)


def _error(
    content: str,
    *,
    retryable: bool = False,
    metrics: dict[str, int | str] | None = None,
) -> ToolExecutionResult:
    return ToolExecutionResult(
        content=content,
        status=ToolStatus.ERROR,
        metrics=metrics or {},
        retryable=retryable,
    )


def _proposal_result(result: ActionProposal | str, kind: str, started_at: float) -> ToolExecutionResult:
    proposed = isinstance(result, ActionProposal)
    return ToolExecutionResult(
        render_action_proposal_card(result) if proposed else result,
        ToolStatus.OK if proposed else ToolStatus.ERROR,
        metrics={
            "action_proposal_ms": elapsed_ms(started_at), "action_proposal_attempt_count": 1,
            "action_proposal_count": int(proposed), "action_proposal_kind": kind,
        },
    )
