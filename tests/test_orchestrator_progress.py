from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from nycti.chat.run_state import RequestScope
from tool_fakes import RecordingTools, ScriptedModel, ScriptedTools, chat_turn, reply_to, tool_call
from nycti.chat.execution_plan import Conversation
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.progress import ResponseProgressPhase


class OrchestratorProgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_summary_scope_rejects_even_a_model_requested_write(self) -> None:
        tool_runner = SimpleNamespace(available_tool_names=ScriptedTools().available_tool_names, run=AsyncMock())
        orchestrator = _orchestrator(
            [chat_turn("", tool_call("call-1", "watchlist", '{"action":"reset"}')), chat_turn("Summary.")],
            tool_runner,
        )
        metrics = {}
        await orchestrator.run(
            Conversation(
                chat_model="test-model", messages=[{"role": "user", "content": "Summarize."}],
                scope=RequestScope(user_id=3, guild_id=1, channel_id=2, source_message_id=4), request_text="Summarize.",
                tool_allowlist=frozenset(),
            ), metrics=metrics,
        )
        self.assertEqual(0, metrics["exposed_tool_count"])
        self.assertEqual(1, metrics["unauthorized_tool_call_count"])
        tool_runner.run.assert_not_awaited()

    async def test_tool_flow_reports_real_agent_phases(self) -> None:
        orchestrator = _orchestrator(
            [chat_turn("", tool_call("call-1", "web", '{"query":"current release"}')), chat_turn("Grounded answer.")],
            RecordingTools(lambda call: reply_to(call, "Current release evidence.")),
        )
        progress = _ProgressRecorder()

        reply, _ = await orchestrator.run(
            Conversation(
                chat_model="test-model",
                messages=[{"role": "user", "content": "What is the current release?"}],
                scope=RequestScope(user_id=1),
                request_text="What is the current release?",
            ), metrics=None, progress=progress,
        )

        self.assertEqual("Grounded answer.", reply.text)
        self.assertEqual(
            [ResponseProgressPhase.MODEL, ResponseProgressPhase.TOOLS, ResponseProgressPhase.MODEL,
             ResponseProgressPhase.COMPOSING],
            progress.phases,
        )
        self.assertEqual([("web",)], progress.tool_batches)


class _ProgressRecorder:
    def __init__(self) -> None:
        self.phases: list[ResponseProgressPhase] = []
        self.tool_batches: list[tuple[str, ...]] = []

    async def advance(
        self,
        phase: ResponseProgressPhase,
        *,
        tool_names: Sequence[str] = (),
        symbol_count: int = 0,
    ) -> None:
        self.phases.append(phase)
        if tool_names:
            self.tool_batches.append(tuple(tool_names))


def _orchestrator(turns, tool_runner) -> ChatOrchestrator:
    return ChatOrchestrator(
        settings=SimpleNamespace(max_completion_tokens=700), llm_client=ScriptedModel(*turns), tool_runner=tool_runner,
    )
