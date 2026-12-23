from db_fakes import DatabaseCase
from datetime import datetime, timedelta, timezone
from nycti.feedback_store import load_run_telemetry
import json
from types import SimpleNamespace

from tool_fakes import tool_outcome
from sqlalchemy import select
from nycti.db.models import ToolCallEvent, UsageEvent
from nycti.chat.contracts import AgentStep, StopReason
from nycti.chat.run_state import AgentRun
from nycti.chat.tool_io import ToolStatus
from nycti.chat.tool_io import RequestScope
from nycti.chat.run_telemetry import AgentRunTelemetryWriter
from nycti.agent_trace import diagnostic_json, steps_json, tool_fixtures_json
from nycti.usage import usage_logs_report


class AgentRunTelemetryTests(DatabaseCase):
    async def test_cache_report_only_counts_metered_claude_turns_in_guild(self):
        writer = AgentRunTelemetryWriter(self.database)
        for guild in (1, 2):
            run = AgentRun(messages=[], metrics={})
            for provider, reads, writes, saved, latency in (
                ("anthropic", 0, 1000, -4000, 900),
                ("anthropic", 1000, 100, 15200, 300),
                ("anthropic", 500, 0, 7800, 500),
                ("openai", 2000, 0, 99999, 20),
            ):
                run.add_step_record(state=AgentStep.MODEL, feature="chat_reply", provider=provider, status="ok",
                                    latency_ms=latency, details={"cached_prompt_tokens": reads,
                                    "cache_write_tokens": writes, "cache_savings_micro_usd": saved})
            for feature in ("chat_reply_provider_attempt", "chat_reply"):
                run.add_step_record(state=AgentStep.MODEL, feature=feature, provider="anthropic",
                                    status="ok", details={"cached_prompt_tokens": 0})
            writer.submit(run.freeze(), scope=RequestScope(guild_id=guild, user_id=3))
        await writer.close()
        now = datetime.now(timezone.utc)
        report = await usage_logs_report(self.database, since=now - timedelta(hours=1), guild_id=1, window_label="1h")
        self.assertIn("Claude cache hits=2/3 read=1,500 write=1,100 net saved=$0.0190", report)
        self.assertIn("model avg_ms hit=400 miss=900", report)
        self.assertNotIn("Claude cache", await usage_logs_report(
            self.database, since=now + timedelta(hours=1), guild_id=1, window_label="later"))

    def test_diagnostic_message_serialization_omits_image_payloads(self) -> None:
        rendered = diagnostic_json(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "inspect this"},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,secret-image"},
                        },
                    ],
                }
            ]
        )

        self.assertIn("inspect this", rendered)
        self.assertIn("[image omitted]", rendered)
        self.assertNotIn("secret-image", rendered)

    def test_diagnostic_message_serialization_omits_responses_continuation_state(self) -> None:
        rendered = diagnostic_json(
            [
                {
                    "role": "assistant",
                    "content": "",
                    "responses_output_items": [
                        {
                            "type": "reasoning",
                            "encrypted_content": "secret-reasoning-state",
                        }
                    ],
                }
            ]
        )

        self.assertIn("[Responses continuation state omitted]", rendered)
        self.assertNotIn("secret-reasoning-state", rendered)

    def test_diagnostic_steps_capture_models_providers_tokens_and_tools(self) -> None:
        run = AgentRun(messages=[])
        run.add_step_record(
            state=AgentStep.MODEL,
            feature="chat_reply_provider_attempt",
            requested_model="gpt-5.6-luna",
            active_model="deepseek-ai/DeepSeek-V4-Pro",
            provider="deepinfra",
            attempt=2,
            status="ok",
            latency_ms=123,
            prompt_tokens=100,
            completion_tokens=20,
            total_tokens=120,
            details={"native_tools": True, "finish_reason": "tool_calls"},
        )
        run.add_step_record(
            state=AgentStep.TOOLS,
            tool_name="web",
            argument_hash="abc123",
            status="ok",
            latency_ms=45,
        )

        payload = json.loads(steps_json(run.step_records))

        self.assertEqual("deepinfra", payload[0]["provider"])
        self.assertEqual("deepseek-ai/DeepSeek-V4-Pro", payload[0]["active_model"])
        self.assertEqual(120, payload[0]["total_tokens"])
        self.assertTrue(payload[0]["details"]["native_tools"])
        self.assertEqual("web", payload[1]["tool_name"])
        self.assertEqual("abc123", payload[1]["argument_hash"])

    def test_tool_fixture_serialization_preserves_status_and_arguments(self) -> None:
        rendered = tool_fixtures_json(
            [
                tool_outcome(
                    call_id="call-1",
                    tool_name="web",
                    arguments='{"queries":["current news"]}',
                    status=ToolStatus.ERROR,
                    content="provider unavailable",
                    provenance=("https://example.test/news",),
                )
            ]
        )

        payload = json.loads(rendered)
        self.assertEqual({"queries": ["current news"]}, payload[0]["arguments"])
        self.assertEqual("error", payload[0]["status"])
        self.assertEqual(["https://example.test/news"], payload[0]["provenance"])

    async def test_flush_persists_run_outcome_steps_and_usage_together(self) -> None:
        writer = AgentRunTelemetryWriter(self.database)
        metrics = {}
        run = AgentRun(messages=[], metrics=metrics)
        run.final_status = "fallback"
        run.final_failure_reason = "provider_error"
        run.stop_reason = StopReason.PROVIDER_ERROR
        run.add_step_record(
            state=AgentStep.MODEL,
            feature="chat_reply_provider_attempt",
            status="error",
            provider="clarifai",
        )
        run.add_step_record(state=AgentStep.TOOLS, tool_name="quote", status="ok", latency_ms=45)
        run.usage_records.append(
            SimpleNamespace(
                feature="chat_reply",
                provider="clarifai",
                model="test-model",
                prompt_tokens=10,
                completion_tokens=2,
                total_tokens=12,
                estimated_cost_usd=0.0,
            )
        )

        reply = run.finish("No quote.")
        record = run.freeze()
        self.assertIs(reply.steps, record.steps)
        self.assertIs(reply.usage, record.usage)
        self.assertFalse(hasattr(record, "messages"))
        self.assertFalse(hasattr(record, "outcomes"))
        run.started_at -= 60
        self.assertTrue(writer.submit(record, scope=RequestScope(guild_id=1, channel_id=2, user_id=3)))
        # The queue must not keep the mutable run alive or measure database backlog.
        run.started_at -= 60
        run.step_records.clear()
        run.usage_records.clear()
        await writer.close()

        telemetry = await load_run_telemetry(self.database, run_id=run.run_id)
        run_event = telemetry.run
        self.assertEqual(metrics["agent_latency_ms"], run_event.latency_ms)
        self.assertEqual(metrics["agent_model_turn_count"], run_event.model_turn_count)
        self.assertLess(run_event.latency_ms, 60_000)
        self.assertEqual("fallback", run_event.final_status)
        self.assertEqual("provider_error", run_event.failure_reason)
        self.assertEqual("done", telemetry.steps[-1].state)
        async with self.sessions() as session:
            tool = await session.scalar(select(ToolCallEvent))
            usage = await session.scalar(select(UsageEvent))
        self.assertEqual(("quote", "ok", 45, 3), (tool.tool_name, tool.status, tool.latency_ms, tool.user_id))
        self.assertEqual(("clarifai", 12, 1, 2, 3), (
            usage.provider, usage.total_tokens, usage.guild_id, usage.channel_id, usage.user_id,
        ))
        run.add_step_record(state=AgentStep.DONE, status="stopped")
        self.assertFalse(writer.submit(run.freeze(), scope=RequestScope(user_id=3)))

    async def test_submit_without_persistable_data_does_not_start_worker(self) -> None:
        writer = AgentRunTelemetryWriter(SimpleNamespace())  # type: ignore[arg-type]
        run = AgentRun(messages=[])
        run.add_step_record(state=AgentStep.DONE, status="stopped")

        self.assertFalse(writer.submit(run.freeze(), scope=RequestScope(guild_id=1, channel_id=2, user_id=3)))
        self.assertIsNone(writer._jobs.task)
