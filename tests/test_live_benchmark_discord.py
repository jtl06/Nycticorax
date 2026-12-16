from __future__ import annotations

import unittest

from nycti_benchmarks.discord_context import build_live_benchmark_message_context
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
