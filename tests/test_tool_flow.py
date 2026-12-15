import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nycti.chat.run_state import AgentBudget, AgentRun, AnswerPlan, AnswerProfile
from nycti.chat.tool_flow import ToolSession, record_executable_tool_calls, select_fresh_tool_calls
from nycti.llm.tool_calls import LLMToolCall


class ToolSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_budget_exhaustion_only_restricts_the_request_that_spent_it(self):
        plan = AnswerPlan(AnswerProfile.GROUNDED, frozenset({"web"}), AgentBudget(max_tool_calls=1))
        runner = AsyncMock()

        def session():
            return ToolSession(
                run=AgentRun(messages=[], answer_plan=plan, budget=plan.budget), runner=runner,
                guild_id=1, channel_id=2, user_id=3, source_message_id=4, progress=None,
            )

        spent, other = session(), session()
        spent.run.tool_cost_units = 1
        call = LLMToolCall(id="one", name="web", arguments='{"query":"test"}')
        await spent.handle(SimpleNamespace(text="", tool_calls=[call]))
        runner.run.assert_not_awaited()
        self.assertFalse(spent.names)
        self.assertFalse(spent.schemas)
        self.assertEqual(other.names, {"web"})
        self.assertEqual([item["function"]["name"] for item in other.schemas], ["web"])


class ToolSelectionTests(unittest.TestCase):
    def test_only_executed_calls_enter_duplicate_history(self) -> None:
        run = AgentRun(messages=[])
        first = LLMToolCall(id="one", name="web", arguments='{"query":"earnings"}')
        duplicate = LLMToolCall(id="two", name="web", arguments=first.arguments)
        metrics = {}

        def select(calls):
            return select_fresh_tool_calls(
                run, calls, available_tool_names={"web"}, metrics=metrics,
            )

        self.assertEqual([first], select([first, duplicate]))
        self.assertEqual(set(), run.seen_tool_signatures)
        # A call skipped by the budget remains eligible on a later turn.
        self.assertEqual([first], select([first]))
        record_executable_tool_calls(run, [first])
        self.assertEqual([], select([duplicate]))

    def test_similar_queries_can_refine_dates_and_subjects(self) -> None:
        run = AgentRun(messages=[])
        first = LLMToolCall(id="one", name="web", arguments='{"query":"NVIDIA earnings 2025"}')
        record_executable_tool_calls(run, [first])
        refinement = LLMToolCall(id="two", name="web", arguments='{"query":"NVIDIA earnings 2026"}')
        self.assertEqual([refinement], select_fresh_tool_calls(
            run, [refinement], available_tool_names={"web"}, metrics={},
        ))
