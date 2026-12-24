import asyncio
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from nycti.chat.loop_messages import append_assistant_tool_call_message
from nycti.config import Settings, ConfigurationError
from nycti.db.session import Database
from nycti.llm.claude_budget import ClaudeBudget, WINDOW
from nycti.llm.claude_chat import ClaudeChat, PROFILES
from nycti.prompts import get_system_prompt
from nycti.runtime import open_runtime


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
