"""Offline only: a local HTTP transport and disposable SQLite ledgers."""
import argparse
import asyncio
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from functools import partial
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

from nycti.llm.claude_budget import KEY
from nycti.llm.claude_chat import PROFILES
from nycti.prompts import get_system_prompt
from nycti.replay import ReplayRequest
from nycti_benchmarks.budget import BudgetStop, MODEL, PROFILE, capped_claude_agent, microdollars
from nycti_benchmarks.contracts import (
    LiveBenchmarkCase, LiveBenchmarkChecks, LiveBenchmarkManifest, LiveBenchmarkMode, LiveBenchmarkToolFixture,
)
from nycti_benchmarks.discord_context import build_isolated_benchmark_context, run_agent_suite
from nycti_benchmarks.fixtures import build_live_benchmark_fixture_tool_runner

spec = importlib.util.spec_from_file_location("run_live_benchmarks", Path("scripts/run_live_benchmarks.py"))
assert spec and spec.loader
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)
CASE = LiveBenchmarkCase("first", LiveBenchmarkMode.FIXTURES, "Say hello.", LiveBenchmarkChecks())
SUITE = LiveBenchmarkManifest(1, (CASE, replace(CASE, case_id="second")))
ENV = {
    "PYTHON_DOTENV_DISABLED": "1", "ANTHROPIC_CHAT_PROFILE": PROFILE, "ANTHROPIC_CREDIT": "10",
    "ANTHROPIC_API_KEY": "offline", "OPENAI_CHAT_MODEL": "wrong", "OPENAI_EMBEDDING_MODEL": "wrong",
    "OPENAI_QUICK_MODEL": "wrong", "OPENAI_VISION_MODEL": "wrong", "DATABASE_URL": "invalid",
}
TURN = dict(model=MODEL, feature="chat_reply", max_tokens=100, temperature=0,
            messages=[{"role": "user", "content": "hello \u2603"}])


def response(**changes):
    data = dict(model=MODEL, usage={"input_tokens": 100, "output_tokens": 10, "speed": "fast"},
                content=[{"type": "text", "text": "Hello."}], stop_reason="end_turn")
    return httpx.Response(200, json=data | changes)


def hold(request):
    data = json.loads(request.content)
    rate = 20 if b'"cache_control":' in request.content else 16
    return (len(request.content) + 2048) * rate + data["max_tokens"] * 80


class BudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENV, clear=True))
        self.enterContext(patch("nycti.runtime.build_llm_client", side_effect=AssertionError("OpenAI constructed")))
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "budget.sqlite3"
        self.requests: list[httpx.Request] = []

    def runtime(self, cap=2_000_000, *, reply=None, **kwargs):
        def handle(request):
            self.requests.append(request)
            return reply(request) if reply else response()

        return capped_claude_agent(cap, self.path, transport=httpx.MockTransport(handle),
                                  **({"manifest": SUITE, "case_ids": None} | kwargs))

    def charges(self):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            encoded, = db.execute("SELECT value FROM app_state WHERE key=?", (KEY,)).fetchone()
        return [charge for _, charge in json.loads(encoded).values()]

    async def test_reviewed_models_share_one_cap_and_cannot_adopt_a_different_approval(self):
        for name, model, effort, speed, cost in (
            ("fable-low-fast", MODEL, "low", "fast", 2400),
            ("fable-low-standard", MODEL, "low", "standard", 1200),
            ("opus-5-6-medium", "claude-opus-5-6", "medium", "standard", 600),
            ("opus-medium", "claude-opus-5-5", "medium", "standard", 600),
            ("sonnet-medium", "claude-sonnet-5-5", "medium", "standard", 300),
        ):
            def reply(request):
                data = json.loads(request.content)
                if speed == "standard":
                    self.assertNotIn("speed", data)
                self.assertEqual((model, effort, speed),
                                 (data["model"], data["output_config"]["effort"], data.get("speed", "standard")))
                usage = {"input_tokens": 100, "output_tokens": 10}
                if speed == "fast":
                    usage["speed"] = speed
                return response(model=model, usage=usage)

            async with self.runtime(profile=name, reply=reply) as agent:
                await agent.orchestrator.llm_client.complete_chat_turn(**(TURN | {"model": model}))
            self.assertIn(cost, self.charges())
        self.assertEqual([2400, 1200, 600, 600, 300], self.charges())
        for options in ({}, {"profile": "unknown"}, {"profile": "opus-medium", "cap": 3_000_000}):
            with self.assertRaises(BudgetStop):
                async with self.runtime(**options):
                    self.fail("Invalid profile or changed approval accepted")
        self.assertEqual(5, len(self.requests))

    async def test_standard_speed_profile_rejects_fast_response_and_locks_shared_ledger(self):
        with self.assertRaises(BudgetStop):
            async with self.runtime(profile="opus-medium", reply=lambda _: response(model="claude-opus-5-5")) as agent:
                await agent.orchestrator.llm_client.complete_chat_turn(**(TURN | {"model": "claude-opus-5-5"}))
        with self.assertRaises(BudgetStop):
            async with self.runtime(profile="sonnet-medium"):
                self.fail("Unexpected tier allowed further spending")

    async def test_profile_switch_cannot_bypass_remaining_budget(self):
        # Measure the Fable reservation with the real serializer and an offline transport.
        async with self.runtime(profile=PROFILE) as agent:
            await agent.orchestrator.llm_client.complete_chat_turn(**TURN)
        required = hold(self.requests[-1])
        for difference in (-1, 0):
            self.path = self.path.with_name(f"shared-{difference}.db")
            cap = 300 + required + difference
            async with self.runtime(cap, profile="sonnet-medium", reply=lambda _: response(
                model="claude-sonnet-5-5", usage={"input_tokens": 100, "output_tokens": 10},
            )) as agent:
                await agent.orchestrator.llm_client.complete_chat_turn(**(TURN | {"model": "claude-sonnet-5-5"}))
            self.assertEqual([300], self.charges())
            async with self.runtime(cap, profile=PROFILE) as agent:
                if difference:
                    with self.assertRaises(BudgetStop):
                        await agent.orchestrator.llm_client.complete_chat_turn(**TURN)
                else:
                    await agent.orchestrator.llm_client.complete_chat_turn(**TURN)
            self.assertEqual([300] if difference else [300, 2400], self.charges())
        self.assertEqual(4, len(self.requests))

    async def test_exact_reservation_before_post_and_reopen(self):
        def check(request):
            self.assertEqual([hold(request)], self.charges())
            self.assertEqual("https://api.anthropic.com/v1/messages", str(request.url))
            data = json.loads(request.content)
            self.assertEqual((MODEL, "fast", "low"), (data["model"], data["speed"], data["output_config"]["effort"]))
            return response()

        async with self.runtime(reply=check) as agent:
            await agent.orchestrator.llm_client.complete_chat_turn(**TURN)
        self.assertEqual([2400], self.charges())
        amount = hold(self.requests[0])
        for difference in (-1, 0):
            self.path = self.path.with_name(f"boundary-{difference}.db")
            async with self.runtime(amount + difference) as agent:
                if difference:
                    with self.assertRaises(BudgetStop):
                        await agent.orchestrator.llm_client.complete_chat_turn(**TURN)
                    self.assertEqual([], self.charges())
                else:
                    await agent.orchestrator.llm_client.complete_chat_turn(**TURN)
        async with self.runtime(amount) as agent:
            with self.assertRaises(BudgetStop):
                await agent.orchestrator.llm_client.complete_chat_turn(**TURN)
        self.assertEqual(2, len(self.requests))

    async def test_cases_repeats_and_denial_do_not_trigger_recovery_or_fallback(self):
        async with self.runtime() as agent:
            self.assertIsNone(agent.settings.openai_embedding_model)
            self.assertIsNone(agent.settings.openai_vision_model)
            result = await run_agent_suite(agent, SUITE, mode="fixtures", case_id=None, repeats=2)
        self.assertTrue(result.passed)
        self.assertEqual([2400] * 4, self.charges())
        self.assertEqual(4, len(self.requests))
        self.path = self.path.with_name("partial.db")
        async with self.runtime(hold(self.requests[0]) + 2400) as agent:
            with self.assertRaises(BudgetStop):
                await run_agent_suite(agent, SUITE, mode="fixtures", case_id=None, repeats=2)
        self.assertEqual([2400, 2400], self.charges())
        self.assertEqual(6, len(self.requests))

    async def test_cache_write_premium_reserved_even_on_hits_and_reconciled_on_restart(self):
        opts = TURN | {"messages": [{"role": "system", "content": get_system_prompt()}, *TURN["messages"]]}

        def cached(req):
            self.assertIn(b'"cache_control":', req.content)
            self.assertEqual(hold(req), self.charges()[-1])
            return response(usage={"input_tokens": 10, "output_tokens": 10, "speed": "fast",
                                   "cache_creation_input_tokens": 100, "cache_read_input_tokens": 1000})

        async with self.runtime(reply=cached) as agent:
            await agent.orchestrator.llm_client.complete_chat_turn(**opts)
        self.assertEqual([3360], self.charges())
        cap = hold(self.requests[0]) - 1
        self.path = self.path.with_name("cold.db")
        async with self.runtime(cap, reply=cached) as agent:
            with self.assertRaises(BudgetStop):
                await agent.orchestrator.llm_client.complete_chat_turn(**opts)
        self.assertEqual(1, len(self.requests))
        self.assertFalse(self.charges())

    async def test_unexpected_ttl_or_combined_overflow_locks_ledger(self):
        for read, breakdown in ((100, {"ephemeral_1h_input_tokens": 5000}),
                                (5000, {"ephemeral_5m_input_tokens": 5000})):
            self.path = self.path.with_name(f"unknown-{read}.db")
            def reply(request):
                return response(usage={"input_tokens": 1, "output_tokens": 10, "speed": "fast",
                                       "cache_read_input_tokens": read, "cache_creation_input_tokens": 5000,
                                       "cache_creation": breakdown})

            with self.assertRaises(BudgetStop):
                async with self.runtime(reply=reply) as agent:
                    await agent.orchestrator.llm_client.complete_chat_turn(**(TURN | {"messages": [
                        {"role": "system", "content": get_system_prompt()}, *TURN["messages"]]}))
            self.assertEqual([hold(self.requests[-1])], self.charges())
            with self.assertRaises(BudgetStop):
                async with self.runtime():
                    self.fail("ambiguous billing must block further spend")

    async def test_ambiguous_calls_keep_the_entire_hold_and_abort(self):
        def timeout(request):
            raise httpx.ReadTimeout("offline")

        for index, reply in enumerate((
            timeout, lambda r: httpx.Response(503), lambda r: response(model="another-model"),
            lambda r: response(usage={"input_tokens": 10, "output_tokens": 1}),
            lambda r: response(usage={"input_tokens": 10, "output_tokens": 9000, "speed": "fast"}),
            lambda r: response(usage={"input_tokens": True, "output_tokens": 1, "speed": "fast"}),
            lambda r: response(usage={"input_tokens": 2, "output_tokens": 1, "speed": "fast", "cache_read_input_tokens": -1}),
        )):
            self.path = self.path.with_name(f"abort-{index}.db")
            with self.subTest(index=index), self.assertRaises(BudgetStop):
                async with self.runtime(reply=reply) as agent:
                    await run_agent_suite(agent, SUITE, mode="fixtures", case_id=None, repeats=2)
            self.assertEqual(index + 1, len(self.requests))
            self.assertEqual([hold(self.requests[-1])], self.charges())

    async def test_cache_charge_without_a_requested_breakpoint_still_aborts(self):
        usage = {"input_tokens": 2, "output_tokens": 1, "speed": "fast", "cache_read_input_tokens": 5}
        with self.assertRaises(BudgetStop):
            async with self.runtime(reply=lambda _: response(usage=usage)) as agent:
                await agent.orchestrator.llm_client.complete_chat_turn(**TURN)
        self.assertNotIn(b'"cache_control":', self.requests[0].content)
        self.assertEqual([hold(self.requests[0])], self.charges())

    async def test_unknown_billing_prevents_resume_even_if_the_hold_was_small(self):
        with self.assertRaises(BudgetStop):
            async with self.runtime(reply=lambda r: response(model="different")) as agent:
                await agent.orchestrator.llm_client.complete_chat_turn(**TURN)
        with self.assertRaises(BudgetStop):
            async with self.runtime():
                self.fail("unknown route must be audited before further spend")
        self.assertEqual([hold(self.requests[0])], self.charges())

    async def test_cancelled_call_counts_against_next_process(self):
        async def cancel(request):
            raise asyncio.CancelledError()

        async with self.runtime(60_000, reply=cancel) as agent:
            with self.assertRaises(asyncio.CancelledError):
                await agent.orchestrator.llm_client.complete_chat_turn(**TURN)
        self.assertEqual([hold(self.requests[0])], self.charges())
        async with self.runtime(60_000) as agent:
            with self.assertRaises(BudgetStop):
                await agent.orchestrator.llm_client.complete_chat_turn(**TURN)
        self.assertEqual(1, len(self.requests))

    async def test_tool_followup_gets_a_new_hold_and_only_frozen_evidence(self):
        args = {"query": "editor"}
        case = replace(CASE, tool_fixtures=(LiveBenchmarkToolFixture("memory_search", args, "Frozen reply"),))
        suite = replace(SUITE, cases=(case,))

        def tool(request):
            if len(self.requests) == 1:
                return response(stop_reason="tool_use", content=[
                    {"type": "tool_use", "id": "test", "name": "memory_search", "input": args},
                ])
            self.assertIn(b"Frozen reply", request.content)
            self.assertEqual([2400, hold(request)], self.charges())
            return response()

        async with self.runtime(manifest=suite, reply=tool) as agent:
            await run_agent_suite(agent, suite, mode="fixtures", case_id=None, repeats=1)
            self.assertFalse(agent.orchestrator.llm_client.tool_turns)
        self.assertEqual([2400, 2400], self.charges())

    async def test_reject_images_nonfixtures_and_background_routes(self):
        first = replace(CASE, scenario_id="story", scenario_turn=1, image_fixture="sample.png")
        last = replace(CASE, case_id="last", scenario_id="story", scenario_turn=2)
        with self.assertRaises(BudgetStop):
            async with self.runtime(manifest=replace(SUITE, cases=(first, last)), case_ids=["last"]):
                self.fail("image prerequisite accepted")
        with self.assertRaises(BudgetStop):
            async with self.runtime(case_ids=["first", "unknown"]):
                self.fail("invalid selection accepted")
        async with self.runtime() as agent:
            request = ReplayRequest(prompt="fixture", prepared=build_isolated_benchmark_context())
            with self.assertRaises(BudgetStop):
                await agent.respond(request)
            with self.assertRaises(BudgetStop):
                await agent.respond(replace(request, tools=build_live_benchmark_fixture_tool_runner(),
                                            image_attachment_urls=("https://example.invalid/a.png",)))
            for changes in ({"model": "unknown"}, {"feature": "memory_extract"}, {"max_tokens": -1},
                            {"messages": [{"role": "user", "content": []}]}):
                with self.assertRaises(BudgetStop):
                    await agent.orchestrator.llm_client.complete_chat_turn(**(TURN | changes))
        self.assertFalse(self.requests)

    async def test_reject_config_price_and_ledger_ambiguity(self):
        for override in ({"ANTHROPIC_CHAT_PROFILE": "opus-medium"}, {"ANTHROPIC_BASE_URL": "https://example.invalid"},
                         {"ANTHROPIC_API_KEY": ""}, {"ANTHROPIC_CREDIT": "1"}):
            with patch.dict(os.environ, override), self.assertRaises(BudgetStop):
                async with self.runtime():
                    self.fail("unsafe configuration accepted")
        with patch.dict(PROFILES, {PROFILE: (MODEL, "low", "fast", 0, 80)}), self.assertRaises(BudgetStop):
            async with self.runtime():
                self.fail("unpriced profile accepted")
        with self.assertRaises(BudgetStop):
            async with self.runtime(outputs=[self.path.resolve()]):
                self.fail("report overwrites ledger")
        self.assertFalse(self.path.exists())
        async with self.runtime() as agent:
            await agent.orchestrator.llm_client.complete_chat_turn(**TURN)
        with self.assertRaises(BudgetStop):
            async with self.runtime(3_000_000):
                self.fail("increased cap accepted")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DELETE FROM app_state WHERE key=?", (KEY,))
            db.commit()
        with self.assertRaises(BudgetStop):
            async with self.runtime():
                self.fail("missing charges accepted")
        self.assertEqual(1, len(self.requests))


class CliTests(unittest.TestCase):
    def test_cli_uses_only_selected_runtime_and_reports_aggregate_spend(self):
        seen = []

        def respond(request):
            seen.append(request.url.host)
            return response()

        @asynccontextmanager
        async def unused(**kwargs):
            yield object()

        runtime = partial(capped_claude_agent, transport=httpx.MockTransport(respond))
        with (tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, ENV, clear=True),
              patch.object(cli, "isolated_agent", side_effect=unused) as default,
              patch.object(cli, "capped_claude_agent", side_effect=runtime) as capped,
              patch.object(cli, "load_live_benchmark_manifest", return_value=SUITE),
              patch.object(cli, "write_reports") as write, patch("builtins.print") as output):
            path = Path(folder) / "spend.db"
            with patch.object(sys, "argv", ["bench", "--mode", "fixtures", "--fable-budget-usd", "1.23",
                                            "--ledger", str(path), "--case-prefix", "sec", "--repeats", "2",
                                            "--evidence-mode", "internal"]):
                cli.main()
            default.assert_not_called()
            self.assertEqual(["api.anthropic.com"] * 2, seen)
            self.assertIn("charged_including_holds_micro_usd=4800", str(output.call_args_list))
            result = write.call_args.args[0]
            self.assertEqual(["second"] * 2, [attempt.case.case_id for attempt in result.attempts])
            self.assertEqual("internal", result.attempts[0].execution.metrics["benchmark_evidence_mode"])
            with (patch.object(sys, "argv", ["bench", "--model", "original"]),
                  patch.object(cli, "run_agent_suite", return_value=result)):
                cli.main()
            default.assert_called_once_with(model="original", reasoning_effort=None, service_tier=None)
            capped.assert_called_once()

    def test_guard_stop_keeps_finished_attempts_without_writing_a_partial_baseline(self):
        responses = iter([response(), httpx.Response(503)])
        fake = partial(capped_claude_agent, transport=httpx.MockTransport(lambda request: next(responses)))
        with (tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, ENV, clear=True),
              patch.object(cli, "capped_claude_agent", side_effect=fake),
              patch.object(cli, "load_live_benchmark_manifest", return_value=SUITE),
              patch("sys.stderr"), patch("builtins.print")):
            root = Path(folder)
            args = ["bench", "--mode", "fixtures", "--fable-budget-usd", "2", "--ledger", str(root / "spend.db"),
                    "--results", str(root / "report.md"), "--traces", str(root / "raw.md"),
                    "--write-baseline", str(root / "baseline.json"), "--evidence-mode", "internal"]
            with patch.object(sys, "argv", args), self.assertRaises(SystemExit):
                cli.main()
            self.assertIn("Incomplete", (root / "report.md").read_text())
            self.assertIn('"case_id": "first"', (root / "raw.md").read_text())
            self.assertFalse((root / "baseline.json").exists())

    def test_microdollars_are_exact(self):
        self.assertEqual(1, microdollars("0.000001"))
        self.assertEqual(1_230_001, microdollars("1.230001"))
        for value in ("0", "-1", "0.0000001", "inf", "NaN", "1e-2", "1.0000001"):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                microdollars(value)

    def test_incomplete_or_conflicting_arguments_never_open_a_runtime(self):
        flags = ["--fable-budget-usd", "1", "--ledger", "fixture.db"]
        mock = ["--mock-discord", "--claude-budget-usd", "1", "--claude-profile", "fable-low-standard",
                "--ledger", "fixture.db"]
        with (patch.object(cli, "isolated_agent") as default, patch.object(cli, "capped_claude_agent") as capped,
              patch.object(cli, "load_live_benchmark_manifest", return_value=SUITE), patch("sys.stderr")):
            for values in (flags, flags[:2], flags[2:], flags * 2, flags + ["--mode", "canaries"],
                           ["--mock-discord", "--mode", "fixtures", "--evidence-mode", "internal"],
                           mock + ["--mode", "fixtures"],
                           mock + ["--mode", "canaries", "--evidence-mode", "internal"],
                           ["--claude-budget-usd", "1"], ["--claude-profile", "sonnet-medium"],
                           flags + ["--mode", "fixtures", "--claude-profile", "opus-medium"],
                           ["--case-prefix", "sec"], ["--mode", "fixtures", "--case-prefix", ""],
                           ["--mode", "fixtures", "--case-prefix", "unknown"],
                           ["--mode", "fixtures", "--case-prefix", "sec", "--case-id", "first"],
                           flags + ["--mode", "fixtures", "--model", "other"],
                           flags + ["--mode", "fixtures", "--service-tier", "fast"],
                           flags + ["--mode", "fixtures", "--reasoning-effort", "low"]):
                with patch.object(sys, "argv", ["bench", *values]), self.assertRaises(SystemExit):
                    cli.main()
            default.assert_not_called()
            capped.assert_not_called()
