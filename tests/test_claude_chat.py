import asyncio
from dataclasses import replace
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select

from nycti.chat.loop_messages import append_assistant_tool_call_message
from nycti.config import Settings, ConfigurationError
from nycti.db.models import Memory, UsageEvent
from nycti.db.session import Database
from nycti.llm.claude_budget import ClaudeBudget, WINDOW
from nycti.llm.claude_chat import ClaudeChat, PROFILES
from nycti.llm.types import LLMUsage
from nycti.memory.background import BackgroundMemoryWriter
from nycti.memory.extractor import complete_memory
from nycti.prompts import get_system_prompt
from nycti.runtime import build_application, open_runtime


class ClaudeChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = Settings.from_env({
            "DISCORD_TOKEN": "test", "OPENAI_API_KEY": "test",
            "DATABASE_URL": f"sqlite:///{folder.name}/budget.db", "ANTHROPIC_API_KEY": "dummy",
            "ANTHROPIC_CREDIT": "200", "ANTHROPIC_CHAT_PROFILE": "fable-low-fast",
        })
        self.db = Database(self.settings)
        self.addAsyncCleanup(self.db.engine.dispose)
        await self.db.init_models()
        self.now = 1_800_000_000
        self.budget = ClaudeBudget(self.db, self.settings.anthropic_credit_usd, clock=lambda: self.now)
        self.assertEqual(self.budget.limit, 180_000_000)
        self.fallback = SimpleNamespace(settings=self.settings,
            complete_chat_turn=AsyncMock(return_value="overflow"))
        self.kwargs = dict(model="gpt-6.1-sol", feature="chat_reply", request_timeout_seconds=3,
            messages=[{"role": "system", "content": "Answer briefly."}, {"role": "user", "content": "Quote AMD"}],
            tools=[{"type": "function", "function": {"name": "quote", "parameters": {"type": "object"}}}],
            max_tokens=1000, temperature=0.7, use_native_tools=True, reasoning_effort_override=None,
            request_max_retries=0)

    def chat(self, respond):
        http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(http.aclose)
        return ClaudeChat(self.fallback, budget=self.budget, http=http)

    async def test_runtime_shares_pool_but_not_conversation_state(self):
        async with open_runtime(self.settings) as runtime:
            self.assertIsNone(runtime.memory_client)
            self.assertEqual(self.settings.memory_model, self.settings.openai_memory_model)
            first = runtime.foreground_factory()
            first.disabled = True
            first.tool_turns["call"] = (b"prefix", [{"type": "thinking", "thinking": "private"}])
            second = runtime.foreground_factory()
            self.assertFalse(second.disabled)
            self.assertEqual(second.tool_turns, {})
            self.assertIs(first.http, second.http)
            self.assertIs(first.budget, second.budget)
            self.assertIs(second.fallback, runtime.llm_client)
            self.assertFalse(first.http.is_closed)
        self.assertTrue(first.http.is_closed)

    async def test_memory_and_consolidation_use_sonnet_with_chat_budget_but_separate_models(self):
        settings = replace(self.settings, anthropic_chat_profile="opus-5-6-medium",
                           anthropic_memory_profile="sonnet-5-6-medium", openai_memory_model="gpt-5.6-luna",
                           memory_consolidation_min_memories=3, anthropic_spend_cap_usd=80)
        facts = [dict(evidence=f"I prefer {value}.", predicate=key, memory=f"Prefers {value}", value=value,
                      confidence=0.99, category="preference") for key, value in
                 (("editor", "Helix"), ("language", "Rust"), ("os", "Linux"))]
        outputs = iter([dict(should_store=True, contains_sensitive=False, facts=facts),
                        dict(should_consolidate=True, summary="Uses Helix for Rust on Linux.", source_ids=[1, 2, 3])])
        requests = []

        def respond(req):
            requests.append(json.loads(req.content))
            return httpx.Response(200, json={
                "model": "claude-sonnet-5-6", "usage": {"input_tokens": 100, "output_tokens": 20},
                "stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(next(outputs))}],
            })

        async with open_runtime(settings) as runtime, httpx.AsyncClient(transport=httpx.MockTransport(respond)) as mock:
            chat = runtime.foreground_factory()
            self.assertEqual("claude-opus-5-6", chat.model)
            self.assertEqual("claude-sonnet-5-6", settings.memory_model)
            self.assertIs(chat.budget, runtime.memory_client.budget)
            self.assertIs(chat.http, runtime.memory_client.http)
            agent, services = build_application(runtime)
            self.addAsyncCleanup(agent.close)
            writer = BackgroundMemoryWriter(settings=settings, database=runtime.database, memory_service=services.memory)
            async with runtime.database.session_factory.begin() as db:
                await services.memory.set_enabled(db, 1, True)
            with (patch.object(chat.http, "post", mock.post),
                  patch.object(runtime.llm_client, "complete_chat_turn", new_callable=AsyncMock) as fallback):
                for user in (2, 1):
                    await writer.run(user_id=user, guild_id=1, channel_id=2, source_message_id=user,
                                     current_message=" ".join(f["evidence"] for f in facts), recent_context="")
                fallback.assert_not_awaited()
            self.assertEqual([560, 480], [r["max_tokens"] for r in requests])
            for request in requests:
                self.assertEqual("claude-sonnet-5-6", request["model"])
                self.assertEqual({"effort": "medium"}, request["output_config"])
                self.assertIsInstance(request["system"], str)
                self.assertNotIn("tools", request)
                self.assertNotIn("speed", request)
            async with runtime.database.session() as db:
                events = list(await db.scalars(select(UsageEvent).order_by(UsageEvent.id)))
                notes = list(await db.scalars(select(Memory).order_by(Memory.id)))
            self.assertEqual(["memory_extract", "memory_consolidate"], [e.feature for e in events])
            self.assertEqual({("anthropic", "claude-sonnet-5-6", 0.0004, 1)},
                             {(e.provider, e.model, e.estimated_cost_usd, e.user_id) for e in events})
            self.assertEqual(["fact", "fact", "fact", "summary"], [m.memory_kind for m in notes])
            self.assertEqual({1}, {m.user_id for m in notes})
            self.assertIsNotNone(await chat.budget.reserve(80_000_000 - 800))
            self.assertIsNone(await chat.budget.reserve(1))
            with patch.object(runtime.llm_client, "create_embedding", new_callable=AsyncMock) as embed:
                await services.memory.llm_client.create_embedding(model="gemini", feature="memory_store_embed", text="test")
                embed.assert_awaited_once_with(model="gemini", feature="memory_store_embed", text="test")

    async def test_memory_only_fallback_does_not_disable_later_sonnet_calls(self):
        settings = replace(self.settings, anthropic_chat_profile="", anthropic_memory_profile="sonnet-5-6-medium",
                           openai_memory_model="gpt-5.6-luna")
        async with open_runtime(settings) as runtime:
            self.assertIsNone(runtime.foreground_factory)
            client = runtime.memory_client
            fallback = SimpleNamespace(text="fallback", usage=LLMUsage("memory_extract", "gpt-5.6-luna", 1, 1, 2, 0))
            ok = httpx.Response(200, request=httpx.Request("POST", "https://example.invalid"), json={
                "model": "claude-sonnet-5-6", "usage": {"input_tokens": 100, "output_tokens": 20},
                "content": [{"type": "text", "text": "recovered"}], "stop_reason": "end_turn",
            })
            with (patch.object(runtime.llm_client, "complete_chat_turn", return_value=fallback) as overflow,
                  patch.object(client.http, "post", side_effect=[httpx.Response(429), ok]) as post):
                for expected in ("fallback", "recovered", "fallback"):
                    result = await complete_memory(client, settings.openai_memory_model, feature="memory_extract",
                                                   system="system", prompt="prompt", max_tokens=560)
                    self.assertEqual(expected, result.text)
                    if expected == "recovered":
                        client.budget.limit = 0
                self.assertEqual(2, post.await_count)
                self.assertEqual(2, overflow.await_count)
                self.assertEqual("gpt-5.6-luna", overflow.await_args.kwargs["model"])
                self.assertEqual(8, overflow.await_args.kwargs["request_timeout_seconds"])
                self.assertEqual(0, overflow.await_args.kwargs["request_max_retries"])

    def test_memory_only_profile_requires_sonnet_56_credentials_and_credit(self):
        env = {"DISCORD_TOKEN": "test", "OPENAI_API_KEY": "test", "DATABASE_URL": "sqlite:///:memory:",
               "ANTHROPIC_MEMORY_PROFILE": "sonnet-5-6-medium", "ANTHROPIC_API_KEY": "test", "ANTHROPIC_CREDIT": "100"}
        self.assertEqual("claude-sonnet-5-6", Settings.from_env(env).memory_model)
        for change, reason in (({"ANTHROPIC_MEMORY_PROFILE": "sonnet-medium"}, "ANTHROPIC_MEMORY_PROFILE"),
                               ({"ANTHROPIC_API_KEY": ""}, "ANTHROPIC_API_KEY"),
                               ({"ANTHROPIC_CREDIT": "0"}, "ANTHROPIC_CREDIT")):
            with self.subTest(change=change), self.assertRaisesRegex(ConfigurationError, reason):
                Settings.from_env(env | change)

    async def test_concurrent_and_restart_and_rolling_boundary(self):
        a, b = await asyncio.gather(self.budget.reserve(100_000_000), self.budget.reserve(100_000_000))
        self.assertEqual(sum(bool(t) for t in (a, b)), 1)
        await self.budget.settle(a or b, 90_000_000)
        self.now += 86400
        new = ClaudeBudget(self.db, 200, clock=lambda: self.now)
        self.assertIsNotNone(await new.reserve(90_000_000))
        self.now += WINDOW - 86401
        self.assertIsNone(await new.reserve(1))
        self.now += 1
        self.assertIsNotNone(await new.reserve(90_000_000))
        self.assertIsNone(await new.reserve(1))

    async def test_lower_cap_keeps_prior_spend_across_profile_change(self):
        ticket = await self.budget.reserve(40_000_000)
        await self.budget.settle(ticket, 35_000_000)
        settings = Settings.from_env({
            "DISCORD_TOKEN": "test", "OPENAI_API_KEY": "test", "DATABASE_URL": self.settings.database_url,
            "ANTHROPIC_API_KEY": "dummy", "ANTHROPIC_CHAT_PROFILE": "opus-5-6-medium",
            "ANTHROPIC_CREDIT": "200", "ANTHROPIC_SPEND_CAP_USD": "80",
        })
        async with open_runtime(settings) as runtime:
            chat = runtime.foreground_factory()
            self.assertEqual("claude-opus-5-6", chat.model)
            budget = chat.budget
            budget.clock = lambda: self.now
            self.assertEqual(80_000_000, budget.limit)
            self.assertIsNone(await budget.reserve(45_000_001))
            self.assertIsNotNone(await budget.reserve(45_000_000))
            self.assertIsNone(await budget.reserve(1))
            self.now += WINDOW
            self.assertIsNotNone(await budget.reserve(80_000_000))

    def test_dollar_cap_can_only_lower_the_credit_guard(self):
        self.assertEqual(180_000_000, ClaudeBudget(self.db, 200, cap_usd=250).limit)
        self.assertEqual(0, ClaudeBudget(self.db, 200, cap_usd=0).limit)
        for value in ("-1", "80.5", "free"):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigurationError, "ANTHROPIC_SPEND_CAP_USD"):
                Settings.from_env({"DISCORD_TOKEN": "test", "OPENAI_API_KEY": "test",
                                   "DATABASE_URL": "sqlite://", "ANTHROPIC_SPEND_CAP_USD": value})

    async def test_fast_tool_roundtrip_and_settlement(self):
        requests = []
        def respond(request):
            requests.append(json.loads(request.content))
            first = len(requests) == 1
            return httpx.Response(200, json={"usage": {"input_tokens": 100, "output_tokens": 20},
                "stop_reason": "tool_use" if first else "end_turn",
                "content": [{"type": "thinking", "thinking": "private", "signature": "sig"},
                            {"type": "tool_use", "id": "q", "name": "quote", "input": {"symbols": ["AMD"]}}]
                           if first else [{"type": "text", "text": "AMD $100."}]})
        chat = self.chat(respond)
        first = await chat.complete_chat_turn(**self.kwargs)
        self.assertEqual(first.usage.estimated_cost_usd, 0.0032)
        self.assertEqual(requests[0]["speed"], "fast")
        self.assertEqual(requests[0]["output_config"]["effort"], "low")
        messages = self.kwargs["messages"]
        append_assistant_tool_call_message(messages, first)
        messages.append({"role": "tool", "tool_call_id": "q", "content": "AMD USD 100"})
        final = await chat.complete_chat_turn(**self.kwargs)
        self.assertEqual(final.text, "AMD $100.")
        self.assertNotIn("private", str(messages))
        self.assertEqual(requests[1]["messages"][-2]["content"][0]["signature"], "sig")
        self.assertEqual(requests[1]["messages"][-1]["content"][0]["tool_use_id"], "q")
        self.assertIsNotNone(await self.budget.reserve(180_000_000 - 6400))
        self.assertIsNone(await self.budget.reserve(1))
        self.assertEqual(await chat.complete_chat_turn(**self.kwargs), "overflow")
        self.fallback.complete_chat_turn.assert_awaited_once_with(**self.kwargs)
        self.assertEqual(len(requests), 2)

    async def test_cache_only_static_prefix_and_settle_all_token_buckets(self):
        calls = []
        # An initial write, a fully cached prompt, and a partial hit plus a small write.
        usage = iter([(80, 1000, 0), (0, 0, 1000), (50, 100, 900)])

        def respond(req):
            calls.append(json.loads(req.content))
            fresh, write, read = next(usage)
            return httpx.Response(200, json={
                "model": "claude-fable-5-2", "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": fresh, "output_tokens": 10, "speed": "fast",
                          "cache_creation_input_tokens": write, "cache_read_input_tokens": read,
                          "cache_creation": {"ephemeral_5m_input_tokens": write, "ephemeral_1h_input_tokens": 0}},
            })

        for name, total, read, write, cost, delta in (
            ("A", 1080, 0, 1000, 22080, -4000), ("B", 1000, 1000, 0, 1200, 15600),
            ("C", 1050, 900, 100, 3960, 13640),
        ):
            messages = [{"role": "system", "content": get_system_prompt()},
                        {"role": "system", "content": "Request-specific notes " + name},
                        {"role": "user", "content": "Memory, timestamp and message " + name}]
            turn = await self.chat(respond).complete_chat_turn(**(self.kwargs | {"messages": messages}))
            emitted = turn.usage
            self.assertEqual((total, total+10, read, write, cost / 1e6, delta), (
                emitted.prompt_tokens, emitted.total_tokens, emitted.cached_prompt_tokens,
                emitted.cache_write_tokens, emitted.estimated_cost_usd, emitted.cache_savings_micro_usd))
            body = calls[-1]
            self.assertEqual({"type": "text", "text": get_system_prompt(),
                              "cache_control": {"type": "ephemeral", "ttl": "5m"}}, body["system"][0])
            self.assertEqual(1, json.dumps(body).count('"cache_control":'))
            self.assertEqual(messages[1]["content"], body["system"][1]["text"])
            self.assertEqual(messages[2]["content"], body["messages"][0]["content"][0]["text"])
        self.assertIsNotNone(await self.budget.reserve(180_000_000 - 27240))
        self.assertIsNone(await self.budget.reserve(1))

    def test_fractional_microdollars_round_up_once_per_call(self):
        for profile, cold, warm in (("fable-low-fast", 20, 4), ("fable-low-standard", 10, 2),
                                    ("opus-medium", 5, 2), ("sonnet-medium", 3, 1)):
            rates = PROFILES[profile]
            self.assertEqual(cold, rates.reserve_cost(1, 0, cacheable=True))
            self.assertEqual(warm, rates.charge(0, 0, read=10))
            self.assertEqual(1, rates.charge(0, 0, read=1))
        self.assertEqual(3, PROFILES["sonnet-medium"].charge(0, 0, write=1, read=5))

    async def test_malformed_cache_usage_keeps_full_hold_without_retry(self):
        self.kwargs["messages"][0]["content"] = get_system_prompt()
        for bad in ({"cache_read_input_tokens": -1}, {"cache_creation_input_tokens": 0.1},
                    {"cache_read_input_tokens": True}, {"cache_read_input_tokens": 200000},
                    {"cache_creation_input_tokens": 1, "cache_creation": {"ephemeral_1h_input_tokens": 1}},
                    {"cache_creation_input_tokens": 10, "cache_creation": {"ephemeral_5m_input_tokens": 1}}):
            chat = self.chat(lambda _: httpx.Response(200, json={
                "usage": {"input_tokens": 1, "output_tokens": 10, **bad},
                "stop_reason": "end_turn", "content": [{"type": "text", "text": "wrong"}],
            }))
            self.assertEqual("overflow", await chat.complete_chat_turn(**self.kwargs))
        self.assertIsNone(await self.budget.reserve(180_000_000 - 100000))

    async def test_refreshing_evidence_only_drops_thinking_bound_to_the_edited_prefix(self):
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            key = str(len(requests))
            return httpx.Response(200, json={
                "usage": {"input_tokens": 100, "output_tokens": 20}, "stop_reason": "tool_use",
                "content": [
                    {"type": "thinking", "thinking": "private", "signature": key},
                    {"type": "redacted_thinking", "data": "hidden"},
                    {"type": "text", "text": "Checking."},
                    {"type": "tool_use", "id": key, "name": "quote", "input": {"symbols": ["AMD"]}},
                ],
            })

        chat = self.chat(respond)
        messages = self.kwargs["messages"]
        for n in (1, 2, 3):
            turn = await chat.complete_chat_turn(**self.kwargs)
            append_assistant_tool_call_message(messages, turn)
            messages.append({"role": "tool", "tool_call_id": str(n), "content": "price"})
            if n == 1:
                ledger = {"role": "user", "content": "first ledger"}
                messages.append(ledger)
            elif n == 2:
                messages.remove(ledger)
                messages.append({"role": "user", "content": "combined ledger"})

        replay = chat._payload(messages, self.kwargs["tools"], 1000)["messages"]
        self.assertEqual("1", replay[1]["content"][0]["signature"])
        self.assertEqual(["text", "tool_use"], [b["type"] for b in replay[3]["content"]])
        self.assertEqual("2", replay[3]["content"][1]["id"])
        self.assertEqual("2", replay[4]["content"][0]["tool_use_id"])
        self.assertEqual("3", replay[5]["content"][0]["signature"])
        self.assertNotIn("private", str(messages))
        for changed, tools in ((messages, []), ([dict(messages[0], content="Changed"), *messages[1:]], self.kwargs["tools"])):
            wire = chat._payload(changed, tools, 1000)
            self.assertNotIn("thinking", str(wire))
            self.assertEqual(3, sum(m["role"] == "assistant" for m in wire["messages"]))
        self.fallback.complete_chat_turn.assert_not_awaited()

    async def test_timeout_keeps_hold_and_does_not_retry(self):
        self.settings.anthropic_chat_profile = "opus-medium"
        requests = []
        def timeout(request):
            requests.append(json.loads(request.content))
            raise httpx.ReadTimeout("timeout")
        chat = self.chat(timeout)
        for _ in range(2):
            self.assertEqual(await chat.complete_chat_turn(**self.kwargs), "overflow")
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["model"], "claude-opus-5-5")
        self.assertNotIn("speed", requests[0])
        self.assertIsNone(await self.budget.reserve(180_000_000))

    async def test_rejection_releases_hold(self):
        chat = self.chat(lambda req: httpx.Response(429))
        self.assertEqual(await chat.complete_chat_turn(**self.kwargs), "overflow")
        self.assertIsNotNone(await self.budget.reserve(180_000_000))

    def test_explicit_profile_requires_credentials_and_credit(self):
        with self.assertRaises(ConfigurationError):
            Settings(discord_token="test", openai_api_key="test", database_url="sqlite://",
                     anthropic_chat_profile="opus-medium")
