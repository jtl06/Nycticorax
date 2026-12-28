import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nycti.chat.contracts import AgentBudget, AnswerPlan, AnswerProfile
from nycti.chat.run_state import AgentRun
from nycti.chat.tool_io import RequestScope, ToolStatus
from tool_fakes import RecordingTools, chat_turn, reply_to, tool_outcome
from nycti.chat.tool_plan import plan_tool_batch
from nycti.chat.tool_flow import ToolSession
from nycti.llm.tool_calls import LLMToolCall


class ToolSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_evidence_pauses_only_web_for_one_turn_and_not_deep_mode(self):
        from nycti.chat.tool_runner import ToolRunner
        from nycti_benchmarks.fixtures import LiveBenchmarkFixtureExecutor

        for profile in (AnswerProfile.GROUNDED, AnswerProfile.DEEP):
            plan = AnswerPlan(profile, frozenset({"web", "url_extract"}), AgentBudget())
            run = AgentRun(messages=[], answer_plan=plan, metrics={})
            session = ToolSession(run=run, runner=ToolRunner(LiveBenchmarkFixtureExecutor()),
                                  scope=RequestScope(user_id=1), progress=None)
            for i, query in enumerate(("Kestrel Forge", "Kestrel Forge listing")):
                await session.handle(chat_turn("", LLMToolCall(str(i), "web", '{"query":"%s"}' % query)))
            self.assertEqual(profile == AnswerProfile.DEEP, "web" in session.names)
            self.assertIn("url_extract", session.names)
            await session.handle(chat_turn("", LLMToolCall("doc", "url_extract",
                                                         '{"url":"https://bench.nycti.invalid/filings/kf"}')))
            self.assertEqual(plan.eligible_tool_names, session.names)
            self.assertEqual("ok", run.outcomes[-1].result.status)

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

    async def test_mixed_batch_accounts_for_every_call_but_only_spends_on_the_admitted_read(self):
        plan = AnswerPlan(AnswerProfile.GROUNDED, frozenset({"web", "deep_research"}), AgentBudget(max_tool_calls=1))
        run = AgentRun(messages=[], answer_plan=plan, budget=plan.budget, metrics={})
        runner = RecordingTools(lambda call: reply_to(call, "verified"))
        session = ToolSession(run=run, runner=runner, scope=RequestScope(user_id=1), progress=None)
        calls = [
            LLMToolCall("save", "watchlist", '{"action":"reset"}'),
            LLMToolCall("deep", "deep_research", "{}"),
            LLMToolCall("read", "web", '{"query":"earnings"}'),
            LLMToolCall("dup", "web", '{ "query": "earnings" }'),
        ]

        await session.handle(chat_turn("", *calls))

        self.assertEqual([calls[2]], runner.calls)
        self.assertEqual((1, 1, 0), (run.tool_calls, run.tool_cost_units, run.deep_research_calls))
        self.assertCountEqual([call.id for call in calls], [m["tool_call_id"] for m in run.messages if m["role"] == "tool"])
        self.assertEqual(1, run.metrics["unauthorized_tool_call_count"])
        self.assertEqual(1, run.metrics["duplicate_tool_call_count"])
        self.assertEqual({"web"}, run.successful_tools)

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
        valid = tool_outcome(call.id, call.name, call.arguments, ToolStatus.OK, "evidence", receipt="AMD", terminal=True)
        wrong = tool_outcome(call.id, call.name, '{"symbols":["MU"]}', ToolStatus.OK, "private", receipt="MU", terminal=True)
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
            selection = plan_tool_batch(run, calls, {"market_report", "watchlist"})
            self.assertEqual(selection.executable, (save,))
            self.assertEqual([call for call, _ in selection.skipped], [report])
            self.assertEqual(selection.cost_units, 1)

    def test_only_executed_calls_enter_duplicate_history(self) -> None:
        run = AgentRun(messages=[])
        first = LLMToolCall(id="one", name="web", arguments='{"query":"earnings"}')
        duplicate = LLMToolCall(id="two", name="web", arguments=first.arguments)
        batch = plan_tool_batch(run, [first, duplicate], {"web"})
        self.assertEqual((first,), batch.executable)
        self.assertEqual(duplicate, batch.rejected[0][0])
        self.assertFalse(run.tool_attempts)
        self.assertFalse(run.messages)
        # Planning has no effects until dispatch reserves a batch.
        self.assertEqual((first,), plan_tool_batch(run, [first], {"web"}).executable)
        batch.reserve(run)
        self.assertFalse(plan_tool_batch(run, [duplicate], {"web"}).executable)

    def test_only_transient_read_errors_allow_one_new_attempt(self):
        for name, retryable, invalid, allowed in (
            ("web", True, False, True), ("web", False, False, False), ("web", True, True, False),
            ("report_issue", True, False, False), ("watchlist", True, False, False),
        ):
            with self.subTest(name=name, retryable=retryable, invalid=invalid):
                run = AgentRun(messages=[])
                error = tool_outcome("a", name, "{}", ToolStatus.ERROR, "failed", retryable=retryable,
                                     input_rejected=invalid)
                plan_tool_batch(run, [error.call], {name}).reserve(run)
                run.record_outcome(error)
                second = LLMToolCall("b", name, "{}")
                third = LLMToolCall("c", name, "{}")
                batch = plan_tool_batch(run, [second, third], {name})
                self.assertEqual((second,) if allowed else (), batch.executable)
                if allowed:
                    batch.reserve(run)
                    self.assertEqual((2, 2), (run.tool_calls, run.tool_cost_units))
                    self.assertFalse(plan_tool_batch(run, [third], {name}).executable)

    def test_only_one_changed_input_after_preflight_rejection_never_after_uncertain_write(self):
        name = "profile_update"
        for rejected in (False, True):
            run = AgentRun(messages=[])
            first = tool_outcome("a", name, "{}", ToolStatus.ERROR, "failed", input_rejected=rejected,
                                 retryable=not rejected)
            plan_tool_batch(run, [first.call], {name}).reserve(run)
            run.record_outcome(first)
            self.assertFalse(plan_tool_batch(run, [first.call], {name}).executable)
            second = tool_outcome("b", name, '{"old_text":"one"}', ToolStatus.ERROR, "invalid", input_rejected=True)
            third = LLMToolCall("c", name, '{"old_text":"two"}')
            batch = plan_tool_batch(run, [second.call, third], {name})
            self.assertEqual((second.call,) if rejected else (), batch.executable)
            if rejected:
                batch.reserve(run)
                run.record_outcome(second)
                self.assertFalse(plan_tool_batch(run, [third], {name}).executable)

    def test_feedback_is_recorded_once_even_if_arguments_change(self):
        run = AgentRun(messages=[])
        calls = [LLMToolCall(str(i), "report_issue", f'{{"reason":"issue {i}"}}') for i in range(3)]
        first = plan_tool_batch(run, calls[:2], {"report_issue"})
        self.assertEqual((calls[0],), first.executable)
        first.reserve(run)
        second = plan_tool_batch(run, calls[2:], {"report_issue"})
        self.assertFalse(second.executable)
        self.assertEqual([(calls[1], "duplicate_tool_call_count"), (calls[2], "duplicate_tool_call_count")],
                         [(call, metric) for call, _, metric in first.rejected + second.rejected])

    def test_rejected_ambiguous_payload_does_not_block_a_valid_correction(self):
        run = AgentRun(messages=[])
        ambiguous = LLMToolCall("bad", "watchlist", '{"action":"get","action":"reset","finish":true}')
        valid = LLMToolCall("ok", "watchlist", '{"action":"reset","finish":true}')
        duplicate = LLMToolCall("again", "watchlist", '{ "finish": true, "action": "reset" }')
        plan_tool_batch(run, [ambiguous], {"watchlist"}).reserve(run)
        self.assertEqual((valid,), plan_tool_batch(run, [valid, duplicate], {"watchlist"}).executable)
        self.assertNotIn("reset", str(run.tool_attempts))

    def test_similar_queries_can_refine_dates_and_subjects(self) -> None:
        run = AgentRun(messages=[])
        first = LLMToolCall(id="one", name="web", arguments='{"query":"NVIDIA earnings 2025"}')
        plan_tool_batch(run, [first], {"web"}).reserve(run)
        refinement = LLMToolCall(id="two", name="web", arguments='{"query":"NVIDIA earnings 2026"}')
        self.assertEqual((refinement,), plan_tool_batch(run, [refinement], {"web"}).executable)
