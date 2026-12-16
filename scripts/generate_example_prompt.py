"""Generate an inspectable, synthetic first turn. No database, Discord or model calls."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

from nycti.replay import benchmark_actor_id
from nycti.chat.context import PreparedChatContext
from nycti.chat.execution_plan import Conversation, resolve_execution_plan
from nycti.chat.contracts import AgentBudget
from nycti.chat.tool_io import RequestScope
from nycti.chat.tools.registry import TOOL_SPECS, build_chat_tools
from nycti.config import Settings
from nycti.formatting import format_current_datetime_context
from nycti.prompts import build_user_prompt, get_system_prompt
from nycti_benchmarks.suite import load_live_benchmark_manifest

OUTPUT_PATH = Path(__file__).resolve().parents[1] / "example_prompt.md"


def generate_example_prompt() -> str:
    prompt = load_live_benchmark_manifest().get_case("fixture-earnings-comparison").prompt
    settings = Settings(discord_token="example", openai_api_key="example", database_url="sqlite+aiosqlite:///:memory:")
    scope = RequestScope(user_id=benchmark_actor_id("MemberC"), guild_id=1, channel_id=2, source_message_id=3)
    context = PreparedChatContext(
        current_datetime_text=format_current_datetime_context(
            datetime(2026, 6, 13, 18, 42, tzinfo=timezone.utc), "America/Los_Angeles",
        ),
        personal_profile_block="- Prefers short comparisons.",
        memories_block="- [private; preference] Prefers earnings numbers from official releases.",
        procedure_memory_block=(
            "Task: Compare company earnings\n1. Find both official releases.\n"
            "2. Reconcile fiscal periods and equivalent metrics.\nTools: web, url_extract"
        ),
    )
    user = build_user_prompt(
        context, user_name="MemberC", user_global_name="MemberC", user_id=scope.user_id,
        prompt=prompt, context_block="MemberA: did both companies report?",
    )
    request = Conversation(
        scope=scope, chat_model=settings.openai_chat_model, request_text=prompt,
        messages=[{"role": "system", "content": get_system_prompt()}, {"role": "user", "content": user}],
    )
    plan = resolve_execution_plan(
        settings, request, default_budget=AgentBudget(), provider_name="openai", available=frozenset(TOOL_SPECS),
    )
    sections = [
        "# Example Nycti request",
        "Synthetic guild with all tool integrations configured. This is the input before provider-specific encoding.",
    ]
    for index, message in enumerate(plan.initial_messages(request), start=1):
        sections.append(f"## Message {index}: {message['role']}\n\n```text\n{message['content']}\n```")
    schemas = build_chat_tools(plan.answer.eligible_tool_names)
    sections.append(f"## Native tools\n\n```json\n{json.dumps(schemas, indent=2)}\n```")
    return "\n\n".join(sections) + "\n"


if __name__ == "__main__":
    OUTPUT_PATH.write_text(generate_example_prompt(), encoding="utf-8")
