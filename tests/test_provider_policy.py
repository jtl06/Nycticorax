import unittest

from nycti.llm.provider_policy import ProviderErrorKind, classify_provider_error


class ProviderErrorClassificationTests(unittest.TestCase):
    def test_classifies_provider_error_kinds(self) -> None:
        cases = (
            ("daily quota is distinct from rate limit", "429 insufficient_quota: daily token limit reached",
             ProviderErrorKind.QUOTA_EXHAUSTED),
            ("temporary rate limit", "429 rate limit: model is busy", ProviderErrorKind.RATE_LIMIT),
            ("missing dedicated deployment is deterministic",
             "Model prediction failed: requires a dedicated deployment but no deployed version was found.",
             ProviderErrorKind.DEPLOYMENT),
            ("no deployed version", "No deployed version was found", ProviderErrorKind.DEPLOYMENT),
            ("tool schema incompatibility", "Invalid tool schema", ProviderErrorKind.TOOL_INCOMPATIBLE),
            ("authentication failure", "401 Unauthorized: invalid API key", ProviderErrorKind.AUTHENTICATION),
        )
        for name, message, expected in cases:
            with self.subTest(name):
                self.assertEqual(expected, classify_provider_error(Exception(message)))


if __name__ == "__main__":
    unittest.main()
