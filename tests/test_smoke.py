from __future__ import annotations

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from nycti.runtime import isolated_agent
from nycti.smoke import build_smoke_result


class IsolatedRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_temp_database_and_overrides_do_not_leak_on_failure(self):
        env = {"DATABASE_URL": "never-open-this", "DISCORD_TOKEN": "test", "OPENAI_API_KEY": "test"}
        with (
            patch.dict(os.environ, env, clear=True), patch("nycti.config._load_dotenv"),
            patch("discord.Client.__init__", side_effect=AssertionError("headless run built a Discord client")),
        ):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                async with isolated_agent(model="test-model", reasoning_effort="low") as agent:
                    path = Path(agent.database.engine.url.database)
                    self.assertTrue(path.is_file())
                    self.assertEqual("test-model", agent.settings.openai_chat_model)
                    self.assertEqual("low", agent.settings.openai_reasoning_effort)
                    self.assertEqual("never-open-this", os.environ["DATABASE_URL"])
                    raise RuntimeError("stop")
            self.assertFalse(path.exists())


class SmokeResultTests(unittest.TestCase):
    def test_result_exposes_trace_and_additive_phases_without_private_metrics(self) -> None:
        result = build_smoke_result(
            prompt="Why did SNOW move?",
            answer="No company-specific catalyst surfaced.",
            depth="grounded",
            metrics={
                "end_to_end_ms": 1000,
                "context_fetch_ms": 100,
                "chat_llm_ms": 600,
                "tool_execution_wall_ms": 200,
                "memory_retrieval_ms": 50,
                "reply_send_ms": 0,
                "_diagnostic_agent_steps_json": json.dumps(
                    [{"state": "model", "latency_ms": 600}]
                ),
                "_secret_internal": "hidden",
            },
        )

        self.assertEqual("railway_headless_smoke", result["mode"])
        self.assertEqual("Why did SNOW move?", result["prompt"])
        self.assertEqual(600, result["steps"][0]["latency_ms"])
        self.assertNotIn("_secret_internal", result["metrics"])
        phases = result["phases"]
        self.assertEqual(1000, phases["timing_total_ms"])
        self.assertEqual(
            phases["timing_total_ms"],
            sum(
                value
                for key, value in phases.items()
                if key != "timing_total_ms"
            ),
        )


if __name__ == "__main__":
    unittest.main()
