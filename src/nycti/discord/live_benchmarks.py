from __future__ import annotations

import asyncio
from io import BytesIO
import logging
from typing import Any

import discord
from discord import app_commands

from nycti.request_control import RequestCancelled
from nycti.discord.common import SERVER_ONLY_MESSAGE, require_guild, respond
from nycti.discord.rate_limits import (
    DISCORD_OUTBOUND_CIRCUIT_BREAKER,
    try_discord_request,
)
from nycti.error_debug import send_error_debug_message
from nycti_benchmarks.storage import (
    get_live_benchmark_failure_artifact,
    list_recent_live_benchmark_failures,
    save_live_benchmark_attempt,
)
from nycti_benchmarks.contracts import (
    LiveBenchmarkAttempt, LiveBenchmarkMode, LiveBenchmarkStatus, LiveBenchmarkSuiteResult,
)

LOGGER = logging.getLogger(__name__)
LIVE_BENCHMARK_FAILURE_LIST_LIMIT = 25


def register_live_benchmark_commands(bot: Any, benchmark_group: Any) -> None:
    suite_lock = asyncio.Lock()

    @benchmark_group.command(name="suite", description="Run isolated short-prompt evaluations against the real LLM.")
    @app_commands.guild_only()
    @app_commands.describe(
        mode="Pinned fixture tools, changing live providers, or both",
        case_id="Optional exact case id from benchmarks/live_cases.json",
        repeats="Attempts per selected case (1-3)",
    )
    @app_commands.choices(
        mode=[app_commands.Choice(name=mode.value.title(), value=mode.value) for mode in LiveBenchmarkMode]
    )
    async def benchmark_suite(
        interaction: discord.Interaction,
        mode: str = LiveBenchmarkMode.FIXTURES.value,
        case_id: str | None = None,
        repeats: int = 1,
    ) -> None:
        request_key = await _managed_request_context(interaction, "run real-LLM benchmarks")
        if request_key is None:
            return
        if not 1 <= repeats <= 3:
            await respond(interaction, "`repeats` must be between 1 and 3.")
            return
        if bot._active_requests.has_active(request_key):
            await respond(interaction, "You already have an active request in this channel. Use `/cancel` to stop it.")
            return
        if suite_lock.locked():
            await respond(interaction, "Another live benchmark suite is already running.")
            return

        async with suite_lock:
            if not await try_discord_request(
                lambda: interaction.response.defer(thinking=True, ephemeral=True),
                circuit_breaker=DISCORD_OUTBOUND_CIRCUIT_BREAKER,
            ):
                return
            if bot._active_requests.has_active(request_key):
                await _deliver(interaction, "A request started while this suite was being prepared. Try again later.")
                return
            try:
                result, stored_ids = await bot._active_requests.run(
                    request_key, _run_suite(bot, mode=mode, case_id=case_id, repeats=repeats),
                )
            except RequestCancelled:
                await _deliver(interaction, "Cancelled the suite. Completed attempts remain stored.")
                return
            except (FileNotFoundError, ValueError) as exc:
                await _deliver(interaction, f"The live benchmark suite could not start: {exc}")
                return
            except Exception:
                LOGGER.exception("Live benchmark suite crashed before producing a result.")
                await _deliver(interaction, "The live benchmark suite crashed. Check the bot logs.")
                return

        from nycti_benchmarks.reporting import format_live_benchmark_batch_report, format_live_benchmark_suite_summary

        summary = format_live_benchmark_suite_summary(result, stored_ids=stored_ids)
        report = format_live_benchmark_batch_report(result, stored_ids=stored_ids)
        await _deliver(interaction, summary, report=report)
        failed_count = result.count(LiveBenchmarkStatus.FAIL)
        error_count = result.count(LiveBenchmarkStatus.ERROR)
        if failed_count or error_count:
            LOGGER.warning(
                "Live benchmark batch %s completed with %s failure(s) and %s error(s).",
                result.batch_id,
                failed_count,
                error_count,
            )
            await send_error_debug_message(
                bot,
                channel_id=getattr(bot.settings, "error_debug_channel_id", None),
                content=summary,
                attachment_text=report,
                attachment_filename=f"nycti-live-benchmark-{result.batch_id[:12]}.md",
            )

    @benchmark_group.command(
        name="failures",
        description="List recent stored live-benchmark failures and errors.",
    )
    @app_commands.guild_only()
    @app_commands.describe(limit="Number of recent failures to show (1-25)")
    async def benchmark_failures(
        interaction: discord.Interaction,
        limit: int = 10,
    ) -> None:
        if await _managed_request_context(interaction, "inspect benchmark failures") is None:
            return
        from nycti_benchmarks.reporting import format_live_benchmark_failures

        failures = await list_recent_live_benchmark_failures(
            bot.database, limit=min(max(limit, 1), LIVE_BENCHMARK_FAILURE_LIST_LIMIT),
        )
        await respond(interaction, format_live_benchmark_failures(failures))

    @benchmark_group.command(
        name="trace",
        description="Download one stored redacted live-benchmark failure trace.",
    )
    @app_commands.guild_only()
    @app_commands.describe(failure_id="Numeric id shown by /benchmark failures")
    async def benchmark_trace(
        interaction: discord.Interaction,
        failure_id: int,
    ) -> None:
        if await _managed_request_context(interaction, "inspect benchmark traces") is None:
            return
        if failure_id < 1:
            await respond(interaction, "`failure_id` must be a positive integer.")
            return
        artifact = await get_live_benchmark_failure_artifact(bot.database, attempt_id=failure_id)
        if artifact is None:
            await respond(interaction, "No unexpired failure trace exists with that id.")
            return
        await try_discord_request(lambda: interaction.response.send_message(
            f"Redacted failure trace `#{failure_id}`.", ephemeral=True,
            file=discord.File(BytesIO(artifact.encode()), filename=f"nycti-live-benchmark-{failure_id}.json"),
        ))


async def _run_suite(
    bot: Any,
    *,
    mode: str,
    case_id: str | None,
    repeats: int,
) -> tuple[LiveBenchmarkSuiteResult, dict[str, int]]:
    from nycti_benchmarks.discord_context import run_agent_suite
    from nycti_benchmarks.reporting import build_live_benchmark_attempt_input
    from nycti_benchmarks.suite import load_live_benchmark_manifest

    manifest = load_live_benchmark_manifest()
    stored_ids: dict[str, int] = {}

    async def store_attempt(attempt: LiveBenchmarkAttempt) -> None:
        row_id = await save_live_benchmark_attempt(
            bot.database,
            attempt=build_live_benchmark_attempt_input(
                attempt,
                manifest_version=manifest.version,
            ),
        )
        stored_ids[attempt.attempt_id] = row_id

    result = await run_agent_suite(
        bot.agent, manifest, mode=mode, case_id=case_id, repeats=repeats, on_attempt=store_attempt,
    )
    return result, stored_ids


async def _deliver(interaction: Any, message: str, *, report: str | None = None) -> None:
    """Use a fresh attachment on each attempt. An expired interaction can fall back to its channel."""
    from nycti_benchmarks.reporting import bounded_notice

    def attachment() -> dict[str, discord.File]:
        if report is None:
            return {}
        return {"file": discord.File(BytesIO(report.encode()), filename="nycti-live-benchmark-results.md")}

    breaker = DISCORD_OUTBOUND_CIRCUIT_BREAKER
    if not interaction.is_expired():
        try:
            await try_discord_request(
                lambda: interaction.followup.send(message, ephemeral=True, **attachment()), circuit_breaker=breaker,
            )
            return
        except discord.HTTPException:
            LOGGER.warning("Benchmark followup expired; falling back to its channel.", exc_info=True)

    send = getattr(interaction.channel, "send", None)
    if not callable(send):
        LOGGER.error("Could not deliver benchmark notice: %s", message[:120])
        return
    await try_discord_request(
        lambda: send(
            bounded_notice(f"<@{interaction.user.id}> {message}", limit=1950),
            **attachment(),
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[interaction.user], replied_user=False),
        ),
        circuit_breaker=breaker,
    )


async def _managed_request_context(interaction: Any, action: str) -> tuple[int, int] | None:
    if not await require_guild(interaction, manage=action):
        return None
    channel_id, user_id = getattr(interaction.channel, "id", None), getattr(interaction.user, "id", None)
    if not isinstance(channel_id, int) or not isinstance(user_id, int):
        await respond(interaction, SERVER_ONLY_MESSAGE)
        return None
    return channel_id, user_id
