from __future__ import annotations

from dataclasses import replace
import re

from nycti.chat.run_state import (
    AgentBudget,
    AgentPermissions,
    AnswerPlan,
    AnswerProfile,
)
from nycti.chat.tools.schemas import (
    ANNUAL_PERFORMANCE_TOOL_NAME,
    BROWSER_EXTRACT_TOOL_NAME,
    CREATE_REMINDER_TOOL_NAME,
    DEEP_RESEARCH_TOOL_NAME,
    EXTRACT_URL_TOOL_NAME,
    GET_CHANNEL_CONTEXT_TOOL_NAME,
    IMAGE_SEARCH_TOOL_NAME,
    MEMORY_SEARCH_TOOL_NAME,
    PRICE_HISTORY_TOOL_NAME,
    PYTHON_EXEC_TOOL_NAME,
    REPORT_RESPONSE_ISSUE_TOOL_NAME,
    SEND_CHANNEL_MESSAGE_TOOL_NAME,
    STOCK_QUOTE_TOOL_NAME,
    WEB_SEARCH_TOOL_NAME,
    YOUTUBE_TRANSCRIPT_TOOL_NAME,
)

DEPTH_OVERRIDE_RE = re.compile(
    r"^\s*(?:/depth\s+|depth\s*[:=]\s*|(?=(?:quick|grounded|deep)\s*:))"
    r"(quick|grounded|deep|auto)\b\s*:?\s*",
    re.IGNORECASE,
)
URL_RE = re.compile(r"https?://", re.IGNORECASE)
YOUTUBE_URL_RE = re.compile(r"https?://(?:www\.)?(?:youtu\.be/|youtube\.com/)", re.IGNORECASE)
READ_ONLY_TOOL_NAMES = frozenset(
    {
        DEEP_RESEARCH_TOOL_NAME,
        WEB_SEARCH_TOOL_NAME,
        STOCK_QUOTE_TOOL_NAME,
        "market_report",
        PRICE_HISTORY_TOOL_NAME,
        ANNUAL_PERFORMANCE_TOOL_NAME,
        GET_CHANNEL_CONTEXT_TOOL_NAME,
        IMAGE_SEARCH_TOOL_NAME,
        EXTRACT_URL_TOOL_NAME,
        BROWSER_EXTRACT_TOOL_NAME,
        YOUTUBE_TRANSCRIPT_TOOL_NAME,
        PYTHON_EXEC_TOOL_NAME,
        MEMORY_SEARCH_TOOL_NAME,
    }
)
QUICK_AGENT_BUDGET = AgentBudget(
    # Leave one recovery turn for an empty or mistaken read-tool choice. This
    # does not slow ordinary one-turn replies, and keeps a corrected grounded
    # answer inside the normal loop instead of forcing finalization.
    max_model_turns=3,
    max_tool_calls=12,
    max_deep_research_calls=1,
    max_corrections=4,
    max_continuations=0,
    total_timeout_seconds=18.0,
    finalization_reserve_seconds=4.0,
)
DEEP_AGENT_BUDGET = AgentBudget(
    max_model_turns=8,
    max_tool_calls=16,
    max_deep_research_calls=1,
    max_corrections=4,
    max_continuations=1,
    total_timeout_seconds=60.0,
    finalization_reserve_seconds=10.0,
)


def select_answer_plan(
    *,
    request_text: str,
    context_text: str = "",
    guild_id: int | None,
    default_budget: AgentBudget | None = None,
    depth_override: AnswerProfile | str | None = None,
) -> tuple[AnswerPlan, AgentPermissions]:
    match = DEPTH_OVERRIDE_RE.match(request_text)
    override = match.group(1) if match else depth_override
    raw = str(override).strip().casefold() if override is not None else ""
    explicit = raw in {"auto", *AnswerProfile}
    profile = AnswerProfile(raw) if explicit and raw != "auto" else AnswerProfile.GROUNDED
    promoted = _promote_read_tools(request_text)
    if profile == AnswerProfile.DEEP:
        promoted = (DEEP_RESEARCH_TOOL_NAME, *promoted)
    selected = READ_ONLY_TOOL_NAMES
    # Guild-only tools include server-validated action proposals and local
    # response-quality feedback. Prompt meaning never grants write authority;
    # explicit confirmation mints external-action capabilities. Watchlist edits
    # are separately constrained to the caller's opted-in personal settings.
    if guild_id is not None:
        selected = selected.union({
            CREATE_REMINDER_TOOL_NAME, REPORT_RESPONSE_ISSUE_TOOL_NAME, SEND_CHANNEL_MESSAGE_TOOL_NAME, "watchlist",
        })

    plan = AnswerPlan(
        profile=profile,
        eligible_tool_names=selected,
        budget=_profile_budget(profile, default_budget or AgentBudget()),
        reasoning_effort_override={
            AnswerProfile.QUICK: "low",
            AnswerProfile.GROUNDED: None,
            AnswerProfile.DEEP: "high",
        }[profile],
        selection_reason=f"explicit_{profile}" if explicit and raw != "auto" else "default",
        explicit_override=explicit,
        promoted_tool_names=promoted,
    )
    return plan, AgentPermissions()


def _profile_budget(profile: AnswerProfile, base: AgentBudget) -> AgentBudget:
    if profile == AnswerProfile.GROUNDED:
        return base
    if profile == AnswerProfile.QUICK:
        timeout = min(base.total_timeout_seconds, QUICK_AGENT_BUDGET.total_timeout_seconds)
        return replace(
            base,
            max_model_turns=min(base.max_model_turns, QUICK_AGENT_BUDGET.max_model_turns),
            max_deep_research_calls=min(
                base.max_deep_research_calls,
                QUICK_AGENT_BUDGET.max_deep_research_calls,
            ),
            max_continuations=0,
            total_timeout_seconds=timeout,
            finalization_reserve_seconds=min(
                base.finalization_reserve_seconds,
                QUICK_AGENT_BUDGET.finalization_reserve_seconds,
                timeout * 0.4,
            ),
        )
    return AgentBudget(
        max_model_turns=max(base.max_model_turns, DEEP_AGENT_BUDGET.max_model_turns),
        max_tool_calls=max(base.max_tool_calls, DEEP_AGENT_BUDGET.max_tool_calls),
        max_deep_research_calls=max(
            base.max_deep_research_calls,
            DEEP_AGENT_BUDGET.max_deep_research_calls,
        ),
        max_corrections=max(base.max_corrections, DEEP_AGENT_BUDGET.max_corrections),
        max_continuations=max(base.max_continuations, DEEP_AGENT_BUDGET.max_continuations),
        total_timeout_seconds=max(
            base.total_timeout_seconds,
            DEEP_AGENT_BUDGET.total_timeout_seconds,
        ),
        finalization_reserve_seconds=max(
            base.finalization_reserve_seconds,
            DEEP_AGENT_BUDGET.finalization_reserve_seconds,
        ),
    )


def _promote_read_tools(request_text: str) -> tuple[str, ...]:
    """Hint only from concrete URL types; leave semantic tool choice to the model."""
    if YOUTUBE_URL_RE.search(request_text):
        return (YOUTUBE_TRANSCRIPT_TOOL_NAME, EXTRACT_URL_TOOL_NAME)
    if URL_RE.search(request_text):
        return (EXTRACT_URL_TOOL_NAME,)
    return ()


def select_eligible_tools(
    *,
    request_text: str,
    context_text: str = "",
    guild_id: int | None,
    depth_override: AnswerProfile | str | None = None,
) -> tuple[set[str], AgentPermissions]:
    plan, permissions = select_answer_plan(
        request_text=request_text,
        context_text=context_text,
        guild_id=guild_id,
        depth_override=depth_override,
    )
    return set(plan.eligible_tool_names), permissions
