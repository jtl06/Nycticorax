import asyncio
import unittest

from llm_fakes import (
    CLARIFAI_URL, DEEPINFRA_URL, FakeTransport, chat_completion, install, make_client, respond, run_turn,
    with_fallback,
)
from nycti.llm.client import OpenAIClient
from nycti.llm.endpoint import ChatEndpoint
from nycti.llm.token_quota import TokenQuotaRoute

FORBIDDEN = "403 Forbidden"


def _fallback_client(fallback_model="fallback-model", *, responses_model=None, **overrides):
    primary = responses_model or "primary-model"
    return make_client(**{
        "openai_base_url": None if responses_model else CLARIFAI_URL, "openai_chat_model": primary,
        "openai_memory_model": primary, **with_fallback(fallback_model), **overrides,
    })


class CrossProviderFallbackTests(unittest.TestCase):
    def test_foreground_chat_fails_over_to_separate_provider(self) -> None:
        client = _fallback_client("gpt-5-fallback")
        primary = install(client.primary, chat_create=respond(Exception(FORBIDDEN)))
        fallback = install(client.fallback_client, chat_create=respond(chat_completion("fallback answer")))

        first = run_turn(client, "hello", reasoning_effort_override="low")
        second = run_turn(client, "hello again", reasoning_effort_override="low")

        self.assertEqual("fallback answer", first.text)
        self.assertEqual("api.deepinfra.com", first.usage.provider)
        self.assertEqual("primary-model", first.usage.requested_model)
        self.assertEqual(2, first.usage.attempt)
        self.assertEqual([1, 2], [attempt.attempt for attempt in first.provider_attempts])
        self.assertEqual(["api.clarifai.com", "api.deepinfra.com"],
                         [attempt.provider for attempt in first.provider_attempts])
        self.assertEqual(["error", "ok"], [attempt.status for attempt in first.provider_attempts])
        # The primary is cooling down after one failure; the fallback keeps the reasoning override.
        self.assertEqual(1, len(primary.requests))
        self.assertEqual(["gpt-5-fallback"] * 2, fallback.models())
        self.assertEqual(["low"] * 2, [request["reasoning_effort"] for request in fallback.requests])
        self.assertEqual("fallback answer", second.text)

    def test_responses_failure_forwards_reasoning_override_to_fallback(self) -> None:
        for model in ("gpt-5.6-primary", "gpt-6.1-terra"):
            with self.subTest(model=model):
                client = _fallback_client("gpt-5-fallback", responses_model=model)
                install(client.primary, response_create=respond(Exception("404 model not found")))
                fallback = install(client.fallback_client, chat_create=respond(chat_completion("fallback response")))
                result = run_turn(client, model=model, reasoning_effort_override="low")

                self.assertEqual("fallback response", result.text)
                self.assertEqual("api.deepinfra.com", result.usage.provider)
                self.assertEqual("low", fallback.requests[0]["reasoning_effort"])

    def test_background_memory_fails_over_to_separate_provider(self) -> None:
        client = _fallback_client()
        install(client.primary, chat_create=respond(Exception(FORBIDDEN)))
        fallback = install(client.fallback_client, chat_create=respond(chat_completion('{"should_store": false}')))

        result = run_turn(client, "remember this", feature="memory_extract", temperature=0)
        self.assertEqual('{"should_store": false}', result.text)
        self.assertEqual("api.deepinfra.com", result.usage.provider)
        self.assertEqual(1, len(fallback.requests))


class _Quota:
    provider = "openai"
    fallback_model = ""
    fallback_reasoning_effort = "high"

    def __init__(self):
        self.routes, self.settled, self.released, self.uncertain = [], [], [], []

    def is_limited(self, model):
        return False

    async def route(self, model, **_kwargs):
        self.routes.append(model)
        return TokenQuotaRoute(requested_model=model, model=model, provider="openai",
                               reservation_id="reservation-1", reserved_tokens=100)

    async def settle(self, route, total_tokens):
        self.settled.append(total_tokens)
        return True

    async def release(self, route):
        self.released.append(route)
        return True

    async def charge_uncertain(self, route):
        self.uncertain.append(route)
        return True

    async def mark_exhausted(self, model, route=None):
        return True


def _metered_client(quota):
    return make_client(token_quota=quota, openai_memory_model="primary-model", **with_fallback())


class EndpointStructureTests(unittest.TestCase):
    def test_fallback_is_a_chat_only_endpoint_sharing_the_injected_transport(self) -> None:
        transport = FakeTransport()
        client = make_client(transport, **with_fallback())
        fallback = client.fallback_client

        self.assertIsInstance(fallback, ChatEndpoint)
        self.assertNotIsInstance(fallback, OpenAIClient)
        self.assertFalse(hasattr(fallback, "fallback_client"))
        self.assertIs(transport, client.primary.transport)
        self.assertIs(transport, fallback.transport)
        self.assertEqual("fallback-model", fallback.settings.openai_chat_model)
        self.assertEqual("api.deepinfra.com", fallback.provider_capabilities.name)
        self.assertEqual(dict(api_key="fallback-key", base_url=DEEPINFRA_URL), fallback.client.kwargs)

    def test_standalone_fallback_keeps_its_own_model_health(self) -> None:
        # Deep research calls the fallback endpoint directly with its economy model.
        client = _fallback_client("primary-model")
        fallback = install(client.fallback_client, chat_create=respond(Exception("404 model not found")))
        kwargs = dict(model="primary-model", feature="deep_research_plan",
                      messages=[dict(role="user", content="plan")], max_tokens=50, temperature=0)
        with self.assertRaisesRegex(Exception, "model not found"):
            asyncio.run(client.fallback_client.complete_chat(**kwargs))
        with self.assertRaisesRegex(RuntimeError, "temporarily unavailable") as raised:
            asyncio.run(client.fallback_client.complete_chat(**kwargs))

        self.assertEqual(["primary-model"], fallback.models())
        self.assertEqual([], raised.exception.nycti_provider_attempts)
        self.assertFalse(client.fallback_client.is_model_available("primary-model"))
        self.assertTrue(client.is_model_available("primary-model"))

    def test_fallback_failure_attaches_redacted_request_and_full_chain(self) -> None:
        client = _fallback_client()
        install(client.primary, chat_create=respond(Exception(FORBIDDEN)))
        install(client.fallback_client, chat_create=respond(Exception("Error code: 400 bad request")))
        messages = [dict(role="user", content="hello", metadata=dict(encrypted_content="secret-reasoning"))]

        with self.assertRaisesRegex(Exception, "bad request") as raised:
            run_turn(client, messages=messages)

        debug = raised.exception.nycti_request_json
        self.assertIn('"model": "fallback-model"', debug)
        self.assertIn("[encrypted reasoning omitted]", debug)
        self.assertNotIn("secret-reasoning", debug)
        self.assertEqual("secret-reasoning", messages[0]["metadata"]["encrypted_content"])
        attempts = raised.exception.nycti_provider_attempts
        self.assertEqual(
            [(1, "api.clarifai.com", "primary-model", "error"), (2, "api.deepinfra.com", "fallback-model", "error")],
            [(a.attempt, a.provider, a.model, a.status) for a in attempts],
        )

    def test_cooling_fallback_reports_primary_chain_as_unavailable(self) -> None:
        client = _fallback_client(openai_memory_model="memory-model")
        install(client.primary, chat_create=respond(Exception(FORBIDDEN)))
        install(client.fallback_client, chat_create=respond(Exception("404 model not found")))
        with self.assertRaisesRegex(Exception, "model not found"):
            run_turn(client)

        with self.assertRaisesRegex(RuntimeError, "fallback-model.*temporarily unavailable") as raised:
            run_turn(client, model="memory-model", feature="memory_extract", temperature=0)

        attempts = raised.exception.nycti_provider_attempts
        self.assertEqual([(1, "memory-model", "error")], [(a.attempt, a.model, a.status) for a in attempts])


class MeteredFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_answer_is_never_metered_and_reservation_is_released(self) -> None:
        quota = _Quota()
        client = _metered_client(quota)
        install(client.primary, chat_create=respond(Exception(FORBIDDEN)))
        fallback = install(client.fallback_client, chat_create=respond(chat_completion("fallback")))

        turn = await client.complete_chat_turn(
            model="primary-model", feature="chat_reply", messages=[dict(role="user", content="hi")],
            max_tokens=50, temperature=0.7,
        )

        self.assertEqual("fallback", turn.text)
        self.assertEqual("api.deepinfra.com", turn.usage.provider)
        self.assertEqual("primary-model", turn.usage.requested_model)
        self.assertEqual(2, turn.usage.attempt)
        self.assertEqual(["primary-model"], quota.routes)
        self.assertEqual([], quota.settled)
        self.assertEqual(1, len(quota.released))
        self.assertEqual([], quota.uncertain)
        # A reservation disables hidden SDK retries, including on the fallback route.
        self.assertEqual([0], fallback.max_retries)

    async def test_cancelled_primary_never_reaches_fallback_and_charges_uncertain(self) -> None:
        quota = _Quota()
        client = _metered_client(quota)
        entered = asyncio.Event()

        async def pending(**_request):
            entered.set()
            await asyncio.Event().wait()

        install(client.primary, chat_create=pending)
        fallback = install(client.fallback_client, chat_create=respond(chat_completion("unexpected")))
        task = asyncio.create_task(client.complete_chat_turn(
            model="primary-model", feature="chat_reply", messages=[dict(role="user", content="hi")],
            max_tokens=50, temperature=0.7,
        ))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual([], fallback.requests)
        self.assertEqual(1, len(quota.uncertain))
        self.assertEqual([], quota.released)
        self.assertTrue(client.is_model_available("primary-model"))


if __name__ == "__main__":
    unittest.main()
