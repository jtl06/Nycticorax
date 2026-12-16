import unittest

from llm_fakes import chat_completion, install, make_client, respond, run_turn, with_fallback
from nycti.llm.endpoint import build_chat_completion_request
from nycti.llm.provider_policy import capabilities_for_base_url, reasoning_effort_for_feature
from nycti.llm.types import DEFAULT_PRICING


class ReasoningRequestTests(unittest.TestCase):
    def test_reasoning_request_shape_by_model(self) -> None:
        hello = [{"role": "user", "content": "hello"}]
        cases = (
            ("sol medium omits legacy token limit", "gpt-6.1-sol", [], "medium",
             {"max_completion_tokens": 700, "reasoning_effort": "medium"}, ("max_tokens", "temperature")),
            ("openai reasoning sets effort and omits temperature", "gpt-5.6-luna", hello, "high",
             {"reasoning_effort": "high", "max_completion_tokens": 700}, ("temperature",)),
            ("non-reasoning model keeps temperature", "gpt-4.1-mini", hello, "high",
             {"temperature": 0.7}, ("reasoning_effort",)),
        )
        for name, model, messages, effort, expected, absent in cases:
            with self.subTest(name):
                request = build_chat_completion_request(
                    model=model, messages=messages, max_tokens=700, temperature=0.7,
                    capabilities=capabilities_for_base_url(None), reasoning_effort=effort,
                )
                for key, value in expected.items():
                    self.assertEqual(value, request[key], key)
                for key in absent:
                    self.assertNotIn(key, request)

    def test_provider_switch_models_have_explicit_pricing(self) -> None:
        for model in ("gpt-6.1-terra", "gpt-5.6-luna", "gpt-5.6-terra", "deepseek-ai/DeepSeek-V4-Pro"):
            with self.subTest(model=model):
                self.assertIn(model, DEFAULT_PRICING)

    def test_reasoning_effort_for_feature(self) -> None:
        cases = (
            ("memory extraction uses efficiency effort", "memory_extract", None, "minimal"),
            ("memory consolidation uses efficiency effort", "memory_consolidate", None, "minimal"),
            ("deep research planning uses efficiency effort", "deep_research_plan", None, "minimal"),
            ("answer plan override takes precedence", "chat_reply", "low", "low"),
        )
        for name, feature, override, expected in cases:
            with self.subTest(name):
                kwargs = {} if override is None else {"override": override}
                effort = reasoning_effort_for_feature(
                    feature=feature, foreground_effort="high", efficiency_effort="minimal", **kwargs,
                )
                self.assertEqual(expected, effort)

    def test_economy_research_never_reaches_strong_or_cross_provider_fallbacks(self) -> None:
        client = make_client(openai_chat_model="economy-model", openai_memory_model="economy-model",
                             openai_chat_model_fallbacks=("strong-fallback",), **with_fallback())
        primary = install(client.primary, chat_create=respond(Exception("403 Forbidden")))
        fallback = install(client.fallback_client, chat_create=respond(chat_completion()))

        with self.assertRaisesRegex(Exception, "403 Forbidden"):
            run_turn(client, model="economy-model", feature="deep_research_plan", temperature=0)

        self.assertEqual(["economy-model"], primary.models())
        self.assertEqual([], fallback.requests)


if __name__ == "__main__":
    unittest.main()
