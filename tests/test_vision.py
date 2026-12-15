import unittest
from types import SimpleNamespace

from nycti.formatting import IMAGE_ANALYSIS_UNAVAILABLE, NO_IMAGE_ANALYSIS

from nycti.llm.client import LLMResult, LLMUsage
from nycti.vision import VisionContextService

CLARIFAI_MODEL = "https://clarifai.com/gcp/generate/models/gemini-3-flash-preview"
IMAGE_URL = "https://cdn.example.com/a.png"
IMAGE_LINE = "- image 1: current message from MemberC"


class _FakeLLMClient:
    def __init__(
        self,
        result: LLMResult | None = None,
        error: Exception | None = None,
        *,
        available: bool = True,
    ) -> None:
        self.result = result
        self.error = error
        self.available = available
        self.calls: list[dict[str, object]] = []

    def is_model_available(self, _model: str) -> bool:
        return self.available

    async def complete_chat(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result


async def _drop_all(_: str) -> str | None:
    return None


class VisionContextServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_build_context_falls_back_without_usable_analysis(self) -> None:
        cases = [
            # name, model, client factory, downloader, prompt, context lines, expected text, expected calls
            ("no_vision_model", None, lambda: _FakeLLMClient(), None,
             "what is this", [IMAGE_LINE], NO_IMAGE_ANALYSIS, 0),
            ("provider_cooldown", "vision-model", lambda: _FakeLLMClient(available=False), None,
             "describe it", [], IMAGE_ANALYSIS_UNAVAILABLE, 0),
            ("preprocessing_drops_everything", CLARIFAI_MODEL, lambda: _FakeLLMClient(), _drop_all,
             "describe it", [IMAGE_LINE], IMAGE_ANALYSIS_UNAVAILABLE, 0),
            ("llm_error", "vision-model", lambda: _FakeLLMClient(error=RuntimeError("boom")), None,
             "describe it", [IMAGE_LINE], IMAGE_ANALYSIS_UNAVAILABLE, None),
        ]
        for name, model, make_client, downloader, prompt, lines, expected_text, expected_calls in cases:
            with self.subTest(name):
                llm_client = make_client()
                options = {} if downloader is None else {"download_image_as_data_uri": downloader}
                service = VisionContextService(
                    SimpleNamespace(openai_vision_model=model, max_completion_tokens=350),
                    llm_client,
                    **options,
                )
                result = await service.build_context(
                    prompt=prompt, image_attachment_urls=[IMAGE_URL], image_context_lines=lines,
                )
                self.assertEqual(expected_text, result.text)
                if expected_calls is not None:
                    self.assertEqual(expected_calls, len(llm_client.calls))
                if model is None:
                    self.assertEqual(result.elapsed_ms, 0)
                    self.assertIsNone(result.usage)

    async def test_build_context_uses_llm_with_prepared_images(self) -> None:
        llm_client = _FakeLLMClient(
            result=LLMResult(
                text="image 1 shows a chart",
                usage=LLMUsage(
                    feature="vision_context",
                    model="vision-model",
                    prompt_tokens=10,
                    completion_tokens=5,
                    total_tokens=15,
                    estimated_cost_usd=0.01,
                ),
            )
        )

        async def _fake_download(url: str) -> str | None:
            return f"data:image/png;base64,{url.rsplit('/', 1)[-1]}"

        service = VisionContextService(
            SimpleNamespace(openai_vision_model=CLARIFAI_MODEL, max_completion_tokens=2000),
            llm_client,
            download_image_as_data_uri=_fake_download,
        )
        result = await service.build_context(
            prompt="describe it", image_attachment_urls=[IMAGE_URL], image_context_lines=[IMAGE_LINE],
        )
        self.assertEqual(result.text, "image 1 shows a chart")
        self.assertIsNotNone(result.usage)
        self.assertEqual(len(llm_client.calls), 1)
        self.assertEqual(1600, llm_client.calls[0]["max_tokens"])
        self.assertEqual("low", llm_client.calls[0]["reasoning_effort_override"])
        content = llm_client.calls[0]["messages"][1]["content"]
        self.assertIsInstance(content, list)
        assert isinstance(content, list)
        self.assertIn("preserve every legible word, number, label", content[0]["text"])
        self.assertIn("read labeled rows independently", content[0]["text"])
        self.assertEqual(
            content[1],
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,a.png"}},
        )

    async def test_prepare_image_inputs_returns_original_urls_for_normal_models(self) -> None:
        service = VisionContextService(
            SimpleNamespace(openai_vision_model=None, max_completion_tokens=350),
            _FakeLLMClient(),
        )
        self.assertEqual(
            await service.prepare_image_inputs_for_model(model="gpt-4.1-mini", image_urls=[IMAGE_URL]),
            [IMAGE_URL],
        )


if __name__ == "__main__":
    unittest.main()
