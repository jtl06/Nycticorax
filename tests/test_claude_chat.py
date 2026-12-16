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
from nycti.llm.claude_chat import ClaudeChat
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
            first.tool_turns["call"] = ["private"]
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
