import asyncio
import types
import unittest
from unittest.mock import AsyncMock

from llm_fakes import FakeSDK, FakeTransport, chat_settings
from nycti.llm.client import (
    OpenAIClient,
    _build_chat_completion_request,
    _should_fail_over_chat_model,
    _should_retry_busy_foreground_chat,
    _summarize_provider_error,
    is_transient_provider_error,
)
from nycti.llm.provider_policy import capabilities_for_base_url, classify_provider_error

CLARIFAI_URL = "https://api.clarifai.com/v2/ext/openai/v1"
SAMBANOVA_URL = "https://api.sambanova.ai/v1"
OPENAI_URL = "https://api.openai.com/v1"
BUSY_ERROR = "429: Model is busy serving requests but took too long"
HTML_403 = (
    "<html><head><title>403 Forbidden</title></head>"
    "<body><center><h1>403 Forbidden</h1></center></body></html>"
)


def _chat_response(text="ok", *, finish_reason="stop"):
    message = types.SimpleNamespace(content=text, tool_calls=[], reasoning_content="")
    choice = types.SimpleNamespace(message=message)
    if finish_reason is not None:
        choice.finish_reason = finish_reason
    usage = types.SimpleNamespace(prompt_tokens=5, completion_tokens=7, total_tokens=12)
    return types.SimpleNamespace(choices=[choice], usage=usage)


def _client(**overrides):
    return OpenAIClient(chat_settings(**overrides), client_factory=FakeSDK)


def _turn(client, content="hello", *, model="primary-model", feature="chat_reply", temperature=0.7, **kwargs):
    return asyncio.run(client.complete_chat_turn(
        model=model, feature=feature, messages=[{"role": "user", "content": content}],
        max_tokens=50, temperature=temperature, **kwargs,
    ))


def _primary_fails(calls, error, response):
    async def create(**kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"] == "primary-model":
            raise Exception(error)
        return response
    return create


def _fails_first(calls, failures, error):
    async def create(**kwargs):
        calls.append(kwargs["model"])
        if len(calls) <= failures:
            raise Exception(error)
        return _chat_response("ok")
    return create


class ClientLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_drains_distinct_pools_even_when_fallback_close_fails(self):
        settings = chat_settings(
            openai_embedding_api_key="embedding",
            openai_fallback_api_key="fallback", openai_fallback_base_url="https://fallback.invalid",
            openai_fallback_chat_model="backup",
        )
        client = OpenAIClient(settings, client_factory=lambda **kw: types.SimpleNamespace(close=AsyncMock()))
        fallback = client.fallback_client
        self.assertIs(fallback.client, fallback.embedding_client)
        self.assertIsNot(client.client, client.embedding_client)
        fallback.client.close.side_effect = RuntimeError("close failed")
        with self.assertRaisesRegex(RuntimeError, "close failed"):
            await client.close()
        for sdk in (client.client, client.embedding_client, fallback.client):
            sdk.close.assert_awaited_once()


class ChatCompletionRequestTests(unittest.TestCase):
    def test_request_uses_one_explicit_token_field_without_image_probing(self) -> None:
        messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/image.png"}}]}]
        for endpoint, model, field in (
            (None, "gpt-5.6-terra", "max_completion_tokens"),
            (None, "gpt-4.1-mini", "max_tokens"),
            ("https://api.deepinfra.com/v1/openai", "deepseek-ai/DeepSeek-V4-Pro-0813", "max_tokens"),
        ):
            with self.subTest(model=model):
                request = _build_chat_completion_request(
                    model=model, messages=messages, max_tokens=700, temperature=0.4,
                    capabilities=capabilities_for_base_url(endpoint),
                )
                self.assertEqual(700, request[field])
                self.assertIs(messages, request["messages"])
                self.assertEqual(1, len({"max_tokens", "max_completion_tokens"}.intersection(request)))

    def test_fallback_selects_its_own_endpoint_without_mutating_history(self):
        from nycti.llm.responses_adapter import RESPONSES_OUTPUT_ITEMS_KEY

        calls = []
        async def responses(**request):
            calls.append(request["model"])
            raise RuntimeError("model not found")

        async def chat(**request):
            calls.append(request["model"])
            self.assertNotIn(RESPONSES_OUTPUT_ITEMS_KEY, request["messages"][0])
            return types.SimpleNamespace(
                model=request["model"], usage=None,
                choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="ok", tool_calls=[]),
                                               finish_reason="stop")],
            )

        settings = chat_settings(openai_chat_model="gpt-5.6-terra", openai_chat_model_fallbacks=("gpt-4.1-mini",))
        client = OpenAIClient(settings, client_factory=FakeSDK,
                              transport=FakeTransport(response_create=responses, chat_create=chat))
        history = [{"role": "user", "content": "hello", RESPONSES_OUTPUT_ITEMS_KEY: []}]
        turn = asyncio.run(client.complete_chat_turn(
            model=settings.openai_chat_model, feature="chat_reply", messages=history, max_tokens=200, temperature=0,
        ))
        self.assertEqual(["gpt-5.6-terra", "gpt-4.1-mini"], calls)
        self.assertEqual(["error", "ok"], [attempt.status for attempt in turn.provider_attempts])
        self.assertIn(RESPONSES_OUTPUT_ITEMS_KEY, history[0])

    def test_schema_failure_never_retries_with_stripped_context_or_tools(self) -> None:
        settings = chat_settings(
            openai_api_key="test", openai_base_url="https://api.deepinfra.com/v1/openai",
            openai_embedding_api_key=None, openai_embedding_base_url=None,
            openai_chat_model="deepseek", openai_chat_model_fallbacks=(),
            openai_memory_model="memory",
        )
        calls = []
        async def fail(**request):
            calls.append(request)
            raise RuntimeError("invalid tool schema")
        client = OpenAIClient(settings, client_factory=FakeSDK, transport=FakeTransport(chat_create=fail))
        messages = [{"role": "system", "content": "Keep the supplied context."}, {"role": "user", "content": "Find the price."}]
        tools = [{"type": "function", "function": {"name": "quote", "parameters": {}}}]
        with self.assertRaisesRegex(RuntimeError, "invalid tool schema"):
            asyncio.run(client.complete_chat_turn(
                model="deepseek", feature="chat_reply", messages=messages,
                max_tokens=700, temperature=0.4, tools=tools,
            ))
        self.assertEqual(1, len(calls))
        self.assertEqual(messages, calls[0]["messages"])
        self.assertEqual(tools, calls[0]["tools"])

    def test_complete_chat_turn_can_disable_retries_and_set_timeout(self) -> None:
        client = _client(openai_base_url=CLARIFAI_URL)
        options: list[dict[str, object]] = []
        calls: list[dict[str, object]] = []

        async def create(**kwargs):
            calls.append(kwargs)
            return _chat_response("ok")

        def fake_with_options(**kwargs):
            options.append(kwargs)
            return types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))

        client.client.with_options = fake_with_options
        result = _turn(client, feature="optional_summary", temperature=0.2,
                       request_timeout_seconds=8.0, request_max_retries=0)

        self.assertEqual(result.text, "ok")
        self.assertEqual(options, [{"timeout": 8.0, "max_retries": 0}])
        self.assertEqual(calls[0]["model"], "primary-model")
        self.assertEqual(calls[0]["max_tokens"], 50)

    def test_chat_model_candidates_dedupe_and_exclude_implicit_memory_model(self) -> None:
        with self.subTest("explicit fallbacks are deduplicated"):
            client = _client(
                openai_chat_model_fallbacks=("primary-model", "backup-model", "backup-model"),
                openai_memory_model="backup-model",
            )
            self.assertEqual(["primary-model", "backup-model"], client._chat_model_candidates("primary-model"))
        with self.subTest("memory model is never an implicit chat fallback"):
            client = _client(openai_base_url=CLARIFAI_URL, openai_memory_model="efficiency-model")
            calls: list[str] = []
            client.transport = FakeTransport(chat_create=_primary_fails(
                calls, "<html><head><title>403 Forbidden</title></head></html>", _chat_response(),
            ))
            with self.assertRaises(Exception):
                _turn(client)
            self.assertEqual(calls, ["primary-model"])

    def test_circuit_breaker_skips_repeated_missing_deployment_calls(self) -> None:
        client = _client(openai_memory_model="missing-model")
        calls: list[str] = []
        client.transport = FakeTransport(chat_create=_fails_first(
            calls, 99, "Model prediction failed: requires a dedicated deployment.",
        ))
        kwargs = dict(model="missing-model", feature="memory_extract", temperature=0.2)
        with self.assertRaisesRegex(Exception, "dedicated deployment"):
            _turn(client, "hello", **kwargs)
        with self.assertRaisesRegex(RuntimeError, "temporarily unavailable"):
            _turn(client, "hello again", **kwargs)
        self.assertEqual(1, len(calls))
        self.assertFalse(client.is_model_available("missing-model"))
        self.assertTrue(client.is_model_available("primary-model"))

    def test_primary_failure_fails_over_and_marks_primary_unhealthy(self) -> None:
        cases = (
            ("invalid model is cached across turns", SAMBANOVA_URL, "Invalid model argument",
             _chat_response("ok", finish_reason=None), ("hello", "hello again"),
             ["primary-model", "backup-model", "backup-model"]),
            ("rate limit retries once then uses short breaker", CLARIFAI_URL,
             "Error code: 429 - Model is busy serving requests but took too long",
             _chat_response("backup answer"), ("hello",),
             ["primary-model", "primary-model", "backup-model"]),
        )
        for name, base_url, error, response, prompts, expected_calls in cases:
            with self.subTest(name):
                client = _client(openai_base_url=base_url, openai_chat_model_fallbacks=("backup-model",),
                                 openai_memory_model="memory-model")
                calls: list[str] = []
                client.transport = FakeTransport(chat_create=_primary_fails(calls, error, response))
                results = [_turn(client, prompt) for prompt in prompts]
                self.assertEqual(expected_calls, calls)
                for result in results:
                    self.assertEqual(response.choices[0].message.content, result.text)
                    self.assertEqual("backup-model", result.usage.model)
                self.assertTrue(client._is_chat_model_unhealthy("primary-model"))

    def test_busy_provider_retries_same_model_only_for_foreground_chat(self) -> None:
        with self.subTest("foreground chat retries once"):
            client = _client(openai_base_url=CLARIFAI_URL, openai_memory_model="memory-model")
            calls: list[str] = []
            client.transport = FakeTransport(chat_create=_fails_first(calls, 1, BUSY_ERROR))
            result = _turn(client)
            self.assertEqual("ok", result.text)
            self.assertEqual(2, len(calls))
            self.assertEqual(2, result.usage.attempt)
        with self.subTest("memory extraction does not retry"):
            client = _client(openai_base_url=CLARIFAI_URL, openai_memory_model="memory-model")
            calls = []
            client.transport = FakeTransport(chat_create=_fails_first(calls, 99, BUSY_ERROR))
            with self.assertRaisesRegex(Exception, "Model is busy"):
                _turn(client, model="memory-model", feature="memory_extract", temperature=0)
            self.assertEqual(1, len(calls))


class ProviderErrorPolicyTests(unittest.TestCase):
    def test_failover_signals(self) -> None:
        cases = {
            "clarifai nodepool restriction": "Model 'Kimi-K2_6' is restricted to shared compute only. "
                                             "This request was routed to dedicated nodepool.",
            "invalid model argument": "Invalid model argument",
            "provider connection error": "Error code: 400 - {'description': 'Model prediction failed', "
                                         "'developer_notes': 'Connection error.'}",
            "provider html 403": HTML_403,
        }
        for name, message in cases.items():
            with self.subTest(name):
                self.assertTrue(_should_fail_over_chat_model(classify_provider_error(Exception(message))))

    def test_busy_errors_are_transient_and_retry_only_foreground_chat(self) -> None:
        busy_json = "Error code: 429 - {'description': 'Model is busy serving requests but took too long'}"
        for message, expected in ((busy_json, True), ("invalid tool schema", False)):
            with self.subTest(transient=message):
                self.assertEqual(expected, bool(is_transient_provider_error(Exception(message))))
        for feature, message, expected in (
            ("chat_reply", BUSY_ERROR, True),
            ("chat_reply_final", BUSY_ERROR, True),
            ("memory_extract", BUSY_ERROR, False),
            ("chat_reply", "invalid tool schema", False),
        ):
            with self.subTest(feature=feature, error=message):
                self.assertEqual(expected, bool(_should_retry_busy_foreground_chat(feature, Exception(message))))

    def test_provider_error_summary_strips_html_and_truncates(self) -> None:
        summary = _summarize_provider_error(Exception(HTML_403))
        self.assertIn("Exception:", summary)
        self.assertIn("403 Forbidden", summary)
        self.assertNotIn("<html>", summary)


def _embedding_settings(api_key, embedding_key, embedding_url, base_url):
    return types.SimpleNamespace(openai_api_key=api_key, openai_embedding_api_key=embedding_key,
                                 openai_embedding_base_url=embedding_url, openai_base_url=base_url)


class EmbeddingTests(unittest.TestCase):
    def test_selects_chat_and_embedding_endpoints(self) -> None:
        cases = (
            ("unset base urls use explicit official endpoint", ("openai-key", None, None, None),
             ("openai-key", OPENAI_URL), ("openai-key", OPENAI_URL)),
            ("dedicated embedding key uses official endpoint", ("chat-key", "embed-key", None, SAMBANOVA_URL),
             ("chat-key", SAMBANOVA_URL), ("embed-key", OPENAI_URL)),
            ("no embedding key reuses main provider", ("chat-key", None, None, SAMBANOVA_URL),
             ("chat-key", SAMBANOVA_URL), ("chat-key", SAMBANOVA_URL)),
            ("separate embedding key and base url", ("chat-key", "embed-key", OPENAI_URL, SAMBANOVA_URL),
             ("chat-key", SAMBANOVA_URL), ("embed-key", OPENAI_URL)),
            ("separate base url inherits api key", ("chat-key", None, OPENAI_URL, SAMBANOVA_URL),
             ("chat-key", SAMBANOVA_URL), ("chat-key", OPENAI_URL)),
        )
        for name, settings, (chat_key, chat_url), (embed_key, embed_url) in cases:
            with self.subTest(name):
                client = OpenAIClient(_embedding_settings(*settings), client_factory=FakeSDK)
                self.assertEqual({"api_key": chat_key, "base_url": chat_url}, client.client.kwargs)
                self.assertEqual({"api_key": embed_key, "base_url": embed_url}, client.embedding_client.kwargs)

    def test_dedicated_embedding_client_serves_embedding_requests(self) -> None:
        settings = _embedding_settings("chat-key", "embed-key", None, SAMBANOVA_URL)
        client = OpenAIClient(settings, client_factory=FakeSDK)

        async def fail_if_used(**kwargs):
            raise AssertionError(f"chat client embeddings should not be used: {kwargs}")

        async def fake_embedding_create(**kwargs):
            usage = types.SimpleNamespace(prompt_tokens=12, total_tokens=12)
            data = [types.SimpleNamespace(embedding=[0.25, -0.5, 0.75])]
            return types.SimpleNamespace(data=data, usage=usage)

        client.client.embeddings.create = fail_if_used
        client.embedding_client.embeddings.create = fake_embedding_create
        result = asyncio.run(client.create_embedding(
            model="text-embedding-3-large", feature="memory_retrieve_embed", text="future of AI",
        ))
        self.assertEqual(result.embedding, [0.25, -0.5, 0.75])


if __name__ == "__main__":
    unittest.main()
