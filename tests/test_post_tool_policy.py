from __future__ import annotations

from types import SimpleNamespace
import unittest

from nycti.chat.model_runner import _reasoning_effort_override
from nycti.chat.orchestrator_support import agent_output_budget
from nycti.chat.run_state import AgentBudget, AgentRun, AnswerPlan, AnswerProfile


class PostToolPolicyTests(unittest.TestCase):
    def test_reasoning_effort_is_stable_across_tool_progress(self) -> None:
        # (name, profile, plan override, ordered (tool-set attribute, tool) steps, expected effort)
        cases = (
            ("grounded_stays_configured", AnswerProfile.GROUNDED, None,
             (("attempted_tools", "web"), ("successful_tools", "web")), None),
            ("deep_stays_high", AnswerProfile.DEEP, "high",
             (("successful_tools", "deep_research"),), "high"),
        )
        for name, profile, override, steps, expected in cases:
            with self.subTest(name):
                run = _run(profile, override=override)
                if expected is None:
                    self.assertIsNone(_reasoning_effort_override(run), "before tools")
                for attribute, tool_name in steps:
                    getattr(run, attribute).add(tool_name)
                    self.assertEqual(expected, _reasoning_effort_override(run), f"after {attribute}")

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
