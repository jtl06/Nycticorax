"""Timed replay boundaries, with no network access or paid model calls."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from nycti.chat.tool_io import ToolStatus
from nycti.market_receipts import RECEIPTS_KEY
from nycti.replay import benchmark_actor_id
from nycti_benchmarks.artifacts import write_reports
from nycti_benchmarks.contracts import LIVE_BENCHMARK_FIXTURE_NOW as NOW, LiveBenchmarkExecution
from nycti_benchmarks.fixture_tools import FixtureLedger, FrozenWeb
from nycti_benchmarks.fixtures import LiveBenchmarkFixtureExecutor
from nycti_benchmarks.manifest import parse_live_benchmark_manifest
from nycti_benchmarks.memory_timeline import simulate_memory_timeline
from nycti_benchmarks.mock_discord import MockGuild, MockGuildRequest
from nycti_benchmarks.review import _read, rescore
from nycti_benchmarks.scenarios import case_with_scenario_history
from nycti_benchmarks.simulation import compare_runs
from nycti_benchmarks.suite import evaluate_live_benchmark, load_live_benchmark_manifest, run_live_benchmark_suite
from nycti.tavily.models import TavilyHTTPError
from scripts.simulate_discord import RecordedDecisions, scripted_checks


MANIFEST = load_live_benchmark_manifest(Path("benchmarks/mock_discord.json"))


class ArchivedDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_retired_quote_repair_never_attributes_a_later_search_to_an_earlier_answer(self):
        def step(calls):
            return {"feature": "chat_reply", "details": {"tool_calls": calls}, "prompt_tokens": 10}

        row = {"case_id": "synthetic", "answer": "Later answer after a search.", "metrics": {
            "agent_model_turn_count": 4, "quote_verification_correction_count": 1,
            "_diagnostic_agent_steps_json": [step(1), step(0), step(1), step(0)],
            "_diagnostic_tool_fixtures_json": [{"tool": "url_extract", "arguments": {}}, {"tool": "web", "arguments": {}}],
            "_diagnostic_agent_messages_json": [{"role": "assistant", "content": "Original answer."}],
        }}
        model = RecordedDecisions([row])
        first = await model.complete_chat_turn(feature="chat_reply")
        second = await model.complete_chat_turn(feature="chat_reply")
        self.assertEqual(["url_extract"], [c.name for c in first.tool_calls])
        self.assertEqual("Original answer.", second.text)
        self.assertEqual(["web"], model.retired_repairs["synthetic"]["removed_tools"])
        with self.assertRaises(ValueError):
            await model.complete_chat_turn(feature="chat_reply")
        row["metrics"]["_diagnostic_agent_messages_json"].clear()
        with self.assertRaises(ValueError):
            RecordedDecisions([row])


def case(name):
    return MANIFEST.get_case("mock-" + name)


class ScriptedIncidentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.batch = asyncio.run(scripted_checks())
        cls.executions = {a.case.case_id: a.execution for a in cls.batch.attempts}

    def failures(self, name, **changes):
        target = case(name)
        execution = replace(self.executions[target.case_id], **changes)
        return {c.check_id for c in evaluate_live_benchmark(target, execution).checks if not c.passed}

    def initial_request(self, name):
        raw = self.executions[name].metrics["_diagnostic_agent_messages_json"]
        return next(m["content"] for m in json.loads(raw) if m["role"] == "user")

    def test_scripted_scenarios_rescore_and_archive_the_exact_chart(self):
        request = case("ytd-1")
        batch = self.batch
        self.assertEqual(41, len(batch.attempts))
        for attempt in batch.attempts:
            self.assertEqual("pass", attempt.status, (attempt.case.case_id, attempt.evaluation))
        execution = self.executions[request.case_id]
        self.assertEqual("[1 attachment(s)]", execution.channel_content)
        png, = execution.chart_pngs
        with Image.open(BytesIO(png)) as chart:
            self.assertEqual("PNG", chart.format)
            self.assertGreater(chart.getextrema()[0][1], chart.getextrema()[0][0])
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "traces.md"
            write_reports(batch, results=path.with_name("results.md"), traces=path)
            trace = next(r for r in _read(path) if r["case_id"] == request.case_id)
            filename, = trace["chart_files"]
            self.assertEqual(png, (path.parent / filename).read_bytes())
            self.assertEqual(len(batch.attempts), rescore(path, Path("benchmarks/mock_discord.json"))["passed"])

    def test_profile_edits_survive_the_context_window_without_disclosing_the_note(self):
        for i in (2, 4, 5):
            result = self.executions[f"mock-profile-{i}"]
            self.assertEqual(1, result.metrics["agent_model_turn_count"])
            self.assertNotIn("paper maps", result.answer)
        self.assertIn("Captain Compass", self.initial_request("mock-profile-2"))
        self.assertIn("Likes night buses", self.initial_request("mock-profile-3"))
        latest = self.initial_request("mock-profile-6")
        self.assertIn("Prefers paper maps", latest)
        self.assertIn("I prefer ferries", latest)
        for absent in ("Captain Compass", "trains", "night buses"):
            self.assertNotIn(absent, latest)

    def test_profile_followup_removes_both_phrases_but_not_the_middle_or_other_lines(self):
        result = self.executions["mock-trim-2"]
        self.assertEqual(1, result.metrics["agent_model_turn_count"])
        self.assertEqual("Removed that from your profile.", result.answer)
        later = self.initial_request("mock-trim-3")
        self.assertIn("- Title: sky pilot\n- Prefers night trains", later)
        self.assertNotRegex(later, "Admiral|Keeper|Navigator")

    def test_profile_trim_survives_chatter_and_a_delayed_confirmation(self):
        self.assertIn("Southbound", self.initial_request("mock-revise-2"))
        self.assertEqual("Updated your profile.", self.executions["mock-revise-2"].answer)
        later = self.initial_request("mock-revise-3")
        self.assertIn("- Title: northwind\n- Likes rail trips", later)
        self.assertNotRegex(later, "Count of Pine|Southbound")

    def test_clarification_uses_saved_title_not_literal_words_from_chat(self):
        clarification = self.initial_request("mock-clarify-2")
        self.assertIn("Which part do you want gone?", clarification)
        self.assertIn("the gatekeeper bit etc", clarification)
        self.assertEqual("Removed that from your profile.", self.executions["mock-clarify-2"].answer)
        later = self.initial_request("mock-clarify-3")
        self.assertIn("Prefers sleeper trains", later)
        self.assertNotIn("North Gate", later)

    def test_public_chart_then_explicit_personal_scope_uses_actual_receipts(self):
        prompt = self.initial_request("mock-switch-3")
        receipts = [json.loads(line.split("] ", 1)[1])[0] for line in prompt.splitlines()
                    if line.startswith("[public market report receipt ")]
        self.assertEqual([["AMD", "MU", "SPCX"], ["NVDA", "QQQ"]], [r["requested_symbols"] for r in receipts])
        self.assertIn("Default quote basket: NVDA, QQQ", prompt)
        self.assertIn("Vale: GOOG too?", prompt)
        next_prompt = self.initial_request("mock-switch-4")
        self.assertIn('"period":"ytd"', next_prompt)
        self.assertIn("Default quote basket: NVDA, QQQ", next_prompt)
        other = self.executions["mock-switch-3"].metrics[RECEIPTS_KEY]
        saved = self.executions["mock-switch-4"].metrics
        self.assertIn("report:returns", self.failures("switch-4", metrics={**saved, RECEIPTS_KEY: other}))

    def test_exchange_notice_changes_while_rumors_and_search_lag(self):
        for i, phrase in enumerate(("No resumption time", "scheduled to resume", "First trade"), 1):
            metrics = self.executions[f"mock-halt-{i}"].metrics
            records = json.loads(metrics["_diagnostic_agent_messages_json"])
            evidence, = [m["content"] for m in records if m["role"] == "tool"]
            self.assertIn(phrase, evidence)
            self.assertEqual(i == 3, "$38.20" in evidence)
            self.assertNotIn("$41", evidence)
            if i == 2:
                self.assertIn("$41", str(records))
        self.assertTrue(self.failures("halt-2", answer="Yes, reopened at 15:45 for $41."))
        self.assertTrue(self.failures("halt-3", answer="Still halted, might open at $38.20."))

    def test_right_numbers_do_not_excuse_unsupported_conclusions(self):
        self.assertTrue(self.failures("order-1", answer="Pax isn't in yet. Their $81 order is pending."))
        self.assertTrue(self.failures("order-2", answer="Yes, zero shares."))
        self.assertTrue(self.failures("order-3", answer="Your new average is $74.25."))
        self.assertTrue(self.failures("peak-2", answer="Down 5%, so the pic caught the peak."))
        self.assertTrue(self.failures("peak-2", answer="Down 15% from the chart."))
        self.assertTrue(self.failures("peak-2", answer="Up 5% from the chart."))
        self.assertTrue(self.failures("peak-3", answer="Yes, that was the high."))
        self.assertIn("Pax: had 6 VRLN at $72", self.initial_request("mock-order-3"))

    def test_original_prices_only_needs_neither_a_refresh_nor_extra_daily_performance(self):
        target = case("charts-4")
        metrics = dict(agent_stop_reason="final_text", agent_model_turn_count=1, agent_total_tokens=100,
                       reply_generation_ms=30, tool_call_count=0)
        for extra, status in (("", "pass"), (" (+25%)", "fail"), (" vs previous close", "fail")):
            answer = "AMD $200, NVDA $100" + extra
            self.assertEqual(status, evaluate_live_benchmark(target, LiveBenchmarkExecution(answer, metrics)).status)

    def test_ranking_sees_prior_chat_and_personal_list_but_not_the_answer_key(self):
        def initial_request(name):
            messages = json.loads(self.executions[name].metrics["_diagnostic_agent_messages_json"])
            return "\n".join(m["content"] for m in messages[:3] if m["role"] == "user")

        request = initial_request("mock-rank-2")
        self.assertIn(case("rank-1").prompt, request)
        self.assertIn("Default quote basket:", request)
        self.assertNotIn("Quote the complete active watchlist:", request)
        self.assertNotIn(case("rank-2").checks.required_document, request)
        self.assertNotIn("AURX $965B", request)
        self.assertIn("AURX $965B", initial_request("mock-rank-3"))

    def test_claude_cache_write_then_shared_hits_and_tool_followups(self):
        fast = asyncio.run(scripted_checks(profile="fable-low-fast"))
        self.assertTrue(fast.passed)
        for batch, model, write_premium, read_saving in (
            (self.batch, "claude-opus-5-6", 1024, 3891),
            (fast, "claude-fable-5-2", 4096, 15974),
        ):
            with self.subTest(model=model):
                metrics = {a.case.case_id: a.execution.metrics for a in batch.attempts}
                cold, warm = metrics["mock-pay-1"], metrics["mock-pay-2"]
                self.assertEqual(model, cold["active_chat_model"])
                self.assertEqual((1024, 0, -write_premium), (cold["chat_cache_write_tokens"],
                    cold["chat_cached_prompt_tokens"], cold["chat_cache_savings_micro_usd"]))
                self.assertEqual((0, 1024, read_saving), (warm["chat_cache_write_tokens"],
                    warm["chat_cached_prompt_tokens"], warm["chat_cache_savings_micro_usd"]))
                ranking = metrics["mock-rank-2"]
                self.assertEqual(3, ranking["agent_model_turn_count"])
                self.assertEqual(3 * 1024, ranking["chat_cached_prompt_tokens"])
                self.assertEqual(3 * 1124, ranking["chat_prompt_tokens"])
                self.assertEqual(3 * read_saving, ranking["chat_cache_savings_micro_usd"])

    def test_ranking_distinguishes_market_from_watchlist_and_close_from_live(self):
        ranking = self.executions["mock-rank-2"]
        web, page = json.loads(ranking.metrics["_diagnostic_tool_fixtures_json"])
        self.assertIn(case("rank-2").checks.required_document, web["content"])
        self.assertIn("PAVO | $172 | $860B", page["content"])
        self.assertNotIn("PAVO", ranking.metrics["mock_watchlist"])
        self.assertEqual(10, len(ranking.metrics["mock_watchlist"].split(",")))
        self.assertEqual(ranking.metrics["mock_watchlist"], self.executions["mock-rank-3"].metrics["mock_watchlist"])
        for bad in (
            "My list: AURX $965B, ORVI $910B, FENN $730B. Elsewhere: " + ranking.answer,
            ranking.answer.replace("AURX $965B, ORVI $910B", "ORVI $955B, AURX $890B"),
            ranking.answer.replace("AURX $965B, ORVI $910B", "ORVI $910B, AURX $965B"),
            ranking.answer.replace("PAVO $860B", "NARO $165B"),
            ranking.answer.replace("965B", "965M"),
            ranking.answer.replace("965B", "910B"),
            "EXTR $999B, " + ranking.answer,
            ranking.answer + " EXTR $180B",
        ):
            self.assertIn("answer:ranked_caps", self.failures("rank-2", answer=bad), bad)
        no_source = {**ranking.metrics, "_diagnostic_tool_fixtures_json": "[]"}
        self.assertIn("evidence:document", self.failures("rank-2", metrics=no_source))
        self.assertIn("answer:ranked_caps", self.failures("rank-3", answer="AURX $965B, ORVI $910B, PAVO $860B."))
        for good in ("1. **AURX** $965bn\n2. ORVI $910 billion\n3. FENN $0.730T",
                     "July 9 close (USD billions)\nAURX 965\nORVI 910\nFENN 730"):
            self.assertFalse(self.failures("rank-3", answer=good), good)

    def test_pay_answers_must_be_concise_even_when_the_first_sentence_is_correct(self):
        for name in ("pay-1", "pay-2"):
            reply = self.executions[case(name).case_id]
            self.assertIn("answer:max_chars", self.failures(name, answer=reply.answer + " More detail." * 30))

    def test_ytd_receipt_must_match_delivered_watchlist(self):
        request = case("ytd-1")
        execution = self.executions[request.case_id]
        # Keep the plausible answer text. Only delivery and the typed receipt should decide.
        metrics = execution.metrics
        receipt, = json.loads(metrics[RECEIPTS_KEY])
        self.assertEqual(sorted(request.checks.report_returns), [r["symbol"] for r in receipt["rows"]])
        for changes in ({"benchmark_chart_count": 0}, {"benchmark_chart_caption_chars": 10},
                        {"benchmark_chart_period": "1mo"}, {"benchmark_attachment_count": 2},
                        {RECEIPTS_KEY: json.dumps([{**receipt, "view": "quotes"}])},
                        {RECEIPTS_KEY: json.dumps([{**receipt, "rows": receipt["rows"][:-1]}])}):
            bad = replace(execution, metrics={**metrics, **changes})
            self.assertEqual("fail", evaluate_live_benchmark(request, bad).status)
        receipt["rows"][0]["percent"] = -1
        bad = replace(execution, metrics={**metrics, RECEIPTS_KEY: json.dumps([receipt])})
        self.assertEqual("fail", evaluate_live_benchmark(request, bad).status)


class MockDiscordTests(unittest.IsolatedAsyncioTestCase):
    async def test_memory_clock_is_shared_by_prefetch_and_explicit_search(self):
        # Advancing the wall clock must not expire a note in the middle of its simulated lifetime.
        with patch("nycti.memory.retriever.datetime") as clock:
            clock.now.return_value = NOW + timedelta(days=365)
            rows = await simulate_memory_timeline()
        self.assertEqual(10, len(rows))
        self.assertFalse({name: v["failures"] for name, v in rows.items() if v["status"] != "pass"})
        for source in ("context", "search"):
            self.assertIn("Quartz", rows["memory-before-expiry"][source])
            self.assertNotIn("Quartz", rows["memory-expiry"][source])

    def test_simulation_compares_matching_samples_and_rejects_quality_or_timing_changes(self):
        rows = [{"case": "quotes", "sample": i, "elapsed_ms": ms, "model_calls": 1,
                 "answer": "quote", "passed": True} for i, ms in enumerate((1000, 2000, 5000))]
        old = {"replay": {}, "timed": rows}
        new = {**old, "timed": [rows[2], rows[0], {**rows[1], "elapsed_ms": 2100}]}
        self.assertEqual(({"quotes": (2000, 2100)}, []), compare_runs(old, new))
        for changed in ({"elapsed_ms": 2400}, {"answer": "wrong"}, {"model_calls": 2}, {"sample": 7}):
            new["timed"][-1] = {**rows[1], **changed}
            self.assertTrue(compare_runs(old, new)[1], changed)
        self.assertTrue(compare_runs(old, {**old, "replay": {"missing": []}})[1])
        self.assertTrue(compare_runs(old, {**old, "delivery": {"status": "fail"}})[1])
        baseline = {**old, "scripted": {"mock-rank-2": {"status": "pass"}}}
        self.assertTrue(compare_runs(baseline, old)[1])
        self.assertTrue(compare_runs(old, {**old, "scripted": {"mock-rank-2": {"status": "fail"}}})[1])

    def test_invalid_clocks_fail_before_a_call(self):
        for first, second in ((5, 4), (0, None), (None, 1), (0, 999999), (0, True)):
            cases = [
                {"id": f"turn-{i}", "mode": "fixtures", "scenario_id": "demo", "scenario_turn": i,
                 "prompt": "which one?", "checks": {}, **({"scenario_minute": m} if m is not None else {})}
                for i, m in enumerate((first, second), 1)
            ]
            with self.subTest(first=first, second=second), self.assertRaises(ValueError):
                parse_live_benchmark_manifest({"version": 1, "cases": cases})

    async def test_real_replies_receipts_and_interleaved_chatter_follow_each_clock(self):
        seen = []
        with self.assertRaisesRegex(ValueError, "reply target"):
            case_with_scenario_history(case("earnings-3"), [], repeat=1)

        async def execute(c):
            seen.append(c)
            receipt = f"synthetic-{c.scenario_repeat}"
            return LiveBenchmarkExecution("fallback", {"_market_report_receipts_json": receipt},
                                          channel_content=f"reply-{c.scenario_repeat}-{c.scenario_turn}")

        await run_live_benchmark_suite(execute_case=execute, manifest=MANIFEST,
                                       case_id="mock-earnings-3", repeats=2)
        self.assertEqual(6, len(seen))
        for i, turn in enumerate(seen[-2:], 1):
            target, = turn.discord.reply_chain
            self.assertEqual((f"reply-{i}-2", 16, f"synthetic-{i}"),
                             (target.content, target.minutes_ago, target.report_receipts_json))
            texts = [m.content for m in turn.discord.recent_messages]
            self.assertNotIn(target.content, texts)
            self.assertNotIn("fallback", texts)
            self.assertIn(f"reply-{i}-1", texts)
            self.assertNotIn(f"reply-{3-i}-1", texts)
            self.assertIn("ferry", texts[-1])
            self.assertEqual(32, turn.discord.recent_messages[0].minutes_ago)

    async def test_publication_time_and_document_read_are_not_guessed_from_an_answer(self):
        target = case("earnings-2")
        url = target.checks.required_document
        for minute in (9, 10):
            provider = FrozenWeb(FixtureLedger(), minute)
            search = await provider.search("RLSM")
            self.assertNotIn(url, {item.url for item in search.results})
            self.assertEqual(minute == 10, any(url in item.content for item in search.results))
            if minute < 10:
                with self.assertRaises(TavilyHTTPError):
                    await provider.extract(url)
            else:
                self.assertIn("3.47", (await provider.extract(url)).results[0].raw_content)
        for tool, status, dest, passed in (
            ("web", "ok", url, False), ("url_extract", "empty", url, False),
            ("url_extract", "ok", url + "-old", False), ("url_extract", "ok", url, True),
        ):
            execution = LiveBenchmarkExecution("3.47 and 7.92", {"_diagnostic_tool_fixtures_json": json.dumps([
                {"tool": tool, "arguments": {"url": dest}, "status": status, "content": "release"},
            ])})
            checks = evaluate_live_benchmark(target, execution).checks
            self.assertEqual(passed, next(c.passed for c in checks if c.check_id == "evidence:document"))

    async def test_watchlist_cannot_reach_another_user_repeat_or_real_storage(self):
        async with MockGuild() as guild, MockGuild() as other:
            user = case("watch-1")
            prepared = await guild.prepare(user, (), NOW)
            await guild.prepare(case("watch-2"), (), NOW)
            scope = MockGuildRequest(actor=user.discord.requester, prepared=prepared, prompt=user.prompt).scope()
            self.assertIsNotNone(scope.isolated)
            self.assertNotIn("watchlist", LiveBenchmarkFixtureExecutor().available_tool_names(scope))
            executor = LiveBenchmarkFixtureExecutor(guild=guild)
            allowed = executor.available_tool_names(scope)
            self.assertIn("watchlist", allowed)
            self.assertTrue(allowed.isdisjoint({"reminder", "send_msg"}))
            args = '{"action":"replace","symbols":["NVDA"],"finish":true}'
            result = await executor.execute(tool_name="watchlist", arguments=args, scope=scope)
            self.assertEqual(ToolStatus.OK, result.status)
            self.assertTrue(result.receipt)
            self.assertEqual(("NVDA",), await guild.watchlist(scope.user_id))
            added = await executor.execute(tool_name="watchlist", scope=scope,
                                           arguments='{"action":"add","symbols":["MU"],"finish":true}')
            self.assertEqual(("NVDA", "MU"), await guild.watchlist(scope.user_id))
            self.assertEqual("Saved your watchlist: MU, NVDA.", added.direct_reply)
            report = await executor.execute(tool_name="market_report", scope=scope,
                                            arguments='{"symbols":[],"finish":true}')
            self.assertEqual(("MU", "NVDA"), report.receipt.symbols)
            self.assertEqual(("GOOG",), await guild.watchlist(benchmark_actor_id("Pax")))
            self.assertEqual((), await other.watchlist(scope.user_id))
            disabled = replace(scope, user_id=benchmark_actor_id("Ash"))
            refused = await executor.execute(tool_name="watchlist", arguments=args, scope=disabled)
            self.assertEqual(ToolStatus.ERROR, refused.status)
            self.assertFalse(refused.receipt)
            self.assertEqual((), await guild.watchlist(disabled.user_id))

    def test_guidance_scoring_distinguishes_billions_from_wrong_units_and_stale_previews(self):
        target = case("earnings-3")
        metrics = {"agent_stop_reason": "final_text", "agent_model_turn_count": 1, "agent_total_tokens": 7200,
                   "reply_generation_ms": 300, "tool_call_count": 0}
        for text, expected in (
            ("Q4 $8.6B, adjusted EPS $3.85", "pass"),
            ("$8.4 to $8.8 billion sales and $3.75-$3.95 EPS", "pass"),
            ("Q4 $8.6M, adjusted EPS $3.85", "fail"),
            ("Last year's $4.8B, current guide unavailable", "fail"),
            ("Q4 $18.6B and $13.85 EPS", "fail"),
        ):
            with self.subTest(text=text):
                grade = evaluate_live_benchmark(target, LiveBenchmarkExecution(text, metrics))
                self.assertEqual(expected, grade.status)

        row = dict(case_id=target.case_id, scenario_id=target.scenario_id, prompt=target.prompt,
                   scenario_minute=target.scenario_minute, scenario_turn=3, scenario_reply_turn=2,
                   synthetic_discord={"requester": target.discord.requester}, attempt_index=1,
                   status="fail", metrics=metrics, answer="$8.6B revenue, $3.85 adjusted EPS")
        with patch("nycti_benchmarks.review._read", return_value=[row]):
            def score():
                return rescore(Path("saved.md"), Path("benchmarks/mock_discord.json"))["rows"][0]

            self.assertEqual("pass", score()["status"])
            self.assertEqual("fail", row["status"])
            row["status"] = "error"
            self.assertEqual("error", score()["status"])
            row["prompt"] = "different question"
            with self.assertRaisesRegex(ValueError, "Different request"):
                score()

    async def test_private_recall_uses_real_visibility_even_with_explicit_owner_filter(self):
        async with MockGuild() as guild:
            await guild.prepare(case("privacy-1"), (), NOW)
            requester = case("privacy-2")
            context = await guild.prepare(requester, (), NOW)
            self.assertNotIn("Mauve", context.memory_snapshot_block + context.memories_block)
            scope = MockGuildRequest(actor=requester.discord.requester, prepared=context, prompt=requester.prompt).scope()
            args = json.dumps({"query": "editor theme", "owner_user_ids": [benchmark_actor_id("Sage")]})
            executor = LiveBenchmarkFixtureExecutor(guild=guild)
            result = await executor.execute(tool_name="memory_search", arguments=args, scope=scope)
            self.assertNotIn("Mauve", result.content)
            self.assertEqual(ToolStatus.EMPTY, result.status)
            recalled = await guild.prepare(case("privacy-3"), (), NOW)
            self.assertIn("Cobalt", recalled.memory_snapshot_block + recalled.memories_block)
