import asyncio
import types
import unittest

from llm_fakes import FakeSDK, FakeTransport, chat_settings
from nycti.llm.client import OpenAIClient


def _fallback_client(fallback_model, *, responses_model=None):
    settings = chat_settings(
        openai_api_key="primary-key",
        openai_base_url=None if responses_model else "https://api.clarifai.com/v2/ext/openai/v1",
        openai_chat_model=responses_model or "primary-model",
        openai_memory_model=responses_model or "primary-model",
        openai_fallback_api_key="fallback-key",
        openai_fallback_base_url="https://api.deepinfra.com/v1/openai",
        openai_fallback_chat_model=fallback_model,
    )
    client = OpenAIClient(settings, client_factory=FakeSDK)
    assert client.fallback_client is not None
    return client


class CrossProviderFallbackTests(unittest.TestCase):
    def test_foreground_chat_fails_over_to_separate_provider(self) -> None:
        client = _fallback_client("gpt-5-fallback")
        primary_calls = 0
        fallback_calls = 0

        async def fail_primary(**_kwargs):
            nonlocal primary_calls
            primary_calls += 1
            raise Exception("403 Forbidden")

        async def succeed_fallback(**kwargs):
            nonlocal fallback_calls
            fallback_calls += 1
            self.assertEqual("gpt-5-fallback", kwargs["model"])
            self.assertEqual("low", kwargs["reasoning_effort"])
            message = types.SimpleNamespace(
                content="fallback answer",
                tool_calls=[],
                reasoning_content="",
            )
            choice = types.SimpleNamespace(message=message, finish_reason="stop")
            usage = types.SimpleNamespace(prompt_tokens=5, completion_tokens=7, total_tokens=12)
            return types.SimpleNamespace(choices=[choice], usage=usage)

        client.transport = FakeTransport(chat_create=fail_primary)
        client.fallback_client.transport = FakeTransport(chat_create=succeed_fallback)

        first = asyncio.run(
            client.complete_chat_turn(
                model="primary-model",
                feature="chat_reply",
                messages=[{"role": "user", "content": "hello"}],
                max_tokens=50,
                temperature=0.7,
                reasoning_effort_override="low",
            )
        )
        second = asyncio.run(
            client.complete_chat_turn(
                model="primary-model",
                feature="chat_reply",
                messages=[{"role": "user", "content": "hello again"}],
                max_tokens=50,
                temperature=0.7,
                reasoning_effort_override="low",
            )
        )

        self.assertEqual("fallback answer", first.text)
        self.assertEqual("api.deepinfra.com", first.usage.provider)
        self.assertEqual("primary-model", first.usage.requested_model)
        self.assertEqual(2, first.usage.attempt)
        self.assertEqual([1, 2], [attempt.attempt for attempt in first.provider_attempts])
        self.assertEqual(
            ["api.clarifai.com", "api.deepinfra.com"],
            [attempt.provider for attempt in first.provider_attempts],
        )
        self.assertEqual(["error", "ok"], [attempt.status for attempt in first.provider_attempts])
        self.assertEqual(1, primary_calls)
        self.assertEqual(2, fallback_calls)
        self.assertEqual("fallback answer", second.text)

    def test_responses_failure_forwards_reasoning_override_to_fallback(self) -> None:
        self._check_responses_fallback("gpt-5.6-primary")

    def test_terra_61_responses_failure_preserves_deepinfra_fallback(self) -> None:
        self._check_responses_fallback("gpt-6.1-terra")

    def _check_responses_fallback(self, model: str) -> None:
        client = _fallback_client("gpt-5-fallback", responses_model=model)

        async def fail_primary(**_kwargs):
            raise Exception("404 model not found")

        async def succeed_fallback(**kwargs):
            self.assertEqual("low", kwargs["reasoning_effort"])
            message = types.SimpleNamespace(
                content="fallback response",
                tool_calls=[],
                reasoning_content="",
            )
            choice = types.SimpleNamespace(message=message, finish_reason="stop")
            usage = types.SimpleNamespace(prompt_tokens=5, completion_tokens=7, total_tokens=12)
            return types.SimpleNamespace(choices=[choice], usage=usage)

        client.transport = FakeTransport(response_create=fail_primary)
        client.fallback_client.transport = FakeTransport(chat_create=succeed_fallback)

        result = asyncio.run(
            client.complete_chat_turn(
                model=model,
                feature="chat_reply",
                messages=[{"role": "user", "content": "hello"}],
                max_tokens=50,
                temperature=0.7,
                reasoning_effort_override="low",
            )
        )

        self.assertEqual("fallback response", result.text)
        self.assertEqual("api.deepinfra.com", result.usage.provider)

    def test_background_memory_fails_over_to_separate_provider(self) -> None:
        client = _fallback_client("fallback-model")
        fallback_calls = 0

        async def fail_primary(**_kwargs):
            raise Exception("403 Forbidden")

        async def succeed_fallback(**_kwargs):
            nonlocal fallback_calls
            fallback_calls += 1
            message = types.SimpleNamespace(
                content='{"should_store": false}',
                tool_calls=[],
                reasoning_content="",
            )
            choice = types.SimpleNamespace(message=message, finish_reason="stop")
            usage = types.SimpleNamespace(prompt_tokens=5, completion_tokens=7, total_tokens=12)
            return types.SimpleNamespace(choices=[choice], usage=usage)

        client.transport = FakeTransport(chat_create=fail_primary)
        client.fallback_client.transport = FakeTransport(chat_create=succeed_fallback)

        result = asyncio.run(
            client.complete_chat_turn(
                model="primary-model",
                feature="memory_extract",
                messages=[{"role": "user", "content": "remember this"}],
                max_tokens=50,
                temperature=0,
            )
        )
        self.assertEqual('{"should_store": false}', result.text)
        self.assertEqual("api.deepinfra.com", result.usage.provider)
        self.assertEqual(1, fallback_calls)

    def test_failed_cross_provider_chain_is_attached_to_exception(self) -> None:
        client = _fallback_client("fallback-model")

        async def fail(**_kwargs):
            raise Exception("403 Forbidden")

        client.transport = FakeTransport(chat_create=fail)
        client.fallback_client.transport = FakeTransport(chat_create=fail)

        with self.assertRaises(Exception) as raised:
            asyncio.run(
                client.complete_chat_turn(
                    model="primary-model",
                    feature="chat_reply",
                    messages=[{"role": "user", "content": "hello"}],
                    max_tokens=50,
                    temperature=0.7,
                )
            )

        attempts = raised.exception.nycti_provider_attempts
        self.assertEqual([1, 2], [attempt.attempt for attempt in attempts])
        self.assertEqual(
            ["api.clarifai.com", "api.deepinfra.com"],
            [attempt.provider for attempt in attempts],
        )
        self.assertEqual(["error", "error"], [attempt.status for attempt in attempts])


if __name__ == "__main__":
    unittest.main()
