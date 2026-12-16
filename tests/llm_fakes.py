"""Offline doubles for the LLM layer.

Build real clients around these: ``FakeSDK`` stands in for one SDK connection pool and ``FakeTransport``
is the injected transport seam. Never replace modules in ``sys.modules`` or patch SDK internals.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nycti.config import Settings
from nycti.llm.client import OpenAIClient

CLARIFAI_URL = "https://api.clarifai.com/v2/ext/openai/v1"
DEEPINFRA_URL = "https://api.deepinfra.com/v1/openai"
OPENAI_URL = "https://api.openai.com/v1"
SAMBANOVA_URL = "https://api.sambanova.ai/v1"


class FakeSDK:
    """One SDK pool: records its constructor arguments and close calls; tests assign the create calls."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.close = AsyncMock()
        self.embeddings = SimpleNamespace(create=None)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=None))
        self.responses = SimpleNamespace(create=None)


class FakeTransport:
    """Serves each endpoint request from a handler and records the request and retry budget sent."""

    def __init__(self, *, chat_create=None, response_create=None):
        self.chat_create = chat_create
        self.response_create = response_create
        self.requests = []
        self.max_retries = []

    async def create(self, *, client, request, responses, timeout_seconds, max_retries):
        handler = self.response_create if responses else self.chat_create
        if handler is None:
            raise AssertionError("Unexpected provider endpoint")
        self.requests.append(request)
        self.max_retries.append(max_retries)
        return await handler(**request)

    def models(self):
        return [request["model"] for request in self.requests]


def respond(*outcomes):
    """A create handler that plays ``outcomes`` in order, then repeats the last. Exceptions are raised."""
    pending = list(outcomes)

    async def create(**_request):
        outcome = pending.pop(0) if len(pending) > 1 else pending[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return create


def install(endpoint, **handlers):
    """Give one endpoint its own transport, for tests that script primary and fallback separately."""
    endpoint.transport = FakeTransport(**handlers)
    return endpoint.transport


def chat_settings(**overrides):
    return Settings(**{
        "discord_token": "test", "openai_api_key": "test-key", "database_url": "sqlite:///:memory:",
        "openai_chat_model": "primary-model", **overrides,
    })


def with_fallback(model="fallback-model", url=DEEPINFRA_URL):
    return {"openai_fallback_api_key": "fallback-key", "openai_fallback_base_url": url,
            "openai_fallback_chat_model": model}


def make_client(transport=None, *, token_quota=None, **overrides):
    """A real router; without a transport it uses the production SDK transport over ``FakeSDK`` pools."""
    return OpenAIClient(chat_settings(**overrides), token_quota=token_quota, transport=transport,
                        client_factory=FakeSDK)


def run_turn(client, content="hello", *, messages=None, model="primary-model", feature="chat_reply",
             max_tokens=50, temperature=0.7, **kwargs):
    if messages is None:
        messages = [{"role": "user", "content": content}]
    return asyncio.run(client.complete_chat_turn(
        model=model, feature=feature, messages=messages, max_tokens=max_tokens, temperature=temperature, **kwargs,
    ))


def chat_completion(text="ok", *, finish_reason="stop", usage=(5, 7, 12), reasoning=""):
    """Chat Completions response; ``None`` omits the finish reason, usage or reasoning field."""
    message = SimpleNamespace(content=text, tool_calls=[])
    if reasoning is not None:
        message.reasoning_content = reasoning
    choice = SimpleNamespace(message=message)
    if finish_reason is not None:
        choice.finish_reason = finish_reason
    if usage is not None:
        usage = SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1], total_tokens=usage[2])
    return SimpleNamespace(choices=[choice], usage=usage)


def embedding_response(embedding, tokens=12):
    return SimpleNamespace(data=[SimpleNamespace(embedding=embedding)],
                           usage=SimpleNamespace(prompt_tokens=tokens, total_tokens=tokens))
