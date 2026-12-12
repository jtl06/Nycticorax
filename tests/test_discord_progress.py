from __future__ import annotations

import asyncio
import unittest

from nycti.discord.progress import (
    DiscordResponseProgress,
    ResponseProgressPhase,
    render_response_progress,
)
from nycti.discord.rate_limits import DiscordRateLimitCircuitBreaker


class DiscordProgressRenderingTests(unittest.TestCase):
    def test_phases_have_plain_text_fallback_and_use_available_emoji(self) -> None:
        expected = (
            (ResponseProgressPhase.CONTEXT, "Reading context"),
            (ResponseProgressPhase.MODEL, "Thinking"),
            (ResponseProgressPhase.TOOLS, "Checking sources"),
            (ResponseProgressPhase.COMPOSING, "Writing reply"),
            (ResponseProgressPhase.DELIVERING, "Preparing reply"),
        )

        for phase, label in expected:
            with self.subTest(phase=phase):
                rendered = render_response_progress(phase)
                self.assertEqual(label, rendered)
                self.assertNotIn("%", rendered)
        self.assertEqual(render_response_progress(
            ResponseProgressPhase.TOOLS, tool_names=("market_report",),
            emojis={"fatfrognote": "<:fatfrognote:123>"}, elapsed_seconds=6, symbol_count=8,
        ), "<:fatfrognote:123> Checking 8 prices · 6s")

    def test_tool_names_are_collapsed_and_slow_requests_show_cancel(self) -> None:
        rendered = render_response_progress(
            ResponseProgressPhase.TOOLS,
            tool_names=("web", "web", "quote"),
            elapsed_seconds=17,
        )

        self.assertIn("Searching the web x2, Checking prices", rendered)
        self.assertIn("17s", rendered)
        self.assertIn("/cancel", rendered)

    def test_long_tool_list_falls_back_to_call_count(self) -> None:
        rendered = render_response_progress(
            ResponseProgressPhase.TOOLS,
            tool_names=("browser_extract", "channel_ctx", "deep_research", "memory_search"),
        )

        self.assertIn("4 tool calls", rendered)


class DiscordResponseProgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_fast_request_posts_nothing(self) -> None:
        source = _FakeSourceMessage()
        progress = DiscordResponseProgress(source, delay_seconds=60).start()

        message = await progress.claim()

        self.assertIsNone(message)
        self.assertEqual([], source.replies)
        self.assertFalse(progress.is_running)

    async def test_delayed_message_uses_latest_phase_and_can_return_to_model(self) -> None:
        source = _FakeSourceMessage()
        progress = DiscordResponseProgress(
            source,
            delay_seconds=0,
            debounce_seconds=0,
        ).start()
        await progress.advance(ResponseProgressPhase.TOOLS)
        await asyncio.wait_for(source.reply_attempted.wait(), timeout=1)

        self.assertEqual(1, len(source.replies))
        self.assertIn("Checking sources", source.replies[0])
        await progress.advance(ResponseProgressPhase.MODEL)
        self.assertEqual(ResponseProgressPhase.MODEL, progress.phase)

        await progress.advance(ResponseProgressPhase.COMPOSING)
        await asyncio.wait_for(source.progress_message.edit_attempted.wait(), timeout=1)
        message = await progress.claim()

        self.assertIs(source.progress_message, message)
        self.assertEqual(1, len(source.progress_message.edits))
        self.assertIn("Writing reply", source.progress_message.edits[0])
        self.assertEqual(1, len(source.replies))
        self.assertFalse(progress.is_running)

    async def test_rapid_updates_are_debounced_into_latest_phase(self) -> None:
        source = _FakeSourceMessage()
        progress = DiscordResponseProgress(
            source,
            delay_seconds=0,
            debounce_seconds=0.03,
        ).start()
        await asyncio.wait_for(source.reply_attempted.wait(), timeout=1)

        await progress.advance(ResponseProgressPhase.MODEL)
        await progress.advance(ResponseProgressPhase.TOOLS)
        await progress.advance(ResponseProgressPhase.COMPOSING)
        await asyncio.wait_for(source.progress_message.edit_attempted.wait(), timeout=1)
        await asyncio.sleep(0.01)
        await progress.claim()

        self.assertEqual(1, len(source.progress_message.edits))
        self.assertIn("Writing reply", source.progress_message.edits[0])

    async def test_tool_activity_lists_calls_and_followup_model_reviews_results(self) -> None:
        source = _FakeSourceMessage()
        progress = DiscordResponseProgress(
            source,
            delay_seconds=0,
            debounce_seconds=0,
        ).start()
        await asyncio.wait_for(source.reply_attempted.wait(), timeout=1)

        await progress.advance(
            ResponseProgressPhase.TOOLS,
            tool_names=("web", "web", "quote"),
        )
        await asyncio.wait_for(source.progress_message.edit_attempted.wait(), timeout=1)
        self.assertIn("Searching the web x2, Checking prices", source.progress_message.edits[-1])
        source.progress_message.edit_attempted.clear()

        await progress.advance(ResponseProgressPhase.MODEL)
        await asyncio.wait_for(source.progress_message.edit_attempted.wait(), timeout=1)
        await progress.claim()

        self.assertIn("Reviewing results", source.progress_message.edits[-1])

    async def test_reply_failure_is_fail_open(self) -> None:
        source = _FakeSourceMessage(fail_reply=True)
        progress = DiscordResponseProgress(source, delay_seconds=0).start()
        await asyncio.wait_for(source.reply_attempted.wait(), timeout=1)

        message = await progress.claim()

        self.assertIsNone(message)
        self.assertFalse(progress.is_running)

    async def test_edit_failure_is_fail_open(self) -> None:
        source = _FakeSourceMessage(fail_edit=True)
        progress = DiscordResponseProgress(
            source,
            delay_seconds=0,
            debounce_seconds=0,
        ).start()
        await asyncio.wait_for(source.reply_attempted.wait(), timeout=1)

        await progress.advance(ResponseProgressPhase.MODEL)
        await asyncio.wait_for(source.progress_message.edit_attempted.wait(), timeout=1)
        message = await progress.claim()

        self.assertIs(source.progress_message, message)
        self.assertEqual([], source.progress_message.edits)
        self.assertFalse(progress.is_running)

    async def test_idle_progress_message_has_no_timer_driven_edits(self) -> None:
        source = _FakeSourceMessage()
        progress = DiscordResponseProgress(
            source,
            delay_seconds=0,
            debounce_seconds=0,
        ).start()
        await asyncio.wait_for(source.reply_attempted.wait(), timeout=1)

        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(
                source.progress_message.edit_attempted.wait(),
                timeout=0.03,
            )
        await progress.claim()

        self.assertEqual([], source.progress_message.edits)

    async def test_progress_reply_429_opens_shared_cooldown(self) -> None:
        breaker = DiscordRateLimitCircuitBreaker(default_cooldown_seconds=60)
        source = _FakeSourceMessage(reply_error=_FakeDiscordRateLimit())
        progress = DiscordResponseProgress(
            source,
            delay_seconds=0,
            circuit_breaker=breaker,
        ).start()
        await asyncio.wait_for(source.reply_attempted.wait(), timeout=1)

        self.assertIsNone(await progress.claim())
        self.assertTrue(breaker.is_open)

    async def test_stale_progress_cleanup_waits_for_cooldown(self) -> None:
        now = 100.0
        sleep_started = asyncio.Event()
        release_sleep = asyncio.Event()

        def clock() -> float:
            return now

        async def advance_clock(seconds: float) -> None:
            nonlocal now
            sleep_started.set()
            await release_sleep.wait()
            now += seconds

        breaker = DiscordRateLimitCircuitBreaker(
            default_cooldown_seconds=60,
            clock=clock,
        )
        source = _FakeSourceMessage()
        progress = DiscordResponseProgress(
            source,
            delay_seconds=0,
            circuit_breaker=breaker,
            sleep=advance_clock,
        ).start()
        await asyncio.wait_for(source.reply_attempted.wait(), timeout=1)
        await progress.claim()
        breaker.record_exception(_FakeDiscordRateLimit())

        await progress.discard()
        await asyncio.wait_for(sleep_started.wait(), timeout=1)
        self.assertFalse(source.progress_message.deleted)

        release_sleep.set()
        await asyncio.wait_for(progress.wait_for_deferred_cleanup(), timeout=1)
        self.assertTrue(source.progress_message.deleted)

    async def test_discard_stops_worker_and_deletes_posted_message(self) -> None:
        source = _FakeSourceMessage()
        progress = DiscordResponseProgress(source, delay_seconds=0).start()
        await asyncio.wait_for(source.reply_attempted.wait(), timeout=1)

        await progress.discard()

        self.assertTrue(source.progress_message.deleted)
        self.assertFalse(progress.is_running)

    async def test_claimed_message_is_deleted_until_final_reply_replaces_it(self) -> None:
        source = _FakeSourceMessage()
        progress = DiscordResponseProgress(source, delay_seconds=0).start()
        await asyncio.wait_for(source.reply_attempted.wait(), timeout=1)

        self.assertIs(source.progress_message, await progress.claim())
        await progress.discard()

        self.assertTrue(source.progress_message.deleted)

    async def test_replaced_message_is_retained_during_cleanup(self) -> None:
        source = _FakeSourceMessage()
        progress = DiscordResponseProgress(source, delay_seconds=0).start()
        await asyncio.wait_for(source.reply_attempted.wait(), timeout=1)

        self.assertIs(source.progress_message, await progress.claim())
        progress.mark_resolved()
        await progress.discard()

        self.assertFalse(source.progress_message.deleted)

    async def test_cancelled_claim_does_not_leave_worker_running(self) -> None:
        edit_release = asyncio.Event()
        source = _FakeSourceMessage(edit_release=edit_release)
        progress = DiscordResponseProgress(
            source,
            delay_seconds=0,
            debounce_seconds=0,
        ).start()
        await asyncio.wait_for(source.reply_attempted.wait(), timeout=1)
        await progress.advance(ResponseProgressPhase.MODEL)
        await asyncio.wait_for(source.progress_message.edit_attempted.wait(), timeout=1)

        claim_task = asyncio.create_task(progress.claim())
        await asyncio.sleep(0)
        claim_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await claim_task

        await progress.discard()

        self.assertFalse(progress.is_running)
        self.assertTrue(source.progress_message.deleted)


class _FakeProgressMessage:
    def __init__(
        self,
        *,
        fail_edit: bool = False,
        edit_release: asyncio.Event | None = None,
    ) -> None:
        self.fail_edit = fail_edit
        self.edit_release = edit_release
        self.edits: list[str] = []
        self.edit_attempted = asyncio.Event()
        self.deleted = False

    async def edit(self, *, content: str) -> _FakeProgressMessage:
        self.edit_attempted.set()
        if self.edit_release is not None:
            await self.edit_release.wait()
        if self.fail_edit:
            raise RuntimeError("edit unavailable")
        self.edits.append(content)
        return self

    async def delete(self) -> None:
        self.deleted = True


class _FakeSourceMessage:
    def __init__(
        self,
        *,
        fail_reply: bool = False,
        fail_edit: bool = False,
        edit_release: asyncio.Event | None = None,
        reply_error: Exception | None = None,
    ) -> None:
        self.fail_reply = fail_reply
        self.reply_error = reply_error
        self.replies: list[str] = []
        self.reply_attempted = asyncio.Event()
        self.progress_message = _FakeProgressMessage(
            fail_edit=fail_edit,
            edit_release=edit_release,
        )

    async def reply(
        self,
        content: str,
        *,
        mention_author: bool,
    ) -> _FakeProgressMessage:
        self.reply_attempted.set()
        if self.reply_error is not None:
            raise self.reply_error
        if self.fail_reply:
            raise RuntimeError("reply unavailable")
        if mention_author:
            raise AssertionError("Progress replies must not mention the author")
        self.replies.append(content)
        return self.progress_message


class _FakeDiscordRateLimit(Exception):
    status = 429


if __name__ == "__main__":
    unittest.main()
