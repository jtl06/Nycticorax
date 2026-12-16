"""Bounded, sequential Terra market-fixture comparison; no production access."""
from __future__ import annotations

import argparse
import asyncio
import fcntl
from functools import partial
import math
import json
import os
from pathlib import Path
import subprocess
import shutil
import sys
import time

from nycti.llm.transport import OpenAISDKTransport

CASES = (
    "fixture-market-overnight-session", "fixture-market-explicit-close",
    "fixture-active-watchlist", "fixture-overnight-watchlist",
)


def positive_rate(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise BudgetStop("An explicit positive approved budget and price bounds are required")
    return float(value)


class BudgetStop(BaseException):
    """Never convert a budget stop into a model retry or answer-repair call."""


class SpendLedger:
    def __init__(self, path: Path, label: str) -> None:
        self.path = path
        self.label = label

    def update(self, mutate):
        with self.path.open("r+") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            data = json.load(stream)
            value = mutate(data)
            stream.seek(0)
            json.dump(data, stream, indent=2)
            stream.truncate()
            stream.flush()
            os.fsync(stream.fileno())
            return value

    def reserve(self, request: dict) -> int:
        raw = json.dumps(request, ensure_ascii=False)
        if request.get("model") != "gpt-5.6-terra" or request.get("service_tier") != "default":
            raise BudgetStop("Only priced standard-tier Terra requests are permitted")
        if request.get("previous_response_id") or "input_image" in raw or "data:image" in raw:
            raise BudgetStop("Only fully visible text input can be bounded")
        if any(tool.get("type") != "function" for tool in request.get("tools", [])):
            raise BudgetStop("Provider-hosted tools are not budgeted")
        output_cap = request.get("max_output_tokens", request.get("max_completion_tokens", request.get("max_tokens")))
        if type(output_cap) is not int or not 0 < output_cap <= 8192:
            raise BudgetStop("Missing or excessive output cap")
        # UTF-8 bytes upper-bound ordinary text tokens; add generous protocol/schema
        # framing headroom. Reject large requests before long-context prices apply.
        input_bound = len(raw.encode("utf-8")) + 16384
        if input_bound > 100_000:
            raise BudgetStop("Request exceeds conservative short-context bound")
        def mutate(data):
            input_rate = positive_rate(data.get("input_usd_per_million_upper"))
            output_rate = positive_rate(data.get("output_usd_per_million"))
            reserve = (input_bound * input_rate + output_cap * output_rate) / 1_000_000
            charged = sum(row["charged_usd"] for row in data["requests"])
            if not math.isfinite(charged) or charged < 0 or charged + reserve > positive_rate(data.get("limit_usd")):
                raise BudgetStop("Insufficient budget for the next request's worst case")
            index = len(data["requests"])
            data["requests"].append({
                "index": index, "label": self.label, "model": request["model"],
                "input_token_bound": input_bound, "output_cap": output_cap,
                "reserved_usd": reserve, "charged_usd": reserve, "status": "in_flight",
            })
            return index

        return self.update(mutate)

    def finish(self, index: int, response: object | None, error: str, elapsed_ms: int) -> None:
        def mutate(data):
            row = data["requests"][index]
            row.update(status=error or "ok", elapsed_ms=elapsed_ms)
            usage = getattr(response, "usage", None)
            inp = getattr(usage, "input_tokens", getattr(usage, "prompt_tokens", None))
            out = getattr(usage, "output_tokens", getattr(usage, "completion_tokens", None))
            if not error and type(inp) is int and type(out) is int and inp >= 0 and out >= 0:
                if inp > row["input_token_bound"] or out > row["output_cap"]:
                    raise BudgetStop("Usage exceeded its preflight bound; stop and audit")
                input_rate = positive_rate(data["input_usd_per_million_upper"])
                output_rate = positive_rate(data["output_usd_per_million"])
                row.update(input_tokens=inp, output_tokens=out,
                           charged_usd=(inp * input_rate + out * output_rate) / 1_000_000)

        self.update(mutate)


class BudgetTransport(OpenAISDKTransport):
    """One ledger reservation per SDK call, without enabling SDK-internal retries."""

    def __init__(self, ledger: SpendLedger):
        super().__init__()
        self.ledger = ledger

    async def create(self, *, client, request, responses, timeout_seconds, max_retries):
        index = self.ledger.reserve(request)
        started = time.perf_counter()
        response = None
        error = ""
        try:
            response = await super().create(
                client=client, request=request, responses=responses, timeout_seconds=timeout_seconds, max_retries=0,
            )
            return response
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            self.ledger.finish(index, response, error, round((time.perf_counter() - started) * 1000))


async def run_child(args: argparse.Namespace) -> None:
    from dotenv import dotenv_values
    from nycti.chat.contracts import EvidenceMode
    from nycti.config import Settings
    from nycti.runtime import isolated_agent
    from nycti_benchmarks.artifacts import write_reports
    from nycti_benchmarks.baseline import write_live_benchmark_baseline
    from nycti_benchmarks.discord_context import execute_benchmark_case
    from nycti_benchmarks.suite import load_live_benchmark_manifest, run_live_benchmark_suite

    # Both arms receive the same model and no production tools, fallback, or database settings.
    env = dotenv_values(args.env_file)
    api_key = (env.get("OPENAI_API_KEY") or "").strip()
    if not api_key:
        raise BudgetStop("The supplied env file must contain an OpenAI key")
    if (env.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/") != "https://api.openai.com/v1":
        raise BudgetStop("Unexpected primary provider")
    settings = Settings(
        discord_token="benchmark-only", database_url="sqlite+aiosqlite:///:memory:", openai_api_key=api_key,
        openai_chat_model="gpt-5.6-terra", openai_reasoning_effort="high", openai_service_tier="default",
    )
    manifest = load_live_benchmark_manifest(args.manifest)
    evidence = EvidenceMode.INTERNAL if args.normal_chat else EvidenceMode.CITED
    transport = BudgetTransport(SpendLedger(args.ledger, args.child))
    async with isolated_agent(settings=settings, transport=transport) as agent:
        result = await run_live_benchmark_suite(
            execute_case=partial(execute_benchmark_case, agent, manifest, evidence_mode=evidence),
            manifest=manifest, mode="fixtures", case_id=args.case_ids or CASES,
        )
    write_reports(result, results=args.output / f"{args.child}-results.md",
                  traces=args.output / f"{args.child}-traces.md")
    write_live_benchmark_baseline(args.output / f"{args.child}-baseline.json", result)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ledger", type=Path, help="Reuse this request's existing spend ledger; never reset it.")
    parser.add_argument("--case-id", action="append", dest="case_ids")
    parser.add_argument("--normal-chat", action="store_true", help="Use production's internal evidence mode in both arms.")
    parser.add_argument("--child")
    parser.add_argument("--budget-usd", type=float, help="Approved maximum across all pairs")
    parser.add_argument("--input-rate", type=float, help="Verified USD per million input tokens, including cache writes")
    parser.add_argument("--output-rate", type=float, help="Verified USD per million output tokens")
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args()
    for key in ("baseline", "candidate", "env_file", "output"):
        setattr(args, key, getattr(args, key).resolve())
    args.ledger = (args.ledger or args.output / "spend.json").resolve()
    if args.child:
        import nycti
        import nycti_benchmarks
        arm = args.child.rsplit("-", 1)[-1]
        if arm not in {"baseline", "candidate"} or args.manifest is None:
            parser.error("Invalid comparison arm or manifest")
        root = getattr(args, arm) / "src"
        if any(not pkg.__file__ or Path(pkg.__file__).resolve().parent != root / pkg.__name__
               for pkg in (nycti, nycti_benchmarks)):
            parser.error("Comparison loaded a package from the wrong source directory")
        asyncio.run(run_child(args))
        return
    try:
        limits = dict(limit_usd=positive_rate(args.budget_usd),
                      input_usd_per_million_upper=positive_rate(args.input_rate),
                      output_usd_per_million=positive_rate(args.output_rate))
    except BudgetStop as error:
        parser.error(str(error))
    args.output.mkdir(parents=True, exist_ok=True)
    ledger_path = args.ledger
    if ledger_path.exists():
        data = json.loads(ledger_path.read_text())
        if any(data.get(key) != value for key, value in limits.items()):
            raise SystemExit("Existing budget or price bounds differ; refusing to reset the ledger")
    else:
        with ledger_path.open("x") as stream:
            json.dump({**limits, "cache_discount": "ignored", "retries": 0, "fallback": "disabled",
                       "requests": []}, stream, indent=2)
    manifest_snapshot = args.output / "manifest.json"
    if manifest_snapshot.exists():
        raise SystemExit("Refusing to overwrite an existing experiment")
    shutil.copyfile(args.candidate / "benchmarks/live_cases.json", manifest_snapshot)
    (args.output / "experiment.json").write_text(json.dumps({
        "evidence_mode": "internal" if args.normal_chat else "cited",
        "model": "gpt-5.6-terra", "reasoning": "high", "tier": "default",
        "fallback": "disabled", "pairs": 3, "cases": args.case_ids or list(CASES),
        "spend_ledger": os.path.relpath(ledger_path, args.output),
    }, indent=2))
    for pair in range(1, 4):
        for arm in (("baseline", "candidate") if pair % 2 else ("candidate", "baseline")):
            source = getattr(args, arm)
            label = f"pair-{pair}-{arm}"
            command = [
                sys.executable, str(Path(__file__).resolve()),
                "--baseline", str(args.baseline), "--candidate", str(args.candidate),
                "--env-file", str(args.env_file), "--output", str(args.output),
                "--child", label,
                "--manifest", str(manifest_snapshot), "--ledger", str(ledger_path),
            ]
            for case_id in args.case_ids or ():
                command.extend(("--case-id", case_id))
            if args.normal_chat:
                command.append("--normal-chat")
            env = {**os.environ, "PYTHONPATH": str(source / "src")}
            print(f"Starting {label}", flush=True)
            with (args.output / f"{label}.log").open("w") as log:
                result = subprocess.run(command, cwd=source, env=env, stdout=log, stderr=subprocess.STDOUT,
                                        timeout=300, check=False)
            print(f"Finished {label}: exit={result.returncode}", flush=True)
            if result.returncode:
                raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
