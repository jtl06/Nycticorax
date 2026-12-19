"""Timed replay boundaries, with no network access or paid model calls."""
from dataclasses import replace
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
from nycti_benchmarks.mock_discord import MockGuild, MockGuildRequest
from nycti_benchmarks.review import _read, rescore
from nycti_benchmarks.scenarios import case_with_scenario_history
from nycti_benchmarks.simulation import compare_runs
from nycti_benchmarks.suite import evaluate_live_benchmark, load_live_benchmark_manifest, run_live_benchmark_suite
from nycti.tavily.models import TavilyHTTPError
from scripts.simulate_discord import ytd_delivery


MANIFEST = load_live_benchmark_manifest(Path("benchmarks/mock_discord.json"))


def case(name):
    return MANIFEST.get_case("mock-" + name)


class MockDiscordTests(unittest.IsolatedAsyncioTestCase):
    async def test_ytd_delivery_uses_the_saved_basket_and_archives_the_exact_chart(self):
        request = case("ytd-1")
        batch = await ytd_delivery()
        attempt, = batch.attempts
        self.assertTrue(batch.passed, attempt.evaluation.failed_checks)
        execution = attempt.execution
        self.assertEqual("[1 attachment(s)]", execution.channel_content)
        png, = execution.chart_pngs
        with Image.open(BytesIO(png)) as chart:
            self.assertEqual("PNG", chart.format)
            self.assertGreater(chart.getextrema()[0][1], chart.getextrema()[0][0])
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "traces.md"
            write_reports(batch, results=path.with_name("results.md"), traces=path)
            trace, = _read(path)
            filename, = trace["chart_files"]
            self.assertEqual(png, (path.parent / filename).read_bytes())
            self.assertEqual(1, rescore(path, Path("benchmarks/mock_discord.json"))["passed"])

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
