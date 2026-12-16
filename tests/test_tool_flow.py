import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nycti.chat.run_state import AgentBudget, AgentRun, AnswerPlan, AnswerProfile, RequestScope, ToolStatus
from tool_fakes import tool_outcome
from nycti.chat.tool_budget import select_tool_calls_for_run
from nycti.chat.tool_flow import ToolSession, select_fresh_tool_calls
from nycti.llm.tool_calls import LLMToolCall


class ToolSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_budget_exhaustion_only_restricts_the_request_that_spent_it(self):
        plan = AnswerPlan(AnswerProfile.GROUNDED, frozenset({"web"}), AgentBudget(max_tool_calls=1))
        runner = AsyncMock()

        def session():
            return ToolSession(
                run=AgentRun(messages=[], answer_plan=plan, budget=plan.budget), runner=runner,
                scope=RequestScope(user_id=3, guild_id=1, channel_id=2, source_message_id=4), progress=None,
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

    async def test_ambiguous_ids_block_side_effects_and_do_not_corrupt_the_transcript(self):
        for ids in [("same", "same"), ("", "valid"), ("  ", "valid"), (1, "valid")]:
            with self.subTest(ids=ids):
                run = AgentRun(messages=[], answer_plan=AnswerPlan(
                    AnswerProfile.GROUNDED, frozenset({"watchlist"}), AgentBudget(),
                ))
                runner = AsyncMock()
                session = ToolSession(run=run, runner=runner, scope=RequestScope(user_id=1), progress=None)
                await session.handle(SimpleNamespace(tool_calls=[
                    LLMToolCall(ids[0], "watchlist", '{"action":"reset"}'),
                    LLMToolCall(ids[1], "watchlist", '{"action":"get"}'),
                ]))
                runner.run.assert_not_awaited()
                self.assertEqual([m["role"] for m in run.messages], ["user"])
                self.assertEqual(run.corrections, 1)

    async def test_receipts_must_match_the_exact_call_unambiguously(self):
        call = LLMToolCall("report", "market_report", '{"symbols":["AMD"]}')
        valid = tool_outcome(call.id, call.name, call.arguments, ToolStatus.OK, "evidence", direct_reply="AMD", terminal=True)
        wrong = tool_outcome(call.id, call.name, '{"symbols":["MU"]}', ToolStatus.OK, "private", direct_reply="MU", terminal=True)
        for receipts in ([wrong], [valid, wrong], [valid, valid]):
            with self.subTest(receipts=receipts):
                run = AgentRun(messages=[], metrics={}, answer_plan=AnswerPlan(
                    AnswerProfile.GROUNDED, frozenset({call.name}), AgentBudget(),
                ))
                session = ToolSession(
                    run=run, runner=SimpleNamespace(run=AsyncMock(return_value=receipts)),
                    scope=RequestScope(user_id=1), progress=None,
                )
                self.assertFalse(await session.handle(SimpleNamespace(text="", tool_calls=[call])))
                self.assertEqual((1, {"market_report"}), (run.tool_calls, run.attempted_tools))
                self.assertFalse(run.outcomes)
                self.assertFalse(run.successful_tools)
                self.assertEqual(len(receipts), run.metrics["invalid_tool_outcome_count"])
                self.assertEqual(1, run.metrics["missing_tool_outcome_count"])
                self.assertNotIn("private", str(run.messages))


class ToolSelectionTests(unittest.TestCase):
    def test_one_remaining_slot_goes_to_edit_before_dependent_report(self) -> None:
        run = AgentRun(messages=[], budget=AgentBudget(max_tool_calls=1))
        report = LLMToolCall("report", "market_report", "{}")
        save = LLMToolCall("save", "watchlist", '{"action":"reset"}')
        for calls in ([report, save], [save, report]):
            selection = select_tool_calls_for_run(calls, run)
            self.assertEqual(selection.executable, (save,))
            self.assertEqual([call for call, _ in selection.skipped], [report])
            self.assertEqual(selection.cost_units, 1)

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
        self.assertFalse(run.tool_attempts)
        # A call skipped by the budget remains eligible on a later turn.
        self.assertEqual([first], select([first]))
        select_tool_calls_for_run([first], run).reserve(run)
        self.assertEqual([], select([duplicate]))

    def test_only_transient_read_errors_allow_one_new_attempt(self):
        for name, retryable, invalid, allowed in (
            ("web", True, False, True), ("web", False, False, False), ("web", True, True, False),
            ("report_issue", True, False, False), ("watchlist", True, False, False),
        ):
            with self.subTest(name=name, retryable=retryable, invalid=invalid):
                run = AgentRun(messages=[])
                error = tool_outcome("a", name, "{}", ToolStatus.ERROR, "failed", retryable=retryable,
                                     metrics={"invalid_tool_arguments_count": int(invalid)})
                select_tool_calls_for_run([error.call], run).reserve(run)
                run.record_outcome(error)
                second = LLMToolCall("b", name, "{}")
                third = LLMToolCall("c", name, "{}")
                options = dict(available_tool_names={name}, metrics={})
                self.assertEqual([second] if allowed else [], select_fresh_tool_calls(run, [second, third], **options))
                if allowed:
                    select_tool_calls_for_run([second], run).reserve(run)
                    self.assertEqual((2, 2), (run.tool_calls, run.tool_cost_units))
                    self.assertFalse(select_fresh_tool_calls(run, [third], **options))

    def test_feedback_is_recorded_once_even_if_arguments_change(self):
        run = AgentRun(messages=[])
        calls = [LLMToolCall(str(i), "report_issue", f'{{"reason":"issue {i}"}}') for i in range(3)]
        options = dict(available_tool_names={"report_issue"}, metrics={})
        first = select_fresh_tool_calls(run, calls[:2], **options)
        self.assertEqual(calls[:1], first)
        select_tool_calls_for_run(first, run).reserve(run)
        self.assertFalse(select_fresh_tool_calls(run, calls[2:], **options))
        self.assertEqual(2, options["metrics"]["duplicate_tool_call_count"])
        self.assertEqual(["1", "2"], [m["tool_call_id"] for m in run.messages])

    def test_rejected_ambiguous_payload_does_not_block_a_valid_correction(self):
        run = AgentRun(messages=[])
        ambiguous = LLMToolCall("bad", "watchlist", '{"action":"get","action":"reset","finish":true}')
        valid = LLMToolCall("ok", "watchlist", '{"action":"reset","finish":true}')
        duplicate = LLMToolCall("again", "watchlist", '{ "finish": true, "action": "reset" }')
        select_tool_calls_for_run([ambiguous], run).reserve(run)
        self.assertEqual([valid], select_fresh_tool_calls(
            run, [valid, duplicate], available_tool_names={"watchlist"}, metrics={},
        ))
        self.assertNotIn("reset", str(run.tool_attempts))

    def test_similar_queries_can_refine_dates_and_subjects(self) -> None:
        run = AgentRun(messages=[])
        first = LLMToolCall(id="one", name="web", arguments='{"query":"NVIDIA earnings 2025"}')
        select_tool_calls_for_run([first], run).reserve(run)
        refinement = LLMToolCall(id="two", name="web", arguments='{"query":"NVIDIA earnings 2026"}')
        self.assertEqual([refinement], select_fresh_tool_calls(
            run, [refinement], available_tool_names={"web"}, metrics={},
        ))
