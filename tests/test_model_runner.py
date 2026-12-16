import asyncio
from dataclasses import replace
from types import SimpleNamespace
import unittest

from llm_fakes import chat_completion, make_client, respond, with_fallback
from nycti.chat.model_runner import call_agent_model
from nycti.chat.execution_plan import agent_output_budget
from nycti.chat.contracts import AnswerProfile
from nycti.chat.run_state import AgentRun
from nycti.chat.tool_eligibility import select_answer_plan
from nycti.chat.tool_plan import plan_tool_batch
from nycti.llm.tool_calls import LLMToolCall
from tool_fakes import ScriptedModel, chat_turn, reply_to


class ModelRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_effort_remains_stable_after_tool_calls(self):
        for profile, expected in ((AnswerProfile.GROUNDED, None), (AnswerProfile.DEEP, "high"), (AnswerProfile.QUICK, "low")):
            with self.subTest(profile=profile):
                plan = select_answer_plan(request_text="compare", guild_id=1, depth_override=profile)
                run = AgentRun(messages=[], answer_plan=plan)
                client = ScriptedModel(chat_turn("a"), chat_turn("b"), chat_turn("c"))
                tool = LLMToolCall("1", "deep_research" if profile == AnswerProfile.DEEP else "web", "{}")
                for step in ("initial", "attempted", "complete"):
                    if step == "attempted":
                        plan_tool_batch(run, [tool], {tool.name}).reserve(run)
                    elif step == "complete":
                        run.record_outcome(reply_to(tool, "evidence"))
                    await call_agent_model(
                        llm_client=client, run=run, chat_model="test", feature="chat_reply", max_tokens=100,
                        temperature=0.4, tools=None, timeout_seconds=1, messages=run.messages,
                    )
                self.assertEqual([expected] * 3, [call["reasoning_effort_override"] for call in client.calls])

    def test_grounded_post_tool_budget_keeps_high_reasoning_reserve(self):
        budget = agent_output_budget(
            SimpleNamespace(max_completion_tokens=700), answer_profile=AnswerProfile.GROUNDED,
            hidden_reasoning_effort="high",
        )
        self.assertEqual((4096, 6144, 6144), (budget.reply_tokens, budget.tool_followup_tokens, budget.final_tokens))

    async def test_slow_primary_leaves_time_for_fallback(self):
        # The production SDK transport enforces the per-attempt deadline over offline SDK pools.
        client = make_client(openai_chat_model="gpt-5.6-primary", openai_memory_model="gpt-5.6-primary",
                             **with_fallback())
        client.primary.provider_capabilities = replace(client.provider_capabilities, request_timeout_seconds=0.02)
        cancelled = asyncio.Event()

        async def slow_primary(**kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        client.primary.client.responses.create = slow_primary
        client.fallback_client.client.chat.completions.create = respond(
            chat_completion("A grounded answer.", usage=(5, 5, 10)),
        )
        run = AgentRun(messages=[{"role": "user", "content": "market report"}])
        metrics = {}
        run.metrics = metrics
        turn = await call_agent_model(
            llm_client=client, run=run, chat_model="gpt-5.6-primary", feature="chat_reply",
            max_tokens=100, temperature=0.4, tools=None, timeout_seconds=0.5,
            messages=run.messages,
        )
        self.assertEqual("A grounded answer.", turn.text)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(["error", "ok"], [a.status for a in turn.provider_attempts])
        self.assertGreaterEqual(turn.provider_attempts[0].request_ms, 10)
        self.assertEqual(2, metrics["provider_attempt_count"])
        self.assertEqual(1, run.model_turns)

    async def test_user_cancellation_records_time_without_recovery(self):
        entered = asyncio.Event()

        async def pending(**kwargs):
            entered.set()
            await asyncio.Event().wait()

        metrics = {}
        run = AgentRun(messages=[], metrics=metrics)
        task = asyncio.create_task(call_agent_model(
            llm_client=SimpleNamespace(complete_chat_turn=pending), run=run,
            chat_model="test", feature="chat_reply", max_tokens=100, temperature=0.4,
            tools=None, timeout_seconds=10, messages=run.messages,
        ))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual("cancelled", run.step_records[-1].status)
        self.assertEqual(1, metrics["chat_cancelled_turn_count"])
        self.assertIn("chat_llm_ms", metrics)
        self.assertNotIn("chat_provider_failure_count", metrics)
        self.assertEqual(0, run.model_turns)
