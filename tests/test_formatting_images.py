import unittest

from nycti.formatting import model_requires_data_uri_image_input

DATA_URI_MODEL_CASES = (
    ("clarifai_gemini_flash_lite", "https://clarifai.com/gcp/generate/models/gemini-3_1-flash-lite-preview", True),
    ("clarifai_gemini_versioned", "https://clarifai.com/gcp/generate/models/gemini-3-flash-preview/versions/abc123", True),
    ("clarifai_non_gemini", "https://clarifai.com/moonshotai/chat-completion/models/Kimi-K2_5", False),
    ("plain_openai_model", "gpt-4.1-mini", False),
    ("missing_model", None, False),
)


class FormattingImageTests(unittest.TestCase):
    def test_data_uri_image_input_detection(self) -> None:
        for name, model, expected in DATA_URI_MODEL_CASES:
            with self.subTest(name):
                self.assertEqual(expected, bool(model_requires_data_uri_image_input(model)))


if __name__ == "__main__":
    unittest.main()
