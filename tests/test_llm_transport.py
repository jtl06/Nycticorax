import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from llm_fakes import CLARIFAI_URL, chat_completion, install, make_client, respond
from nycti.llm.transport import OpenAISDKTransport


def _sdk(create):
    return SimpleNamespace(responses=SimpleNamespace(create=create),
                           chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


class SDKTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_wall_timeout_bounds_both_api_types(self):
        for responses in (True, False):
            with self.subTest(responses=responses):
                stopped = asyncio.Event()

                async def never_finishes(**request):
                    try:
                        await asyncio.Event().wait()
                    finally:
                        stopped.set()

                with self.assertRaises(TimeoutError):
                    await OpenAISDKTransport().create(
                        client=_sdk(never_finishes), request={}, responses=responses,
                        timeout_seconds=0.02, max_retries=0,
                    )
                self.assertTrue(stopped.is_set())

    async def test_concurrent_requests_have_no_admission_limit(self):
        transport = OpenAISDKTransport()
        entered = 0
        all_entered = asyncio.Event()

        async def create(**request):
            nonlocal entered
            entered += 1
            if entered == 10:
                all_entered.set()
            await all_entered.wait()
            return request["model"]

        results = await asyncio.wait_for(asyncio.gather(*(
            transport.create(client=_sdk(create), request={"model": str(index)}, responses=True,
                             timeout_seconds=None, max_retries=None)
            for index in range(10)
        )), timeout=1)
        self.assertEqual([str(index) for index in range(10)], results)


class AttemptTimingTests(unittest.IsolatedAsyncioTestCase):
    """The endpoint times its own transport call, so injected transports need no timing hooks."""

    async def _turn(self, handler, clock):
        client = make_client(openai_base_url=CLARIFAI_URL)
        install(client.primary, chat_create=handler)
        with patch("nycti.llm.endpoint.time.perf_counter", side_effect=clock):
            return await client.complete_chat_turn(
                model="primary-model", feature="optional_summary",
                messages=[{"role": "user", "content": "hi"}], max_tokens=50, temperature=0,
            )

    async def test_failed_request_records_elapsed_time(self):
        with self.assertRaisesRegex(RuntimeError, "provider failed") as raised:
            await self._turn(respond(RuntimeError("provider failed")), [10.0, 10.125])
        attempt, = raised.exception.nycti_provider_attempts
        self.assertEqual(("error", 125, 125), (attempt.status, attempt.request_ms, attempt.latency_ms))

    async def test_parse_time_is_recorded_separately_from_request_time(self):
        turn = await self._turn(respond(chat_completion()), [10.0, 10.125, 10.13])
        attempt, = turn.provider_attempts
        self.assertEqual(("ok", 125, 5), (attempt.status, attempt.request_ms, attempt.parse_ms))


if __name__ == "__main__":
    unittest.main()
