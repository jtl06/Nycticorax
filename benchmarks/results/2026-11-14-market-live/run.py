"""Request-scoped, budget-guarded real-model market regression run."""
import argparse
import asyncio
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import sys
import time

from dotenv import dotenv_values
from nycti.config import Settings
from nycti.llm.transport import OpenAISDKTransport

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "benchmarks/results/2026-11-14-market-live"
LEDGER = OUT / "spend.json"
MODEL = "gpt-6.1-terra"
INPUT_RATE = 2.5  # Upper bound including 12h cache write; no cache discounts.
OUTPUT_RATE = 5.0
CASES = [
    "fixture-report-receipt-3",  # Runner includes actual preceding scenario turns.
    "fixture-badbot-basket-5",
    "fixture-market-overnight-session",
    "fixture-market-casual-ah-boundary",
    "fixture-market-explicit-close",
    "fixture-active-watchlist",
    "fixture-overnight-watchlist",
]


class BudgetStop(BaseException):
    pass


def save(data):
    LEDGER.write_text(json.dumps(data, indent=2))


def reserve(request, client):
    if str(client.base_url).rstrip("/") != "https://api.openai.com/v1":
        raise BudgetStop("Unexpected provider")
    if request.get("model") != MODEL or request.get("service_tier", "default") != "default":
        raise BudgetStop("Unpriced model or service tier")
    raw = json.dumps(request, ensure_ascii=False, default=str)
    if request.get("previous_response_id") or "input_image" in raw or "data:image" in raw:
        raise BudgetStop("Only visible text inputs are budgeted")
    if any(tool.get("type") != "function" for tool in request.get("tools", [])):
        raise BudgetStop("Hosted tools not budgeted")
    cap = request.get("max_output_tokens", request.get("max_completion_tokens", request.get("max_tokens")))
    bound = len(raw.encode()) + 16384
    if not isinstance(cap, int) or not 0 < cap <= 8192 or bound > 100000:
        raise BudgetStop("Unbounded request")
    amount = (bound * INPUT_RATE + cap * OUTPUT_RATE) / 1e6
    data = json.loads(LEDGER.read_text())
    if sum(row["charged_usd"] for row in data["requests"]) + amount > data["limit_usd"]:
        raise BudgetStop("Budget exhausted before next request")
    index = len(data["requests"])
    data["requests"].append(dict(index=index, model=MODEL, input_bound=bound, output_cap=cap,
        reserved_usd=amount, charged_usd=amount, status="in_flight"))
    save(data)
    return index


def install_guard():
    for name in ("create_response", "create_chat_completion"):
        original = getattr(OpenAISDKTransport, name)
        def wrap(method):
            async def guarded(self, *, client, request, timeout_seconds, max_retries):
                index = reserve(request, client)
                start = time.perf_counter()
                response = None
                error = ""
                try:
                    response = await method(self, client=client, request=request,
                        timeout_seconds=timeout_seconds, max_retries=0)
                    return response
                except BaseException as exc:
                    error = type(exc).__name__
                    raise
                finally:
                    data = json.loads(LEDGER.read_text())
                    row = data["requests"][index]
                    row.update(status=error or "ok", latency_ms=round((time.perf_counter() - start) * 1000))
                    usage = getattr(response, "usage", None)
                    inp = getattr(usage, "input_tokens", getattr(usage, "prompt_tokens", None))
                    out = getattr(usage, "output_tokens", getattr(usage, "completion_tokens", None))
                    if isinstance(inp, int) and isinstance(out, int):
                        if inp > row["input_bound"] or out > row["output_cap"]:
                            raise BudgetStop("Usage exceeded reservation")
                        row.update(input_tokens=inp, output_tokens=out,
                                   charged_usd=(inp * INPUT_RATE + out * OUTPUT_RATE) / 1e6)
                    save(data)
            return guarded
        setattr(OpenAISDKTransport, name, wrap(original))


def install_tool_guard():
    from nycti.tavily.client import TavilyClient
    for method_name in ("_search", "extract"):
        original = getattr(TavilyClient, method_name)
        def wrap(method, operation):
            async def guarded(self, *args, **kwargs):
                data = json.loads(LEDGER.read_text())
                # Charge two pay-as-you-go credits even for basic search / one-URL extract.
                amount = 0.016
                if sum(row["charged_usd"] for row in data["requests"]) + amount > data["limit_usd"]:
                    raise BudgetStop("No budget for next Tavily call")
                data["requests"].append(dict(provider="tavily", operation=operation,
                    charged_usd=amount, status="reserved", credit_bound=2))
                save(data)
                return await method(self, *args, **kwargs)
            return guarded
        setattr(TavilyClient, method_name, wrap(original, method_name))


async def main():
    canary = "--canary" in sys.argv
    phase = "canary" if canary else "after"
    OUT.mkdir(parents=True, exist_ok=True)
    if not LEDGER.exists():
        save(dict(limit_usd=2.0, authorization="User approved up to $2 for this request",
            pricing_source="https://developers.openai.com/api/docs/pricing",
            pricing_checked="2026-11-14", input_rate_upper=INPUT_RATE, output_rate=OUTPUT_RATE,
            cache_discount="ignored", sdk_retries=0, requests=[]))
    env = dict(dotenv_values("/Users/jacenli/Documents/Discord bot/.env"))
    env.update(DATABASE_URL="sqlite+aiosqlite:///:memory:", SQLITE_BACKUP_ENABLED="false")
    settings = replace(Settings.from_env(env), openai_chat_model=MODEL, openai_reasoning_effort="high",
        openai_service_tier="default", openai_chat_model_fallbacks=(), openai_fallback_api_key=None,
        openai_fallback_base_url=None, openai_fallback_chat_model=None, openai_quick_model=None,
        openai_deep_model=None, openai_embedding_model=None, openai_vision_model=None)
    spec = importlib.util.spec_from_file_location("runner", ROOT / "scripts/run_live_benchmarks.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    runner._load_settings_with_database = lambda url: replace(settings, database_url=url)
    install_guard()
    if canary:
        install_tool_guard()
    # Persist every completed attempt immediately, even if a later request hits the budget guard.
    original_suite = runner.run_live_benchmark_suite
    async def suite(**kwargs):
        execute = kwargs["execute_case"]
        async def recorded(case):
            result = await execute(case)
            with (OUT / f"{phase}-executions.jsonl").open("a") as stream:
                stream.write(json.dumps(dict(case_id=case.case_id, prompt=case.prompt,
                    answer=result.answer, metrics=result.metrics), ensure_ascii=False, default=str) + "\n")
            return result
        return await original_suite(**(kwargs | {"execute_case": recorded}))
    runner.run_live_benchmark_suite = suite
    args = argparse.Namespace(
        case_ids=["canary-spy-quote", "canary-spacex-price", "canary-semis-sector"] if canary else CASES,
        mode="canaries" if canary else "fixtures", repeats=1 if canary else 3,
        model=MODEL, reasoning_effort="high", service_tier="default",
        results=OUT / f"{phase}-results.md", traces=OUT / f"{phase}-traces.md", write_baseline=OUT / f"{phase}-baseline.json",
        compare_baseline=None, latency_tolerance_percent=15.0)
    print("revision=b74bd84 model=gpt-6.1-terra effort=high repeats=3 budget=2", flush=True)
    await runner._run(args)


if __name__ == "__main__":
    asyncio.run(main())
