import asyncio
import unittest
from types import SimpleNamespace

from llm_fakes import (
    CLARIFAI_URL, DEEPINFRA_URL, OPENAI_URL, SAMBANOVA_URL, FakeTransport, chat_completion, embedding_response,
    make_client, respond, run_turn, with_fallback,
)
from nycti.llm.endpoint import build_chat_completion_request
from nycti.llm.provider_policy import (
    capabilities_for_base_url, classify_provider_error, is_transient_provider_error, should_fail_over_chat_model,
    should_retry_busy_foreground_chat, summarize_provider_error,
)
from nycti.llm.responses_adapter import RESPONSES_OUTPUT_ITEMS_KEY

BUSY_ERROR = "429: Model is busy serving requests but took too long"
HTML_403 = (
    "<html><head><title>403 Forbidden</title></head>"
    "<body><center><h1>403 Forbidden</h1></center></body></html>"
)


class ClientLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_drains_distinct_pools_even_when_fallback_close_fails(self):
        client = make_client(openai_embedding_api_key="embedding", **with_fallback("backup"))
        pools = [client.primary.client, client.embedding_client, client.fallback_client.client]
        # One pool each for primary chat, dedicated embeddings and fallback chat; the fallback is chat-only.
        self.assertEqual(3, len({id(pool) for pool in pools}))
        self.assertEqual(DEEPINFRA_URL, pools[-1].kwargs["base_url"])
        self.assertFalse(hasattr(client.fallback_client, "embedding_client"))
        pools[-1].close.side_effect = RuntimeError("close failed")
        with self.assertRaisesRegex(RuntimeError, "close failed"):
            await client.close()
        for pool in pools:
            pool.close.assert_awaited_once()

    async def test_shared_embedding_pool_is_closed_once(self):
        client = make_client()
        self.assertIs(client.primary.client, client.embedding_client)
        self.assertIsNone(client.fallback_client)
        await client.close()
        client.primary.client.close.assert_awaited_once()


class ChatCompletionRequestTests(unittest.TestCase):
    def test_request_uses_one_explicit_token_field_without_image_probing(self) -> None:
        messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/image.png"}}]}]
        for endpoint, model, field in (
            (None, "gpt-5.6-terra", "max_completion_tokens"),
            (None, "gpt-4.1-mini", "max_tokens"),
            (DEEPINFRA_URL, "deepseek-ai/DeepSeek-V4-Pro-0813", "max_tokens"),
        ):
            with self.subTest(model=model):
                request = build_chat_completion_request(
                    model=model, messages=messages, max_tokens=700, temperature=0.4,
                    capabilities=capabilities_for_base_url(endpoint),
                )
                self.assertEqual(700, request[field])
                self.assertIs(messages, request["messages"])
                self.assertEqual(1, len({"max_tokens", "max_completion_tokens"}.intersection(request)))

    def test_fallback_selects_its_own_endpoint_without_mutating_history(self):
        transport = FakeTransport(response_create=respond(RuntimeError("model not found")),
                                  chat_create=respond(chat_completion(usage=None, reasoning=None)))
        client = make_client(transport, openai_chat_model="gpt-5.6-terra", openai_chat_model_fallbacks=("gpt-4.1-mini",))
        history = [{"role": "user", "content": "hello", RESPONSES_OUTPUT_ITEMS_KEY: []}]
        turn = run_turn(client, messages=history, model="gpt-5.6-terra", max_tokens=200, temperature=0)
        self.assertEqual(["gpt-5.6-terra", "gpt-4.1-mini"], transport.models())
        self.assertNotIn(RESPONSES_OUTPUT_ITEMS_KEY, transport.requests[1]["messages"][0])
        self.assertEqual(["error", "ok"], [attempt.status for attempt in turn.provider_attempts])
        self.assertIn(RESPONSES_OUTPUT_ITEMS_KEY, history[0])

    def test_schema_failure_never_retries_with_stripped_context_or_tools(self) -> None:
        transport = FakeTransport(chat_create=respond(RuntimeError("invalid tool schema")))
        client = make_client(transport, openai_base_url=DEEPINFRA_URL, openai_chat_model="deepseek",
                             openai_memory_model="memory")
        messages = [{"role": "system", "content": "Keep the supplied context."}, {"role": "user", "content": "Find the price."}]
        tools = [{"type": "function", "function": {"name": "quote", "parameters": {}}}]
        with self.assertRaisesRegex(RuntimeError, "invalid tool schema"):
            run_turn(client, messages=messages, model="deepseek", max_tokens=700, temperature=0.4, tools=tools)
        self.assertEqual(1, len(transport.requests))
        self.assertEqual(messages, transport.requests[0]["messages"])
        self.assertEqual(tools, transport.requests[0]["tools"])

    def test_complete_chat_turn_can_disable_retries_and_set_timeout(self) -> None:
        # Exercises the production SDK transport: per-request options clone the pool.
        client = make_client(openai_base_url=CLARIFAI_URL)
        options: list[dict[str, object]] = []
        calls: list[dict[str, object]] = []

        async def create(**request):
            calls.append(request)
            return chat_completion()

        def with_options(**kwargs):
            options.append(kwargs)
            return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

        client.primary.client.with_options = with_options
        result = run_turn(client, feature="optional_summary", temperature=0.2,
                          request_timeout_seconds=8.0, request_max_retries=0)

        self.assertEqual("ok", result.text)
        self.assertEqual([{"timeout": 8.0, "max_retries": 0}], options)
        self.assertEqual("primary-model", calls[0]["model"])
        self.assertEqual(50, calls[0]["max_tokens"])

    def test_chat_model_candidates_dedupe_and_exclude_implicit_memory_model(self) -> None:
        with self.subTest("explicit fallbacks are deduplicated"):
            client = make_client(openai_chat_model_fallbacks=("primary-model", "backup-model", "backup-model"),
                                 openai_memory_model="backup-model")
            self.assertEqual(["primary-model", "backup-model"], client._chat_model_candidates("primary-model"))
        with self.subTest("memory model is never an implicit chat fallback"):
            transport = FakeTransport(chat_create=respond(Exception(HTML_403)))
            client = make_client(transport, openai_base_url=CLARIFAI_URL, openai_memory_model="efficiency-model")
            with self.assertRaises(Exception):
                run_turn(client)
            self.assertEqual(["primary-model"], transport.models())

    def test_circuit_breaker_skips_repeated_missing_deployment_calls(self) -> None:
        transport = FakeTransport(chat_create=respond(
            Exception("Model prediction failed: requires a dedicated deployment."),
        ))
        client = make_client(transport, openai_memory_model="missing-model")
        kwargs = dict(model="missing-model", feature="memory_extract", temperature=0.2)
        with self.assertRaisesRegex(Exception, "dedicated deployment"):
            run_turn(client, "hello", **kwargs)
        with self.assertRaisesRegex(RuntimeError, "temporarily unavailable"):
            run_turn(client, "hello again", **kwargs)
        self.assertEqual(1, len(transport.requests))
        self.assertFalse(client.is_model_available("missing-model"))
        self.assertTrue(client.is_model_available("primary-model"))

    def test_primary_failure_fails_over_and_marks_primary_unhealthy(self) -> None:
        busy = Exception("Error code: 429 - Model is busy serving requests but took too long")
        cases = (
            ("invalid model is cached across turns", SAMBANOVA_URL,
             (Exception("Invalid model argument"), chat_completion("ok", finish_reason=None)),
             ("hello", "hello again"), ["primary-model", "backup-model", "backup-model"]),
            ("rate limit retries once then uses short breaker", CLARIFAI_URL,
             (busy, busy, chat_completion("backup answer")),
             ("hello",), ["primary-model", "primary-model", "backup-model"]),
        )
        for name, base_url, outcomes, prompts, expected_calls in cases:
            with self.subTest(name):
                transport = FakeTransport(chat_create=respond(*outcomes))
                client = make_client(transport, openai_base_url=base_url, openai_chat_model_fallbacks=("backup-model",),
                                     openai_memory_model="memory-model")
                results = [run_turn(client, prompt) for prompt in prompts]
                self.assertEqual(expected_calls, transport.models())
                for result in results:
                    self.assertEqual(outcomes[-1].choices[0].message.content, result.text)
                    self.assertEqual("backup-model", result.usage.model)
                self.assertFalse(client.is_model_available("primary-model"))
                self.assertTrue(client.is_model_available("backup-model"))

    def test_busy_provider_retries_same_model_only_for_foreground_chat(self) -> None:
        with self.subTest("foreground chat retries once"):
            transport = FakeTransport(chat_create=respond(Exception(BUSY_ERROR), chat_completion()))
            client = make_client(transport, openai_base_url=CLARIFAI_URL, openai_memory_model="memory-model")
            result = run_turn(client)
            self.assertEqual("ok", result.text)
            self.assertEqual(2, len(transport.requests))
            self.assertEqual(2, result.usage.attempt)
        with self.subTest("memory extraction does not retry"):
            transport = FakeTransport(chat_create=respond(Exception(BUSY_ERROR)))
            client = make_client(transport, openai_base_url=CLARIFAI_URL, openai_memory_model="memory-model")
            with self.assertRaisesRegex(Exception, "Model is busy"):
                run_turn(client, model="memory-model", feature="memory_extract", temperature=0)
            self.assertEqual(1, len(transport.requests))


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
                self.assertTrue(should_fail_over_chat_model(classify_provider_error(Exception(message))))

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
                self.assertEqual(expected, bool(should_retry_busy_foreground_chat(feature, Exception(message))))

    def test_provider_error_summary_strips_html_and_truncates(self) -> None:
        summary = summarize_provider_error(Exception(HTML_403))
        self.assertIn("Exception:", summary)
        self.assertIn("403 Forbidden", summary)
        self.assertNotIn("<html>", summary)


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
        for name, (api_key, embedding_key, embedding_url, base_url), (chat_key, chat_url), (embed_key, embed_url) in cases:
            with self.subTest(name):
                client = make_client(openai_api_key=api_key, openai_embedding_api_key=embedding_key,
                                     openai_embedding_base_url=embedding_url, openai_base_url=base_url)
                self.assertEqual({"api_key": chat_key, "base_url": chat_url}, client.primary.client.kwargs)
                self.assertEqual({"api_key": embed_key, "base_url": embed_url}, client.embedding_client.kwargs)

    def test_dedicated_embedding_client_serves_embedding_requests(self) -> None:
        client = make_client(openai_api_key="chat-key", openai_embedding_api_key="embed-key",
                             openai_base_url=SAMBANOVA_URL)
        client.primary.client.embeddings.create = respond(AssertionError("chat pool must not serve embeddings"))
        client.embedding_client.embeddings.create = respond(embedding_response([0.25, -0.5, 0.75]))
        result = asyncio.run(client.create_embedding(
            model="text-embedding-3-large", feature="memory_retrieve_embed", text="future of AI",
        ))
        self.assertEqual([0.25, -0.5, 0.75], result.embedding)


if __name__ == "__main__":
    unittest.main()
