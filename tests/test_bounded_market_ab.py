import argparse
import asyncio
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

SPEC = importlib.util.spec_from_file_location(
    "bounded_ab", Path(__file__).resolve().parents[1] / "scripts/run_bounded_market_ab.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _budget(limit):
    return {"limit_usd": limit, "input_usd_per_million_upper": 2.5, "output_usd_per_million": 12, "requests": []}


class BenchmarkSpendTests(unittest.TestCase):
    def test_child_binds_settings_transport_and_ledger_without_a_live_request(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            args = argparse.Namespace(
                child="test", output=folder, ledger=folder / "spend.json", env_file=folder / "none",
                normal_chat=True, manifest=Path("benchmarks/live_cases.json"), case_ids=["fixture-badbot-basket-1"],
            )
            args.ledger.write_text(json.dumps(_budget(2)))
            config = {"OPENAI_API_KEY": "fake", "DISCORD_TOKEN": "fake", "OPENAI_CHAT_MODEL": "not-the-test-model",
                      "DATABASE_URL": "do-not-use", "OPENAI_FALLBACK_API_KEY": "should-not-be-used"}
            response = SimpleNamespace(
                status="completed", output=[], output_text="NVDA, AMD and MU",
                usage=SimpleNamespace(input_tokens=100, output_tokens=10),
            )
            with (patch("dotenv.dotenv_values", return_value=config), patch("nycti.config._load_dotenv"),
                  patch("nycti.llm.transport.OpenAISDKTransport.create", new_callable=AsyncMock, return_value=response) as send):
                asyncio.run(MODULE.run_child(args))
                send.assert_awaited_once()
                self.assertEqual(send.await_args.kwargs["max_retries"], 0)
                self.assertEqual(send.await_args.kwargs["request"]["model"], "gpt-5.6-terra")
                charged = json.loads(args.ledger.read_text())
                self.assertAlmostEqual(charged["requests"][0]["charged_usd"], 0.00037)
                raw = (folder / "test-traces.md").read_text().split("```json\n", 1)[1].split("\n```", 1)[0]
                self.assertEqual(json.loads(raw)[0]["answer"], response.output_text)
                self.assertTrue((folder / "test-baseline.json").is_file())
                charged["limit_usd"] = 0.001
                args.ledger.write_text(json.dumps(charged))
                with self.assertRaises(MODULE.BudgetStop):
                    asyncio.run(MODULE.run_child(args))
                self.assertEqual(send.await_count, 1)

    def test_reserves_before_request_and_preserves_unknown_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "spend.json"
            path.write_text(json.dumps(_budget(0.2)))
            ledger = MODULE.SpendLedger(path, "test")
            request = {"model": "gpt-5.6-terra", "service_tier": "default", "max_output_tokens": 8192}
            index = ledger.reserve(request)
            ledger.finish(index, None, "TimeoutError", 10)
            with self.assertRaises(MODULE.BudgetStop):
                ledger.reserve(request)
            data = json.loads(path.read_text())
            self.assertEqual(data["requests"][0]["charged_usd"], data["requests"][0]["reserved_usd"])

    def test_settles_success_and_rejects_unpriced_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "spend.json"
            path.write_text(json.dumps(_budget(2)))
            ledger = MODULE.SpendLedger(path, "test")
            request = {"model": "gpt-5.6-terra", "service_tier": "default", "max_output_tokens": 8192}
            index = ledger.reserve(request)
            ledger.finish(index, SimpleNamespace(usage=SimpleNamespace(input_tokens=100, output_tokens=50)), "", 5)
            row = json.loads(path.read_text())["requests"][0]
            self.assertAlmostEqual(0.00085, row["charged_usd"])
            for extra in ({"model": "unknown"}, {"service_tier": "fast"},
                          {"previous_response_id": "response"}, {"max_output_tokens": 9000},
                          {"tools": [{"type": "web_search"}]}):
                with self.subTest(extra=extra), self.assertRaises(MODULE.BudgetStop):
                    ledger.reserve({**request, **extra})
