import unittest
from types import SimpleNamespace

from nycti.llm.client import (
    DEFAULT_PRICING,
    OpenAIClient,
    _build_chat_completion_request,
    _reasoning_effort_for_feature,
)
from nycti.llm.provider_policy import capabilities_for_base_url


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
                request = _build_chat_completion_request(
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
            ("answer plan override takes precedence", "chat_reply", "low", "low"),
        )
        for name, feature, override, expected in cases:
            with self.subTest(name):
                kwargs = {} if override is None else {"override": override}
                effort = _reasoning_effort_for_feature(
                    feature=feature, foreground_effort="high", efficiency_effort="minimal", **kwargs,
                )
                self.assertEqual(expected, effort)

    def test_deep_research_uses_efficiency_reasoning_without_strong_fallback(self) -> None:
        effort = _reasoning_effort_for_feature(
            feature="deep_research_plan",
            foreground_effort="high",
            efficiency_effort="minimal",
        )
        client = object.__new__(OpenAIClient)
        client.settings = SimpleNamespace(
            openai_chat_model="economy-model",
            openai_quick_model=None,
            openai_deep_model=None,
            openai_chat_model_fallbacks=("strong-fallback",),
            openai_memory_model="economy-model",
            openai_vision_model=None,
        )
        client.fallback_client = object()  # type: ignore[assignment]
        client._unhealthy_chat_models_until = {}

        self.assertEqual("minimal", effort)
        self.assertEqual(
            ["economy-model"],
            client._chat_model_candidates("economy-model", feature="deep_research_plan"),
        )
        self.assertFalse(
            client._can_use_cross_provider_fallback(model="economy-model", feature="deep_research_plan")
        )


if __name__ == "__main__":
    unittest.main()
