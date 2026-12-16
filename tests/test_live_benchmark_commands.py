from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord import app_commands

from nycti.discord.live_benchmarks import (
    _managed_request_context,
    _run_suite,
    _deliver,
    register_live_benchmark_commands,
)
from nycti.request_control import ActiveRequestRegistry
from nycti_benchmarks.reporting import (
    build_live_benchmark_attempt_input,
    format_live_benchmark_failures,
    format_live_benchmark_batch_report,
    format_live_benchmark_suite_summary,
)
from nycti_benchmarks.contracts import (
    LiveBenchmarkAttempt,
    LiveBenchmarkCase,
    LiveBenchmarkCheckResult,
    LiveBenchmarkChecks,
    LiveBenchmarkEvaluation,
    LiveBenchmarkExecution,
    LiveBenchmarkMode,
    LiveBenchmarkStatus,
    LiveBenchmarkSuiteResult,
)


def _commands(bot):
    group = app_commands.Group(name="benchmark", description="Benchmarks")
    register_live_benchmark_commands(bot, group)
    return {command.name: command for command in group.commands}


def _interaction(*, manager=True):
    return SimpleNamespace(
        channel=SimpleNamespace(id=2, send=AsyncMock()), guild=SimpleNamespace(id=1),
        user=Mock(spec=discord.Member, id=3, guild_permissions=discord.Permissions(manage_guild=manager)),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()), is_expired=lambda: False,
    )


class LiveBenchmarkCommandTests(unittest.IsolatedAsyncioTestCase):
    def test_registers_suite_failure_and_trace_subcommands(self) -> None:
        commands = _commands(SimpleNamespace())
        self.assertEqual({"suite", "failures", "trace"}, set(commands))
        self.assertTrue(all(command.guild_only for command in commands.values()))

    async def test_management_checks_precede_validation_and_access(self):
        commands = _commands(SimpleNamespace())
        for name, kwargs, action in (
            ("suite", {"repeats": 0}, "run real-LLM benchmarks"),
            ("failures", {}, "inspect benchmark failures"),
            ("trace", {"failure_id": 0}, "inspect benchmark traces"),
        ):
            interaction = _interaction(manager=False)
            await commands[name].callback(interaction, **kwargs)
            interaction.response.send_message.assert_awaited_once_with(
                f"You need `Manage Server` permission to {action}.", ephemeral=True,
            )
            interaction.response.defer.assert_not_awaited()

    async def test_request_started_during_defer_keeps_its_slot_and_prevents_suite(self):
        registry = ActiveRequestRegistry()
        suite = _commands(SimpleNamespace(_active_requests=registry))["suite"]
        interaction = _interaction()
        pending = None

        async def defer(**kwargs):
            nonlocal pending
            pending = asyncio.create_task(registry.run((2, 3), asyncio.Event().wait()))
            await asyncio.sleep(0)

        interaction.response.defer.side_effect = defer
        try:
            with patch("nycti.discord.live_benchmarks._run_suite") as run:
                await suite.callback(interaction)
                run.assert_not_awaited()
            self.assertTrue(registry.has_active((2, 3)))
            interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
            interaction.followup.send.assert_awaited_once_with(
                "A request started while this suite was being prepared. Try again later.", ephemeral=True,
            )
        finally:
            await registry.close()
            if pending is not None:
                with self.assertRaises(asyncio.CancelledError):
                    await pending

    async def test_suite_defer_429_returns_without_running_or_retry_notice(self) -> None:
        from nycti.discord.rate_limits import DiscordRateLimitCircuitBreaker

        class FakeRateLimit(Exception):
            status = 429

        breaker = DiscordRateLimitCircuitBreaker(default_cooldown_seconds=60)
        active_requests = SimpleNamespace(
            has_active=Mock(return_value=False),
            run=AsyncMock(),
        )
        command = _commands(SimpleNamespace(_active_requests=active_requests))["suite"]
        interaction = _interaction()
        interaction.response.defer.side_effect = FakeRateLimit()

        with patch("nycti.discord.live_benchmarks.DISCORD_OUTBOUND_CIRCUIT_BREAKER", breaker):
            await command.callback(interaction)
            self.assertTrue(breaker.is_open)
            # Once the cooldown passes, a second invocation can acquire the suite lock.
            with patch("nycti.discord.live_benchmarks.DISCORD_OUTBOUND_CIRCUIT_BREAKER", DiscordRateLimitCircuitBreaker()):
                await command.callback(interaction)

        self.assertEqual(2, interaction.response.defer.await_count)
        active_requests.run.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()

    def test_attempt_input_keeps_summary_and_rich_failure_trace(self) -> None:
        attempt = _attempt(status=LiveBenchmarkStatus.FAIL)

        record = build_live_benchmark_attempt_input(attempt, manifest_version=3)

        self.assertEqual("3", record.suite_version)
        self.assertEqual("fixture-web", record.case_id)
        self.assertEqual("fail", record.status)
        self.assertEqual(("web",), record.tools_called)
        self.assertEqual("deepseek-ai/DeepSeek-V4-Pro", record.model)
        self.assertEqual("deepinfra", record.provider)
        self.assertEqual(153, record.total_tokens)
        assert record.failure_artifact is not None
        self.assertEqual("Latest LumenOS?", record.failure_artifact["prompt"])
        self.assertIn("metrics", record.failure_artifact)
        self.assertIn("diagnostic_agent_messages_json", record.failure_artifact)
        self.assertIn("diagnostic_agent_steps_json", record.failure_artifact)
        self.assertIn("tool_schemas_json", record.failure_artifact)

    def test_suite_summary_identifies_durable_failure_rows(self) -> None:
        attempt = _attempt(status=LiveBenchmarkStatus.FAIL)
        result = LiveBenchmarkSuiteResult(
            batch_id="abcdef1234567890",
            manifest_version=1,
            mode=LiveBenchmarkMode.FIXTURES,
            attempts=(attempt,),
            started_at=datetime.now(UTC),
            latency_ms=1540,
        )

        rendered = format_live_benchmark_suite_summary(
            result,
            stored_ids={attempt.attempt_id: 42},
        )

        self.assertIn("1 fail", rendered)
        self.assertIn("log `#42`", rendered)
        self.assertIn("/benchmark trace", rendered)
        report = format_live_benchmark_batch_report(
            result,
            stored_ids={attempt.attempt_id: 42},
        )
        self.assertIn("# Nycti Live LLM Benchmark", report)
        self.assertIn("End-to-end latency", report)
        self.assertIn("Check score", report)
        self.assertIn("| `fixture-web` | 1 | FAIL", report)
        self.assertIn("deepseek-ai/DeepSeek-V4-Pro", report)
        self.assertIn("deepinfra", report)
        self.assertIn("web", report)
        self.assertIn("| 2 | 153 | final_text | 42 | 0.4s |", report)
        self.assertIn("fixture failure", report)

    def test_failure_list_is_bounded_and_points_to_trace_command(self) -> None:
        failures = [
            SimpleNamespace(
                id=index,
                status="fail",
                case_id=f"case-{index}-" + "x" * 120,
                attempt_index=1,
                score=1.0,
                max_score=3.0,
                latency_ms=100,
                model="model-" + "y" * 120,
            )
            for index in range(30)
        ]

        rendered = format_live_benchmark_failures(failures)

        self.assertLessEqual(len(rendered), 1950)
        self.assertIn("Recent live-benchmark failures", rendered)

    async def test_missing_canary_provider_skips_before_model_call(self):
        from nycti_benchmarks.discord_context import run_agent_suite
        from nycti_benchmarks.suite import load_live_benchmark_manifest

        respond, bot = _reply_bot("not used", {})
        result = await run_agent_suite(
            bot.agent, load_live_benchmark_manifest(), mode="canaries", case_id="canary-spy-quote", repeats=1,
        )
        respond.assert_not_awaited()
        self.assertEqual(1, result.count(LiveBenchmarkStatus.SKIP))
        self.assertFalse(result.passed)
        self.assertIn("market_report", result.attempts[0].evaluation.reason)
        self.assertIsNotNone(bot.agent.tools.scope.isolated)
        self.assertIsNone(bot.agent.tools.scope.guild_id)

    async def test_request_context_rejects_dm_with_awaited_response(self) -> None:
        response = SimpleNamespace(send_message=AsyncMock())
        interaction = SimpleNamespace(
            channel=None,
            user=SimpleNamespace(id=1),
            guild=None,
            response=response,
        )

        self.assertIsNone(await _managed_request_context(interaction, "run benchmarks"))
        response.send_message.assert_awaited_once()

    async def test_expired_interaction_delivers_to_channel(self) -> None:
        async def batch_report(interaction):  # type: ignore[no-untyped-def]
            await _deliver(interaction, "Batch complete.", report="# report\n")

        async def late_notice(interaction):  # type: ignore[no-untyped-def]
            await _deliver(interaction, "Cancelled safely.")

        for name, deliver, mention, filename in (
            ("batch_report", batch_report, "<@42>", "nycti-live-benchmark-results.md"),
            ("late_notice", late_notice, "<@42> Cancelled safely.", None),
        ):
            with self.subTest(name):
                channel = SimpleNamespace(send=AsyncMock())
                interaction = SimpleNamespace(
                    is_expired=lambda: True,
                    channel=channel,
                    user=SimpleNamespace(id=42),
                    followup=SimpleNamespace(send=AsyncMock()),
                )

                await deliver(interaction)

                interaction.followup.send.assert_not_awaited()
                channel.send.assert_awaited_once()
                self.assertIn(mention, channel.send.await_args.args[0])
                if filename is not None:
                    self.assertEqual(filename, channel.send.await_args.kwargs["file"].filename)

    async def test_failed_followup_reopens_attachment_and_limits_fallback_mentions(self):
        interaction = _interaction()

        async def expire(*args, file, **kwargs):
            file.close()
            raise discord.HTTPException(SimpleNamespace(status=404, reason="expired"), "Expired")

        interaction.followup.send.side_effect = expire
        with self.assertLogs("nycti.discord.live_benchmarks", level="WARNING"):
            await _deliver(interaction, "Summary", report="# report")
        first = interaction.followup.send.await_args
        fallback = interaction.channel.send.await_args
        self.assertTrue(first.kwargs["ephemeral"])
        self.assertEqual(fallback.args, ("<@3> Summary",))
        self.assertIsNot(first.kwargs["file"], fallback.kwargs["file"])
        self.assertEqual(fallback.kwargs["file"].fp.read(), b"# report")
        mentions = fallback.kwargs["allowed_mentions"]
        self.assertEqual(mentions.users, [interaction.user])
        self.assertFalse(mentions.everyone or mentions.roles or mentions.replied_user)

    async def test_suite_runs_real_reply_path_isolated_and_persists_attempt(self) -> None:
        generate_reply, bot = _reply_bot(
            "568826903",
            _slo_metrics(
                agent_run_id="run-live-1",
                active_chat_model="DeepSeek-V4-Pro",
                active_chat_provider="deepinfra",
                routing_called_tools="calc",
                routing_successful_tools="calc",
                agent_tool_call_count=1,
                agent_model_turn_count=2,
                reply_generation_ms=1_000,
                agent_total_tokens=1_000,
            ),
        )

        result, stored_ids, save_attempt = await _run_saved(bot, "fixtures", "fixture-calculation")

        self.assertEqual(1, result.count(LiveBenchmarkStatus.PASS))
        self.assertEqual({result.attempts[0].attempt_id: 77}, stored_ids)
        request = generate_reply.await_args.args[0]
        self.assertEqual("(none)", request.prepared.memories_block)
        self.assertIsNotNone(request.scope().isolated)
        self.assertGreater(request.scope().user_id, 0)
        self.assertIsNotNone(request.tools)
        save_attempt.assert_awaited_once()

    async def test_suite_injects_only_manifest_fixture_memory_context(self) -> None:
        generate_reply, bot = _reply_bot(
            "You prefer Helix and concise replies; failed deploys are moon launches.", _slo_metrics()
        )

        result, _, _ = await _run_saved(bot, "fixtures", "fixture-memory-prefetch")

        self.assertEqual(1, result.count(LiveBenchmarkStatus.PASS))
        benchmark_context = generate_reply.await_args.args[0].prepared
        self.assertIn("Uses Helix", benchmark_context.memory_snapshot_block)
        self.assertIn("MemberA uses Vim", benchmark_context.memory_snapshot_block)
        self.assertIn("concise replies", benchmark_context.personal_profile_block)

    async def test_suite_passes_packaged_image_to_vision_canary(self) -> None:
        answer = """Left:
A 14 19 25 46 48 | 06
B 09 35 36 44 46 | 12
C 06 11 31 33 53 | 18
D 06 07 25 26 40 | 04
E 34 47 49 60 65 | 20
F 36 53 56 60 63 | 04
G 11 31 35 53 62 | 20
H 17 22 52 57 63 | 12
I 22 38 41 47 61 | 03
J 01 07 41 61 67 | 20
Right:
A 15 35 46 65 67 | 18
B 05 19 35 42 66 | 25
C 11 32 35 53 62 | 12
D 09 24 34 44 64 | 09
E 03 04 17 46 57 | 14"""
        generate_reply, bot = _reply_bot(answer, _slo_metrics(image_attachment_count=1))

        result, _, _ = await _run_saved(bot, "canaries", "canary-vision-ocr")

        self.assertEqual(1, result.count(LiveBenchmarkStatus.PASS))
        request = generate_reply.await_args.args[0]
        self.assertEqual(1, len(request.image_attachment_urls))
        self.assertTrue(request.image_attachment_urls[0].startswith("data:image/jpeg;base64,"))
        self.assertIn("packaged vision fixture", request.image_context_lines[0])


def _reply_bot(text: str, metrics: dict[str, object]) -> tuple[AsyncMock, SimpleNamespace]:
    generate_reply = AsyncMock(return_value=SimpleNamespace(text=text, metrics=metrics))
    bot = SimpleNamespace(
        agent=SimpleNamespace(
            respond=generate_reply,
            tools=_AvailabilityRunner(set()),
            settings=SimpleNamespace(channel_context_limit=12),
        ),
        database=SimpleNamespace(),
    )
    return generate_reply, bot


def _slo_metrics(**overrides: object) -> dict[str, object]:
    return {
        "agent_tool_call_count": 0,
        "agent_model_turn_count": 1,
        "reply_generation_ms": 500,
        "agent_total_tokens": 500,
        "agent_stop_reason": "final_text",
        **overrides,
    }


async def _run_saved(bot: SimpleNamespace, mode: str, case_id: str):  # type: ignore[no-untyped-def]
    """Run one attempt through the real reply path with persistence stubbed to row id 77."""
    with patch(
        "nycti.discord.live_benchmarks.save_live_benchmark_attempt",
        new=AsyncMock(return_value=77),
    ) as save_attempt:
        result, stored_ids = await _run_suite(bot, mode=mode, case_id=case_id, repeats=1)
    return result, stored_ids, save_attempt


class _AvailabilityRunner:
    def __init__(self, names: set[str]) -> None:
        self.names = names

    def available_tool_names(self, scope) -> set[str]:
        self.scope = scope
        return self.names


def _case(mode: LiveBenchmarkMode = LiveBenchmarkMode.FIXTURES) -> LiveBenchmarkCase:
    return LiveBenchmarkCase(
        case_id="fixture-web",
        mode=mode,
        prompt="Latest LumenOS?",
        description="Freshness fixture",
        checks=LiveBenchmarkChecks(required_tools=("web",)),
    )


def _attempt(*, status: LiveBenchmarkStatus) -> LiveBenchmarkAttempt:
    execution = LiveBenchmarkExecution(
        answer="LumenOS 7.4 [S1].",
        metrics={
            "agent_run_id": "run-1",
            "active_chat_model": "deepseek-ai/DeepSeek-V4-Pro",
            "active_chat_provider": "deepinfra",
            "answer_profile": "grounded",
            "chat_prompt_tokens": 100,
            "chat_completion_tokens": 23,
            "chat_total_tokens": 123,
            "agent_total_tokens": 153,
            "agent_model_turn_count": 2,
            "agent_stop_reason": "final_text",
            "routing_called_tools": "web",
            "_diagnostic_agent_messages_json": "[]",
        },
    )
    evaluation = LiveBenchmarkEvaluation(
        status=status,
        checks=(
            LiveBenchmarkCheckResult(
                check_id="tool:called:web",
                passed=False,
                detail="fixture failure",
            ),
        ),
    )
    return LiveBenchmarkAttempt(
        batch_id="batch-1",
        case=_case(),
        attempt_index=1,
        evaluation=evaluation,
        started_at=datetime.now(UTC),
        latency_ms=400,
        execution=execution,
    )


if __name__ == "__main__":
    unittest.main()
