from __future__ import annotations

from types import SimpleNamespace
import unittest

from nycti.chat.model_runner import _reasoning_effort_override
from nycti.chat.orchestrator_support import agent_output_budget
from nycti.chat.run_state import AgentBudget, AgentRun, AnswerPlan, AnswerProfile


class PostToolPolicyTests(unittest.TestCase):
    def test_grounded_reasoning_stays_at_configured_effort_after_successful_tool(self) -> None:
        run = _run(AnswerProfile.GROUNDED, override=None)

        self.assertIsNone(_reasoning_effort_override(run))

        run.attempted_tools.add("web")
        self.assertIsNone(_reasoning_effort_override(run))

        run.successful_tools.add("web")
        self.assertIsNone(_reasoning_effort_override(run))

    def test_deep_reasoning_stays_high_after_successful_tool(self) -> None:
        run = _run(AnswerProfile.DEEP, override="high")
        run.successful_tools.add("deep_research")

        self.assertEqual("high", _reasoning_effort_override(run))

    def test_grounded_post_tool_budget_keeps_high_reasoning_reserve(self) -> None:
        budget = agent_output_budget(
            SimpleNamespace(max_completion_tokens=700), answer_profile=AnswerProfile.GROUNDED,
            hidden_reasoning_effort="high",
        )
        self.assertEqual(4096, budget.reply_tokens)
        self.assertEqual(6144, budget.tool_followup_tokens)
        self.assertEqual(6144, budget.final_tokens)


def _run(profile: AnswerProfile, *, override: str | None) -> AgentRun:
    budget = AgentBudget()
    return AgentRun(
        messages=[],
        budget=budget,
        answer_plan=AnswerPlan(
            profile=profile,
            eligible_tool_names=frozenset(),
            budget=budget,
            reasoning_effort_override=override,
        ),
    )


if __name__ == "__main__":
    unittest.main()
