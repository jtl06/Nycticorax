"""Offline SDK and transport doubles. Inject these instead of replacing sys.modules."""
import types


class FakeSDK:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.embeddings = types.SimpleNamespace(create=None)
        self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=None))
        self.responses = types.SimpleNamespace(create=None)


class FakeTransport:
    def __init__(self, *, chat_create=None, response_create=None):
        self.chat_create = chat_create
        self.response_create = response_create

    async def create(self, *, client, request, responses, timeout_seconds, max_retries):
        handler = self.response_create if responses else self.chat_create
        if handler is None:
            raise AssertionError("Unexpected provider endpoint")
        return await handler(**request)


def chat_settings(**overrides):
    return types.SimpleNamespace(**{
        "openai_api_key": "test-key",
        "openai_embedding_api_key": None,
        "openai_embedding_base_url": None,
        "openai_base_url": None,
        "openai_chat_model": "primary-model",
        "openai_chat_model_fallbacks": (),
        **overrides,
    })
