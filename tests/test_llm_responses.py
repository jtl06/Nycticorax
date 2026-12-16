import unittest
from types import SimpleNamespace

from llm_fakes import install, make_client, respond, run_turn
from nycti.chat.loop_messages import append_assistant_tool_call_message
from nycti.llm.responses_adapter import build_responses_request, parse_responses_turn, should_use_responses_api

LUNA = "gpt-5.6-luna"


def _client(*outcomes, **overrides):
    """A real OpenAI-routed client whose Responses calls play ``outcomes`` in order."""
    settings = {
        "openai_chat_model": LUNA, "openai_memory_model": LUNA, "openai_vision_model": LUNA,
        "openai_reasoning_effort": "high", "openai_efficiency_reasoning_effort": "minimal", **overrides,
    }
    client = make_client(**settings)
    return client, install(client.primary, response_create=respond(*outcomes))


def _ask(client, messages, *, model=LUNA, temperature=0.7, tools=None):
    return run_turn(client, messages=messages, model=model, max_tokens=700, temperature=temperature, tools=tools)


def _web_tool() -> dict[str, object]:
    return {
        "type": "function",
        "function": {"name": "web", "description": "Search", "parameters": {"type": "object"}},
    }


def _web_call(call_id="call_1", **extra):
    return SimpleNamespace(type="function_call", call_id=call_id, name="web",
                           arguments='{"query":"latest"}', **extra)


def _response(output, *, text="", model=LUNA, tokens=(10, 5, 15), plain=False):
    """A completed Responses result, as SDK-style attributes or, with ``plain``, as a JSON dict."""
    usage = {"input_tokens": tokens[0], "output_tokens": tokens[1], "total_tokens": tokens[2]}
    response = {"model": model, "status": "completed", "error": None, "output_text": text,
                "output": output, "usage": usage}
    if plain:
        return response
    return SimpleNamespace(**{**response, "usage": SimpleNamespace(**usage)})


def _replay(output_items, follow_up):
    return build_responses_request(
        model=LUNA,
        messages=[
            {"role": "user", "content": "Start."},
            {"role": "assistant", "content": "", "responses_output_items": output_items},
            {"role": "user", "content": follow_up},
        ],
        max_tokens=700, temperature=0.4, reasoning_effort="high", tools=None,
    )["input"]


def _build(messages, **overrides):
    kwargs = dict(model="gpt-5.6-terra", max_tokens=100, temperature=0.7, reasoning_effort="low", tools=None)
    kwargs.update(overrides)
    return build_responses_request(messages=messages, **kwargs)


class ResponsesAdapterTests(unittest.TestCase):
    def test_responses_routes_only_on_openai(self) -> None:
        for model in ("gpt-6.1-terra", "gpt-6.1-terra-2026-10-01", "gpt-5.6-terra",
                      "gpt-6.1-sol", "gpt-6.1-sol-2026-10-01"):
            with self.subTest(model=model):
                self.assertTrue(should_use_responses_api(provider_name="openai", model=model))
                self.assertFalse(should_use_responses_api(provider_name="api.deepinfra.com", model=model))
        self.assertFalse(should_use_responses_api(provider_name="openai", model="gpt-4.1-nano"))

    def test_parallel_tool_round_trip(self) -> None:
        for model, effort in (("gpt-6.1-terra", "high"), ("gpt-6.1-sol", "medium")):
            with self.subTest(model=model, effort=effort):
                calls = [{"type": "function_call", "id": f"fc_{i}", "call_id": f"call_{i}", "name": "web",
                          "arguments": '{"query":"latest"}'} for i in (1, 2)]
                client, transport = _client(
                    _response([{"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"}, *calls],
                              model=model, tokens=(20, 10, 30), plain=True),
                    _response([], text="Both results checked.", model=model, tokens=(20, 10, 30), plain=True),
                    openai_chat_model=model, openai_reasoning_effort=effort,
                )
                messages = [{"role": "user", "content": "Check both sources."}]
                first = _ask(client, messages, model=model, tools=[_web_tool()])
                self.assertEqual(2, len(first.tool_calls))
                append_assistant_tool_call_message(messages, first)
                for call in first.tool_calls:
                    messages.append({"role": "tool", "tool_call_id": call.id,
                                     "name": call.name, "content": "Verified result"})
                final = _ask(client, messages, model=model, tools=[_web_tool()])
                self.assertEqual("Both results checked.", final.text)

                self.assertEqual(2, len(transport.requests))
                for request in transport.requests:
                    self.assertEqual(model, request["model"])
                    self.assertEqual({"effort": effort}, request["reasoning"])
                    self.assertNotIn("temperature", request)
                self.assertTrue(transport.requests[0]["parallel_tool_calls"])
                items = transport.requests[1]["input"]
                self.assertEqual("opaque", next(x for x in items if x.get("type") == "reasoning")["encrypted_content"])
                self.assertEqual(["call_1", "call_2"], [
                    x["call_id"] for x in items if x.get("type") == "function_call_output"
                ])

    def test_converts_chat_history_tools_and_images(self) -> None:
        request = _build(
            [
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": [
                    {"type": "text", "text": "Read this."},
                    {"type": "image_url", "image_url": {"url": "https://cdn.example/chart.png"}},
                ]},
                {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": "web", "arguments": '{"query":"latest"}'},
                }]},
                {"role": "tool", "tool_call_id": "call_1", "name": "web", "content": "fresh result"},
            ],
            model=LUNA, max_tokens=700, reasoning_effort="high", tools=[_web_tool()],
        )

        self.assertNotIn("instructions", request)
        self.assertEqual(request["reasoning"], {"effort": "high"})
        self.assertEqual(request["include"], ["reasoning.encrypted_content"])
        self.assertEqual(request["max_output_tokens"], 700)
        self.assertFalse(request["store"])
        self.assertNotIn("temperature", request)
        self.assertTrue(str(request["prompt_cache_key"]).startswith("nycti-agent-"))
        self.assertEqual(request["extra_body"], {"prompt_cache_options": {"mode": "implicit", "ttl": "30m"}})
        self.assertEqual(request["tools"][0]["name"], "web")
        self.assertEqual(request["input"][0]["role"], "developer")
        self.assertEqual(request["input"][0]["content"][0]["prompt_cache_breakpoint"], {"mode": "explicit"})
        self.assertEqual(request["input"][1]["content"][1]["type"], "input_image")
        self.assertEqual(request["input"][2]["type"], "function_call")
        self.assertEqual(request["input"][3]["type"], "function_call_output")

    def test_cache_key_ignores_dynamic_user_content(self) -> None:
        keys = [
            _build([{"role": "system", "content": "Stable instructions."},
                    {"role": "user", "content": text}])["prompt_cache_key"]
            for text in ("First request.", "Different request.")
        ]
        self.assertEqual(keys[0], keys[1])

    def test_fast_service_tier_is_forwarded(self) -> None:
        request = _build([{"role": "user", "content": "Hello"}], reasoning_effort="high", service_tier="fast")
        self.assertEqual("fast", request["service_tier"])

    def test_replayed_output_items_are_sanitized(self) -> None:
        reasoning = {"id": "rs_1", "type": "reasoning", "encrypted_content": "opaque-state"}
        with self.subTest("unmatched call is repaired before next input"):
            items = _replay([
                dict(reasoning),
                {"id": "msg_1", "type": "message", "role": "assistant",
                 "content": [{"type": "output_text", "text": "Checking."}]},
                {"id": "fc_1", "type": "function_call", "call_id": "call_1", "name": "web",
                 "arguments": '{"query":"latest"}'},
            ], "Answer without more tools.")
            self.assertEqual(
                [None, "reasoning", "message", "function_call", "function_call_output", None],
                [item.get("type") for item in items],
            )
            self.assertEqual("opaque-state", items[1]["encrypted_content"])
            self.assertEqual("call_1", items[3]["call_id"])
            self.assertEqual("call_1", items[4]["call_id"])
            self.assertIn("did not produce a result", items[4]["output"])
            self.assertEqual("user", items[5]["role"])
        with self.subTest("malformed call items are dropped but reasoning is kept"):
            items = _replay([
                dict(reasoning),
                {"id": "fc_without_call_id", "type": "function_call", "name": "web", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "orphaned_call", "output": "untrusted orphan"},
            ], "Continue.")
            self.assertEqual([None, "reasoning", None], [item.get("type") for item in items])
            self.assertEqual("opaque-state", items[1]["encrypted_content"])
            self.assertNotIn("untrusted orphan", str(items))

    def test_client_routes_gpt_56_through_responses_and_parses_tool_call(self) -> None:
        client, transport = _client(_response([_web_call()]))
        turn = _ask(client, [{"role": "user", "content": "what happened today?"}], tools=[_web_tool()])

        self.assertEqual({"effort": "high"}, transport.requests[0]["reasoning"])
        self.assertEqual("tool_calls", turn.finish_reason)
        self.assertEqual("web", turn.tool_calls[0].name)
        self.assertEqual(15, turn.usage.total_tokens)

    def test_stateless_tool_turn_replays_encrypted_reasoning_before_function_output(self) -> None:
        client, transport = _client(
            _response([
                SimpleNamespace(
                    id="rs_1", type="reasoning",
                    summary=[SimpleNamespace(type="summary_text", text="I need fresh data.")],
                    encrypted_content="encrypted-reasoning-state",
                ),
                _web_call(id="fc_1", status="completed"),
            ]),
            _response([], text="Grounded answer.", tokens=(25, 4, 29)),
        )
        messages: list[dict[str, object]] = [{"role": "user", "content": "What happened?"}]
        append_assistant_tool_call_message(messages, _ask(client, messages, tools=[_web_tool()]))
        messages.append({"role": "tool", "tool_call_id": "call_1", "name": "web", "content": "fresh result"})
        second_turn = _ask(client, messages, temperature=0.4, tools=[_web_tool()])

        second_input = transport.requests[1]["input"]
        self.assertEqual("reasoning", second_input[1]["type"])
        self.assertEqual("encrypted-reasoning-state", second_input[1]["encrypted_content"])
        self.assertEqual("function_call", second_input[2]["type"])
        self.assertEqual("function_call_output", second_input[3]["type"])
        self.assertEqual("call_1", second_input[3]["call_id"])
        self.assertEqual("Grounded answer.", second_turn.text)

    def test_parses_refusal_incomplete_details_reasoning_and_cached_tokens(self) -> None:
        data = parse_responses_turn(
            SimpleNamespace(
                model=LUNA, status="incomplete", error=None,
                incomplete_details={"reason": "content_filter"}, output_text="",
                output=[
                    {"id": "rs_1", "type": "reasoning",
                     "summary": [{"type": "summary_text", "text": "Policy check."}],
                     "encrypted_content": "encrypted"},
                    {"id": "msg_1", "type": "message", "role": "assistant",
                     "content": [{"type": "refusal", "refusal": "I can’t help with that."}]},
                ],
                usage={
                    "input_tokens": 100, "output_tokens": 12, "total_tokens": 112,
                    "input_tokens_details": {"cached_tokens": 64},
                    "output_tokens_details": {"reasoning_tokens": 8},
                },
            ),
            requested_model=LUNA,
        )

        self.assertEqual(data.text, "I can’t help with that.")
        self.assertEqual(data.refusal, "I can’t help with that.")
        self.assertEqual(data.reasoning_content, "Policy check.")
        self.assertEqual(data.incomplete_details, {"reason": "content_filter"})
        self.assertEqual(data.finish_reason, "content_filter")
        self.assertEqual(data.cached_prompt_tokens, 64)
        self.assertEqual(data.reasoning_tokens, 8)

    def test_api_level_failure_is_recorded_as_error_then_fails_over(self) -> None:
        client, transport = _client(
            SimpleNamespace(model=LUNA, status="failed", output=[],
                            error=SimpleNamespace(code="server_error", message="Server error.")),
            _response([], text="Recovered.", model="gpt-5.6-luna-backup", tokens=(4, 2, 6)),
            openai_chat_model_fallbacks=("gpt-5.6-luna-backup",),
        )
        turn = _ask(client, [{"role": "user", "content": "hello"}])

        self.assertEqual([LUNA, "gpt-5.6-luna-backup"], transport.models())
        self.assertEqual(["error", "ok"], [attempt.status for attempt in turn.provider_attempts])
        self.assertIn("server_error", turn.provider_attempts[0].error)
        self.assertEqual("Recovered.", turn.text)


if __name__ == "__main__":
    unittest.main()
