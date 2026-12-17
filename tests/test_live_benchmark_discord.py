from __future__ import annotations

import unittest

from nycti.chat.tool_io import RequestScope, ToolStatus
from nycti_benchmarks.discord_context import build_live_benchmark_message_context
from nycti_benchmarks.fixtures import LiveBenchmarkFixtureExecutor
from nycti_benchmarks.contracts import LIVE_BENCHMARK_FIXTURE_NOW
from nycti_benchmarks.suite import load_live_benchmark_manifest


class LiveBenchmarkDiscordContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_synthetic_reply_chain_uses_production_context_collector(self) -> None:
        case = load_live_benchmark_manifest().get_case("fixture-discord-reply-time")

        result = await build_live_benchmark_message_context(
            case,
            channel_context_limit=12,
            now=LIVE_BENCHMARK_FIXTURE_NOW,
        )

        rendered = "\n".join(result.context_lines)
        self.assertIn("[reply depth 1]", rendered)
        self.assertIn("MemberA: Launch moved to Thursday at 8 PM.", rendered)
        self.assertIn("MemberB: Are we still launching Nightjar on Friday?", rendered)
        self.assertIn("benchmark: when is it?", rendered)
        self.assertEqual((), result.image_attachment_urls)
        self.assertIn("ctx_discord_ms", result.timing_metrics or {})

    async def test_history_tool_searches_only_the_case_channel_through_the_real_handler(self):
        async def replay(case_id, arguments):
            case = load_live_benchmark_manifest().get_case(case_id)
            context = await build_live_benchmark_message_context(
                case, channel_context_limit=12, now=LIVE_BENCHMARK_FIXTURE_NOW,
            )
            self.assertNotIn("seafoam", "\n".join(context.context_lines))
            executor = LiveBenchmarkFixtureExecutor(history=context.history)
            return await executor.execute(tool_name="channel_ctx", arguments=arguments, scope=RequestScope(user_id=1))

        search = '{"mode":"search","speaker":"Rowan","query":"keycaps"}'
        hit = await replay("fixture-history-speaker", search)
        self.assertEqual(ToolStatus.OK, hit.status)
        self.assertEqual(1, hit.metrics["channel_context_fetch_count"])
        self.assertIn("Rowan: For the keycaps I settled on seafoam.", hit.content)
        self.assertNotIn("plum", hit.content)
        raw = await replay("fixture-history-speaker", '{"mode":"raw"}')
        self.assertIn("seafoam", raw.content)
        self.assertNotIn("mailroom", raw.content)
        miss = await replay("fixture-history-miss", search)
        self.assertEqual(ToolStatus.EMPTY, miss.status)
        self.assertNotIn("seafoam", miss.content)
        older = await replay("fixture-channel-decision", '{"mode":"raw"}')
        for fact in ("Thursday, June 18", "16:00 UTC", "Marcus", "forced refresh", "go/no-go"):
            self.assertIn(fact, older.content)

    async def test_empty_synthetic_context_does_no_collection_work(self) -> None:
        case = load_live_benchmark_manifest().get_case("fixture-quick-recursion")

        result = await build_live_benchmark_message_context(
            case,
            channel_context_limit=12,
            now=LIVE_BENCHMARK_FIXTURE_NOW,
        )

        self.assertEqual((), result.context_lines)
        self.assertEqual({}, result.timing_metrics)


if __name__ == "__main__":
    unittest.main()
