import asyncio
from types import SimpleNamespace
import unittest

from nycti.chat.loop_messages import append_assistant_tool_call_message
from llm_fakes import FakeTransport
from nycti.llm.client import OpenAIClient
from nycti.llm.responses_adapter import (
    build_responses_request, parse_responses_turn, should_use_responses_api,
)


class ResponsesAdapterTests(unittest.TestCase):
    def test_responses_routes_only_on_openai(self) -> None:
        for model in ("gpt-6.1-terra", "gpt-6.1-terra-2026-10-01", "gpt-5.6-terra",
                      "gpt-6.1-sol", "gpt-6.1-sol-2026-10-01"):
            self.assertTrue(should_use_responses_api(provider_name="openai", model=model))
            self.assertFalse(should_use_responses_api(provider_name="api.deepinfra.com", model=model))
        self.assertFalse(should_use_responses_api(provider_name="openai", model="gpt-4.1-nano"))

    def test_terra_61_parallel_tool_round_trip(self) -> None:
        self._parallel_tool_round_trip("gpt-6.1-terra", "high")

    def test_sol_medium_parallel_tool_round_trip(self) -> None:
        self._parallel_tool_round_trip("gpt-6.1-sol", "medium")

    def _parallel_tool_round_trip(self, model, effort):
        client = OpenAIClient(_settings(openai_chat_model=model, openai_reasoning_effort=effort))
        calls = []

        async def fake_create(**request_kwargs):
            calls.append(request_kwargs)
            self.assertEqual(model, request_kwargs["model"])
            self.assertEqual({"effort": effort}, request_kwargs["reasoning"])
            self.assertNotIn("temperature", request_kwargs)
            return {
                "model": model, "status": "completed",
                "output_text": "Both results checked." if len(calls) == 2 else "",
                "output": [] if len(calls) == 2 else [
                    {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"},
                    *[
                        {"type": "function_call", "id": f"fc_{i}", "call_id": f"call_{i}",
                         "name": "web", "arguments": '{"query":"latest"}'}
                        for i in (1, 2)
                    ],
                ],
                "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
            }

        client.transport = FakeTransport(response_create=fake_create)

        async def run():
            messages = [{"role": "user", "content": "Check both sources."}]
            kwargs = dict(model=model, feature="chat_reply", max_tokens=700,
                          temperature=0.7, tools=[_web_tool()])
            first = await client.complete_chat_turn(messages=messages, **kwargs)
            self.assertEqual(2, len(first.tool_calls))
            append_assistant_tool_call_message(messages, first)
            for call in first.tool_calls:
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "name": call.name, "content": "Verified result"})
            final = await client.complete_chat_turn(messages=messages, **kwargs)
            self.assertEqual("Both results checked.", final.text)

        asyncio.run(run())
        self.assertEqual(2, len(calls))
        self.assertTrue(calls[0]["parallel_tool_calls"])
        items = calls[1]["input"]
        self.assertEqual("opaque", next(x for x in items if x.get("type") == "reasoning")["encrypted_content"])
        self.assertEqual(["call_1", "call_2"], [
            x["call_id"] for x in items if x.get("type") == "function_call_output"
        ])

    def test_converts_chat_history_tools_and_images(self) -> None:
        request = build_responses_request(
            model="gpt-5.6-luna",
            messages=[
                {"role": "system", "content": "Be concise."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Read this."},
                        {
                            "type": "image_url",
                            "image_url": {"url": "https://cdn.example/chart.png"},
                        },
                    ],
                },
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "web", "arguments": '{"query":"latest"}'},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_1",
                    "name": "web",
                    "content": "fresh result",
                },
            ],
            max_tokens=700,
            temperature=0.7,
            reasoning_effort="high",
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "web",
                        "description": "Search",
                        "parameters": {"type": "object"},
                    },
                }
            ],
        )

        self.assertNotIn("instructions", request)
        self.assertEqual(request["reasoning"], {"effort": "high"})
        self.assertEqual(request["include"], ["reasoning.encrypted_content"])
        self.assertEqual(request["max_output_tokens"], 700)
        self.assertFalse(request["store"])
        self.assertNotIn("temperature", request)
        self.assertTrue(str(request["prompt_cache_key"]).startswith("nycti-agent-"))
        self.assertEqual(
            request["extra_body"],
            {"prompt_cache_options": {"mode": "implicit", "ttl": "30m"}},
        )
        self.assertEqual(request["tools"][0]["name"], "web")
        self.assertEqual(request["input"][0]["role"], "developer")
        self.assertEqual(
            request["input"][0]["content"][0]["prompt_cache_breakpoint"],
            {"mode": "explicit"},
        )
        self.assertEqual(request["input"][1]["content"][1]["type"], "input_image")
        self.assertEqual(request["input"][2]["type"], "function_call")
        self.assertEqual(request["input"][3]["type"], "function_call_output")

    def test_cache_key_ignores_dynamic_user_content(self) -> None:
        common = {
            "model": "gpt-5.6-terra",
            "max_tokens": 100,
            "temperature": 0.7,
            "reasoning_effort": "low",
            "tools": None,
        }
        first = build_responses_request(
            messages=[
                {"role": "system", "content": "Stable instructions."},
                {"role": "user", "content": "First request."},
            ],
            **common,
        )
        second = build_responses_request(
            messages=[
                {"role": "system", "content": "Stable instructions."},
                {"role": "user", "content": "Different request."},
            ],
            **common,
        )

        self.assertEqual(first["prompt_cache_key"], second["prompt_cache_key"])

    def test_fast_service_tier_is_forwarded(self) -> None:
        request = build_responses_request(
            model="gpt-5.6-terra",
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=100,
            temperature=0.7,
            reasoning_effort="high",
            tools=None,
            service_tier="fast",
        )

        self.assertEqual("fast", request["service_tier"])

    def test_repairs_unmatched_call_before_next_input_and_preserves_output_items(self) -> None:
        request = build_responses_request(
            model="gpt-5.6-luna",
            messages=[
                {"role": "user", "content": "Start."},
                {
                    "role": "assistant",
                    "content": "",
                    "responses_output_items": [
                        {
                            "id": "rs_1",
                            "type": "reasoning",
                            "encrypted_content": "opaque-state",
                        },
                        {
                            "id": "msg_1",
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": "Checking."}
                            ],
                        },
                        {
                            "id": "fc_1",
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": "web",
                            "arguments": '{"query":"latest"}',
                        },
                    ],
                },
                {"role": "user", "content": "Answer without more tools."},
            ],
            max_tokens=700,
            temperature=0.4,
            reasoning_effort="high",
            tools=None,
        )

        response_input = request["input"]
        self.assertEqual(
            [
                None,
                "reasoning",
                "message",
                "function_call",
                "function_call_output",
                None,
            ],
            [item.get("type") for item in response_input],
        )
        self.assertEqual("opaque-state", response_input[1]["encrypted_content"])
        self.assertEqual("call_1", response_input[3]["call_id"])
        self.assertEqual("call_1", response_input[4]["call_id"])
        self.assertIn("did not produce a result", response_input[4]["output"])
        self.assertEqual("user", response_input[5]["role"])

    def test_drops_malformed_call_items_without_dropping_reasoning(self) -> None:
        request = build_responses_request(
            model="gpt-5.6-luna",
            messages=[
                {"role": "user", "content": "Start."},
                {
                    "role": "assistant",
                    "content": "",
                    "responses_output_items": [
                        {
                            "id": "rs_1",
                            "type": "reasoning",
                            "encrypted_content": "opaque-state",
                        },
                        {
                            "id": "fc_without_call_id",
                            "type": "function_call",
                            "name": "web",
                            "arguments": "{}",
                        },
                        {
                            "type": "function_call_output",
                            "call_id": "orphaned_call",
                            "output": "untrusted orphan",
                        },
                    ],
                },
                {"role": "user", "content": "Continue."},
            ],
            max_tokens=700,
            temperature=0.4,
            reasoning_effort="high",
            tools=None,
        )

        response_input = request["input"]
        self.assertEqual([None, "reasoning", None], [item.get("type") for item in response_input])
        self.assertEqual("opaque-state", response_input[1]["encrypted_content"])
        self.assertNotIn("untrusted orphan", str(response_input))

    def test_client_routes_gpt_56_through_responses_and_parses_tool_call(self) -> None:
        settings = SimpleNamespace(
            openai_api_key="test-key",
            openai_base_url=None,
            openai_chat_model="gpt-5.6-luna",
            openai_chat_model_fallbacks=(),
            openai_memory_model="gpt-5.6-luna",
            openai_vision_model="gpt-5.6-luna",
            openai_reasoning_effort="high",
            openai_efficiency_reasoning_effort="minimal",
            openai_embedding_api_key=None,
            openai_embedding_base_url=None,
            openai_fallback_api_key=None,
            openai_fallback_base_url=None,
            openai_fallback_chat_model=None,
        )
        client = OpenAIClient(settings)
        calls: list[dict[str, object]] = []

        async def fake_create(**request_kwargs):
            calls.append(request_kwargs)
            return SimpleNamespace(
                model="gpt-5.6-luna",
                status="completed",
                error=None,
                output_text="",
                output=[
                    SimpleNamespace(
                        type="function_call",
                        call_id="call_1",
                        name="web",
                        arguments='{"query":"latest"}',
                    )
                ],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )

        client.transport = FakeTransport(response_create=fake_create)
        turn = asyncio.run(
            client.complete_chat_turn(
                model="gpt-5.6-luna",
                feature="chat_reply",
                messages=[{"role": "user", "content": "what happened today?"}],
                max_tokens=700,
                temperature=0.7,
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "web",
                            "description": "Search",
                            "parameters": {"type": "object"},
                        },
                    }
                ],
            )
        )

        self.assertEqual(calls[0]["reasoning"], {"effort": "high"})
        self.assertEqual(turn.finish_reason, "tool_calls")
        self.assertEqual(turn.tool_calls[0].name, "web")
        self.assertEqual(turn.usage.total_tokens, 15)

    def test_stateless_tool_turn_replays_encrypted_reasoning_before_function_output(self) -> None:
        client = OpenAIClient(_settings())
        calls: list[dict[str, object]] = []

        async def fake_create(**request_kwargs):
            calls.append(request_kwargs)
            if len(calls) == 1:
                return SimpleNamespace(
                    model="gpt-5.6-luna",
                    status="completed",
                    error=None,
                    output_text="",
                    output=[
                        SimpleNamespace(
                            id="rs_1",
                            type="reasoning",
                            summary=[SimpleNamespace(type="summary_text", text="I need fresh data.")],
                            encrypted_content="encrypted-reasoning-state",
                        ),
                        SimpleNamespace(
                            id="fc_1",
                            type="function_call",
                            call_id="call_1",
                            name="web",
                            arguments='{"query":"latest"}',
                            status="completed",
                        ),
                    ],
                    usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
                )
            return SimpleNamespace(
                model="gpt-5.6-luna",
                status="completed",
                error=None,
                output_text="Grounded answer.",
                output=[],
                usage=SimpleNamespace(input_tokens=25, output_tokens=4, total_tokens=29),
            )

        client.transport = FakeTransport(response_create=fake_create)
        messages: list[dict[str, object]] = [{"role": "user", "content": "What happened?"}]
        first_turn = asyncio.run(
            client.complete_chat_turn(
                model="gpt-5.6-luna",
                feature="chat_reply",
                messages=messages,
                max_tokens=700,
                temperature=0.7,
                tools=[_web_tool()],
            )
        )
        append_assistant_tool_call_message(messages, first_turn)
        messages.append(
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "name": "web",
                "content": "fresh result",
            }
        )
        second_turn = asyncio.run(
            client.complete_chat_turn(
                model="gpt-5.6-luna",
                feature="chat_reply",
                messages=messages,
                max_tokens=700,
                temperature=0.4,
                tools=[_web_tool()],
            )
        )

        second_input = calls[1]["input"]
        self.assertEqual(second_input[1]["type"], "reasoning")
        self.assertEqual(second_input[1]["encrypted_content"], "encrypted-reasoning-state")
        self.assertEqual(second_input[2]["type"], "function_call")
        self.assertEqual(second_input[3]["type"], "function_call_output")
        self.assertEqual(second_input[3]["call_id"], "call_1")
        self.assertEqual(second_turn.text, "Grounded answer.")

    def test_parses_refusal_incomplete_details_reasoning_and_cached_tokens(self) -> None:
        data = parse_responses_turn(
            SimpleNamespace(
                model="gpt-5.6-luna",
                status="incomplete",
                error=None,
                incomplete_details={"reason": "content_filter"},
                output_text="",
                output=[
                    {
                        "id": "rs_1",
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "Policy check."}],
                        "encrypted_content": "encrypted",
                    },
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {"type": "refusal", "refusal": "I can’t help with that."}
                        ],
                    },
                ],
                usage={
                    "input_tokens": 100,
                    "output_tokens": 12,
                    "total_tokens": 112,
                    "input_tokens_details": {"cached_tokens": 64},
                    "output_tokens_details": {"reasoning_tokens": 8},
                },
            ),
            requested_model="gpt-5.6-luna",
        )

        self.assertEqual(data.text, "I can’t help with that.")
        self.assertEqual(data.refusal, "I can’t help with that.")
        self.assertEqual(data.reasoning_content, "Policy check.")
        self.assertEqual(data.incomplete_details, {"reason": "content_filter"})
        self.assertEqual(data.finish_reason, "content_filter")
        self.assertEqual(data.cached_prompt_tokens, 64)
        self.assertEqual(data.reasoning_tokens, 8)

    def test_api_level_failure_is_recorded_as_error_then_fails_over(self) -> None:
        settings = _settings(openai_chat_model_fallbacks=("gpt-5.6-luna-backup",))
        client = OpenAIClient(settings)
        calls: list[dict[str, object]] = []

        async def fake_create(**request_kwargs):
            calls.append(request_kwargs)
            if len(calls) == 1:
                return SimpleNamespace(
                    model="gpt-5.6-luna",
                    status="failed",
                    error=SimpleNamespace(code="server_error", message="Server error."),
                    output=[],
                )
            return SimpleNamespace(
                model="gpt-5.6-luna-backup",
                status="completed",
                error=None,
                output_text="Recovered.",
                output=[],
                usage=SimpleNamespace(input_tokens=4, output_tokens=2, total_tokens=6),
            )

        client.transport = FakeTransport(response_create=fake_create)
        turn = asyncio.run(
            client.complete_chat_turn(
                model="gpt-5.6-luna",
                feature="chat_reply",
                messages=[{"role": "user", "content": "hello"}],
                max_tokens=700,
                temperature=0.7,
            )
        )

        self.assertEqual([call["model"] for call in calls], ["gpt-5.6-luna", "gpt-5.6-luna-backup"])
        self.assertEqual([attempt.status for attempt in turn.provider_attempts], ["error", "ok"])
        self.assertIn("server_error", turn.provider_attempts[0].error)
        self.assertEqual(turn.text, "Recovered.")


def _settings(**overrides):
    values = {
        "openai_api_key": "test-key",
        "openai_base_url": None,
        "openai_chat_model": "gpt-5.6-luna",
        "openai_chat_model_fallbacks": (),
        "openai_memory_model": "gpt-5.6-luna",
        "openai_vision_model": "gpt-5.6-luna",
        "openai_reasoning_effort": "high",
        "openai_efficiency_reasoning_effort": "minimal",
        "openai_embedding_api_key": None,
        "openai_embedding_base_url": None,
        "openai_fallback_api_key": None,
        "openai_fallback_base_url": None,
        "openai_fallback_chat_model": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _web_tool() -> dict[str, object]:
    return {
        "type": "function",
        "function": {
            "name": "web",
            "description": "Search",
            "parameters": {"type": "object"},
        },
    }


if __name__ == "__main__":
    unittest.main()
