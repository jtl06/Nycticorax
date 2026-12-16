import asyncio
import base64
import json
from pathlib import Path
import struct
import subprocess
import sys
import textwrap
from types import SimpleNamespace
import unittest

from llm_fakes import embedding_response, make_client, respond
from nycti.llm.client import _decode_embedding


class EmbeddingDecodingTests(unittest.TestCase):
    def test_decodes_valid_embedding_formats(self):
        values = [0.25, -0.5, 0.0, 1.5] * 768
        cases = (
            ("little-endian float32 keeps dimensions",
             base64.b64encode(struct.pack(f"<{len(values)}f", *values)).decode(), values),
            ("compatible numeric array", [0.25, -0.5, 1], [0.25, -0.5, 1.0]),
        )
        for name, payload, expected in cases:
            with self.subTest(name):
                self.assertEqual(expected, _decode_embedding(payload))

    def test_rejects_malformed_empty_or_nonfinite_vectors(self):
        invalid = [None, {}, [], "", "not base64!", "non-ascii \u00e9", [True], ["0.5"],
                   [None], [float("nan")], [float("inf")], [float("-inf")],
                   base64.b64encode(b"abc").decode(),
                   base64.b64encode(struct.pack("<f", float("nan"))).decode(),
                   base64.b64encode(struct.pack("<f", float("inf"))).decode()]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                _decode_embedding(value)

    def test_embedding_request_preserves_usage_and_supports_both_formats(self):
        payload = base64.b64encode(struct.pack("<3f", 0.25, -0.5, 0.75)).decode()
        for embedding in (payload, [0.25, -0.5, 0.75]):
            with self.subTest(base64=isinstance(embedding, str)):
                client = make_client()
                calls = []

                async def create(**request):
                    calls.append(request)
                    return embedding_response(embedding)

                client.embedding_client.embeddings.create = create
                result = asyncio.run(client.create_embedding(
                    model="test", feature="memory_retrieve_embed", text=" hello ",
                ))
                self.assertEqual([0.25, -0.5, 0.75], result.embedding)
                self.assertEqual(12, result.usage.prompt_tokens)
                self.assertEqual(12, result.usage.total_tokens)
                self.assertEqual("memory_retrieve_embed", result.usage.feature)
                self.assertEqual([{"model": "test", "input": "hello", "encoding_format": "base64"}], calls)

    def test_create_embedding_rejects_blank_text_and_empty_provider_data(self):
        cases = (
            ("blank text never reaches the provider", "   \n\t  ",
             AssertionError("embedding pool must not be called"), "blank"),
            ("empty provider data is an explicit error", "hello",
             SimpleNamespace(data=[], usage=None), "No embedding data"),
        )
        for name, text, outcome, message in cases:
            with self.subTest(name):
                client = make_client()
                client.embedding_client.embeddings.create = respond(outcome)
                with self.assertRaisesRegex(ValueError, message):
                    asyncio.run(client.create_embedding(model="test", feature="test", text=text))

    def test_embedding_batches_require_one_indexed_result_per_input(self):
        client = make_client()
        a = SimpleNamespace(index=0, embedding=[0.1])
        b = SimpleNamespace(index=1, embedding=[0.2])
        for data in ([b, a], [a], [a, a], [a, SimpleNamespace(embedding=[0.3])]):
            with self.subTest(data=data):
                client.embedding_client.embeddings.create = respond(SimpleNamespace(data=data, usage=None))
                call = client.create_embedding(model="test", feature="memory_store_embed", text=["first", "second"])
                if data == [b, a]:
                    self.assertEqual([[0.1], [0.2]], asyncio.run(call).embeddings)
                else:
                    with self.assertRaises(ValueError):
                        asyncio.run(call)

    def test_real_sdk_mocked_response_does_not_import_numpy(self):
        # A fresh interpreter avoids suite-wide SDK shims and pre-imported NumPy masking this regression.
        script = textwrap.dedent("""
            import asyncio, base64, builtins, json, socket, struct, sys
            def no_network(*args, **kwargs):
                raise AssertionError("Unexpected network access")
            socket.socket.connect = no_network
            socket.create_connection = no_network
            real_import = builtins.__import__
            def guarded_import(name, *args, **kwargs):
                if name.split('.')[0] == 'numpy':
                    raise AssertionError("Embedding decoding imported NumPy")
                return real_import(name, *args, **kwargs)
            builtins.__import__ = guarded_import
            import httpx
            from openai import AsyncOpenAI
            from nycti.config import Settings
            from nycti.llm.client import OpenAIClient
            calls = []
            payload = base64.b64encode(struct.pack('<3f', 0.25, -0.5, 0.75)).decode()
            def respond(request):
                body = json.loads(request.content)
                assert body['encoding_format'] == 'base64'
                calls.append(body)
                return httpx.Response(200, json={
                    'object': 'list', 'model': 'offline',
                    'data': [{'object': 'embedding', 'index': 0,
                              'embedding': payload if len(calls) == 1 else [0.25, -0.5, 0.75]}],
                    'usage': {'prompt_tokens': 1, 'total_tokens': 1},
                })
            def factory(**kwargs):
                return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
            async def run():
                settings = Settings(discord_token='offline', openai_api_key='offline',
                                    database_url='sqlite:///:memory:', openai_base_url='https://example.invalid/v1')
                client = OpenAIClient(settings, client_factory=factory)
                try:
                    for _ in range(2):
                        result = await client.create_embedding(model='offline', feature='test', text='hello')
                        assert result.embedding == [0.25, -0.5, 0.75]
                        assert result.usage.total_tokens == 1
                    assert 'numpy' not in sys.modules
                finally:
                    await client.close()
            asyncio.run(run())
            print(json.dumps({'calls': len(calls), 'numpy_loaded': 'numpy' in sys.modules}))
        """)
        completed = subprocess.run(
            [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual({"calls": 2, "numpy_loaded": False}, json.loads(completed.stdout))
