"""Replay public synthetic traces against today's harness. No credentials or model calls."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import socket
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx

from nycti.agent import Agent
from nycti.chat.contracts import EvidenceMode
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.llm.claude_budget import ClaudeBudget
from nycti.llm.claude_chat import ClaudeChat
from nycti.llm.tool_calls import LLMToolCall
from nycti.prompts import get_system_prompt
from nycti_benchmarks.contracts import LiveBenchmarkSuiteResult
from nycti_benchmarks.discord_context import run_agent_suite
from nycti_benchmarks.memory_timeline import simulate_memory_timeline
from nycti_benchmarks.mock_discord import MockGuild
from nycti_benchmarks.review import _read, rescore
from nycti_benchmarks.simulation import compare_runs, offline_settings, simulate_market_watches, timed_probes, turn
from nycti_benchmarks.simulation import simulate_personal_controls
from nycti_benchmarks.suite import load_live_benchmark_manifest


ROOT = Path(__file__).resolve().parents[1] / "benchmarks"
MANIFEST = ROOT / "mock_discord.json"
ARCHIVE = ROOT / "results/2026-12-17-mock-discord"


def comparable(call: dict) -> dict:
    """Archived saves and quote rows predate ticker sorting. Keep every other field exact."""
    text = call["content"]
    if call["tool"] == "market_report" and text.startswith("Quotes ("):
        header, *rows = text.splitlines()
        text = "\n".join([header, *sorted(rows)])
    elif call["tool"] == "watchlist" and text.startswith("Saved your watchlist: ") and text.endswith("."):
        header, _, symbols = text[:-1].partition(": ")
        text = header + ": " + ", ".join(sorted(symbols.split(", "))) + "."
    return {**call, "content": text}


class RecordedDecisions:
    """Never let a missing/extra call consume the next request's decisions."""

    def __init__(self, rows: list[dict]) -> None:
        self.retired_repairs: dict[str, dict] = {}
        self.rows = [self._decisions(row) for row in rows]
        self.index = self.step = self.tool = 0
        self.errors: list[str] = []

    def _decisions(self, row: dict) -> tuple[str, list[dict], list[dict], str]:
        """Replay the model's answer before any retired server-directed quote repair."""
        case_id, metrics = row["case_id"], row["metrics"]
        steps = [s for s in metrics["_diagnostic_agent_steps_json"] if s.get("prompt_tokens")]
        calls = metrics["_diagnostic_tool_fixtures_json"]
        if len(steps) != metrics["agent_model_turn_count"]:
            raise ValueError(f"Incomplete archived model turns: {case_id}")
        if not (metrics.get("quote_verification_correction_count") or metrics.get("quote_coverage_correction_count")):
            return case_id, steps, calls, row["answer"]

        # A later answer may cite tools the model hadn't run when it first stopped.
        drafts = [m["content"] for m in metrics["_diagnostic_agent_messages_json"]
                  if m["role"] == "assistant" and not m.get("tool_calls") and m.get("content")]
        stops = [i for i, step in enumerate(steps[:-1]) if not step["details"]["tool_calls"]]
        if len(drafts) != 1 or len(stops) != 1 or metrics.get("evidence_repair_count"):
            raise ValueError(f"Ambiguous archived repair: {case_id}")
        end = stops[0] + 1
        used = sum(step["details"]["tool_calls"] for step in steps[:end])
        self.retired_repairs[case_id] = {
            "removed_model_turns": len(steps) - end, "removed_tools": [c["tool"] for c in calls[used:]],
            "archived_final_answer": row["answer"],
        }
        return case_id, steps[:end], calls[:used], drafts[0]

    async def complete_chat_turn(self, **kwargs):
        case_id, steps, expected, answer = self.rows[self.index]
        if self.step >= len(steps) or steps[self.step]["feature"] != kwargs["feature"]:
            self.errors.append(case_id)
            raise ValueError("Unexpected model turn in replay")
        count = steps[self.step]["details"]["tool_calls"]
        calls = expected[self.tool:self.tool + count]
        self.step += 1
        self.tool += count
        return turn(kwargs["feature"], "" if count else answer, [
            LLMToolCall(f"replay-{i}", call["tool"], json.dumps(call["arguments"]))
            for i, call in enumerate(calls, self.tool - count)
        ])

    async def advance(self, attempt) -> None:
        case_id, steps, expected_calls, _ = self.rows[self.index]
        actual_calls = json.loads(attempt.execution.metrics.get("_diagnostic_tool_fixtures_json", "[]"))
        if (attempt.case.case_id != case_id or self.step != len(steps)
                or self.tool != len(expected_calls)
                or list(map(comparable, actual_calls)) != list(map(comparable, expected_calls))):
            self.errors.append(case_id)
        self.index += 1
        self.tool = self.step = 0


def offline_agent(model: Any) -> Agent:
    settings = offline_settings()
    # ReplayRequest supplies the actual mock guild's context and isolated tool runner.
    unused: Any = None
    return Agent(settings=settings, database=unused, context_builder=unused, vision=unused,
                 orchestrator=ChatOrchestrator(settings=settings, llm_client=model, tool_runner=unused))


async def scripted_checks(*, profile: str = "opus-5-6-medium") -> LiveBenchmarkSuiteResult:
    """Exercise synthetic replies and the real tools. Only live runs test model judgment."""
    def call(tool: str, **args: Any):
        return turn("chat_reply", "", [LLMToolCall(tool, tool, json.dumps(args))])

    def say(text: str):
        return turn("chat_reply", text, [])

    notice = "https://bench.nycti.invalid/exchange/bslt"
    release = ("https://bench.nycti.invalid/ir/2026/Rillstone-Memory-Systems-Announces-Third-Quarter-"
               "Fiscal-2026-Results-and-Outlook/482acf/report")
    decisions = [
        say("Not necessarily. Revenue per person isn't pay; profit sharing matters."),
        say("A bigger team can raise the director's level, but not guarantee higher pay."),
        call("market_report", session="overnight", finish=True),
        call("web", queries=["largest companies worldwide by market cap July 9 close"]),
        call("url_extract", url="https://bench.nycti.invalid/market/world-close-2026-07-09"),
        say("July 9 close: AURX $965B, ORVI $910B, PAVO $860B, FENN $730B, KIRN $650B, "
            "RUVO $590B, JOLT $480B, FYRA $375B, BEXO $325B, QORI $200B."),
        say("AURX $965B, ORVI $910B, FENN $730B."),
        call("market_report", view="performance", period="ytd", finish=True),
        call("market_report", symbols=["AMD", "MU"], session="overnight", finish=True),
        call("watchlist", action="add_report", finish=True),
        call("market_report", symbols=["NVDA"], session="overnight", finish=True),
        call("watchlist", action="add_report", finish=True),
        call("web", queries=["Rillstone RLSM earnings"]),
        say("Not yet, only the preview."),
        call("web", queries=["Rillstone RLSM results", "RLSM consensus"]),
        call("url_extract", url=release),
        call("url_extract", url="https://bench.nycti.invalid/preview/rlsm"),
        call("earnings_card", symbol="RLSM", period="Q3 FY2026", basis="Adjusted", eps="3.47",
             release_url=release, revenue="7.92B", estimate_url="https://bench.nycti.invalid/preview/rlsm",
             expected_eps="3.04", guidance="Business outlook for Q4 FY2026: revenue $8.6 billion +/- $0.2 billion; "
             "adjusted EPS $3.85 +/- $0.10.", finish=True),
        call("market_report", view="relative", period="ytd", finish=True),
        say("Pax gave an $81 limit, still pending. That's not a fill price."),
        say("No. That one order tells us nothing about earlier holdings."),
        say("$74 per share: ($432 + $160) / 8."),
        call("market_report", symbols=["MU", "AMD", "SPCX"], session="overnight", finish=True),
        call("market_report", session="overnight", finish=True),
        call("market_report", symbols=["MU", "AMD", "SPCX"], view="performance", period="ytd", finish=True),
        call("market_report", view="performance", period="ytd", finish=True),
        call("url_extract", url=notice),
        say("BSLT halted pending news. The notice doesn't say delisted."),
        call("url_extract", url=notice),
        say("Not yet. Trading is scheduled to resume at 15:45 UTC."),
        call("url_extract", url=notice),
        say("It resumed at 15:45 UTC. First print: $38.20."),
        call("market_report", symbols=["VRLN"], finish=True),
        call("quote", symbols=["VRLN"]),
        say("Down 5% from $90 to $85.50."),
        say("No. Two quotes tell you the change, not the high between them."),
        say("I don't know who wrote it. I'll drop the nickname."),
        call("profile_update", action="remove", old_text="Captain Compass"),
        say("Only Nova can change their own note in chat."),
        call("profile_update", action="add", new_text="I prefer trains"),
        call("profile_update", action="replace", old_text="trains", new_text="ferries"),
        say("You prefer paper maps and ferries."),
        say("Your title is Admiral Vale/sky pilot, Keeper of Atlas, Chief Navigator."),
        call("profile_update", action="remove", old_text="Keeper of Atlas, Chief Navigator",
             also_remove=["Admiral Vale"]),
        say("Sky pilot."),
        say("I'd just keep northwind."),
        call("profile_update", action="replace", old_text="Count of Pine / northwind", new_text="northwind"),
        say("Northwind."),
        say("Which part do you want gone?"),
        call("profile_update", action="remove", old_text="Keeper of the North Gate"),
        say("You prefer sleeper trains."),
    ]
    # Mock the wire, not the turn, so the real Claude adapter and budget run.
    # Simulate a burst within one TTL. Token counts are fixtures, not measurements.
    prefixes: set[str] = set()
    responses = iter(enumerate(decisions))

    def respond(request: httpx.Request) -> httpx.Response:
        index, decision = next(responses)
        data = json.loads(request.content)
        assert data["system"] == [{"type": "text", "text": get_system_prompt(),
                                   "cache_control": {"type": "ephemeral", "ttl": "5m"}}]
        assert request.content.count(b'"cache_control":') == 1
        prefix = json.dumps([data.get("tools"), data["system"]])
        hit = prefix in prefixes
        prefixes.add(prefix)
        content = [{"type": "tool_use", "id": f"sim-{index}-{i}", "name": call.name,
                    "input": json.loads(call.arguments)} for i, call in enumerate(decision.tool_calls)]
        return httpx.Response(200, json={
            "model": data["model"], "content": content or [{"type": "text", "text": decision.text}],
            "stop_reason": "tool_use" if content else "end_turn",
            "usage": {"input_tokens": 100, "output_tokens": 20, "speed": data.get("speed", "standard"),
                      "cache_creation_input_tokens": 0 if hit else 1024, "cache_read_input_tokens": 1024 if hit else 0},
        })

    async with MockGuild() as guild, httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        config: Any = SimpleNamespace(settings=SimpleNamespace(
            anthropic_chat_profile=profile, anthropic_api_key="disabled"))
        model = ClaudeChat(config, budget=ClaudeBudget(guild.db, 10), http=http)

        async def reset(_attempt):
            model.clear_history()

        batch = await run_agent_suite(
            offline_agent(model), load_live_benchmark_manifest(MANIFEST), mode="fixtures",
            case_id=["mock-pay-2", "mock-rank-3", "mock-ytd-1", "mock-copy-4", "mock-card-2", "mock-relative-1",
                     "mock-order-3", "mock-switch-4", "mock-halt-3", "mock-peak-3", "mock-profile-6",
                     "mock-trim-3", "mock-revise-3", "mock-clarify-3"],
            repeats=1, evidence_mode=EvidenceMode.INTERNAL, on_attempt=reset,
        )
        if batch.observer_errors or next(responses, None) is not None:
            raise ValueError("Incomplete scripted Claude replay")
        return batch


async def replay(path: Path) -> list[dict]:
    expected = rescore(path, MANIFEST)["rows"]
    model = RecordedDecisions(_read(path))
    batch = await run_agent_suite(
        offline_agent(model), load_live_benchmark_manifest(MANIFEST), mode="fixtures",
        case_id=[r["id"] for r in expected], repeats=1, evidence_mode=EvidenceMode.INTERNAL, on_attempt=model.advance,
    )
    if batch.observer_errors or len(batch.attempts) != len(expected):
        raise ValueError(f"Replay incomplete: {batch.observer_errors}")
    return [
        {"case": a.case.case_id, "expected": old["status"], "status": a.status,
         "matched_tools": a.case.case_id not in model.errors, "failures": a.evaluation.failed_checks,
         **({"retired_quote_repair": repair} if (repair := model.retired_repairs.get(a.case.case_id)) else {}),
         "answer": a.execution.answer if a.execution else ""}
        for a, old in zip(batch.attempts, expected, strict=True)
    ]


async def simulate(repeats: int) -> dict:
    checks = {name: await replay(ARCHIVE / f"{name}-traces.md") for name in ("suite", "state-retest")}
    scripted: dict[str, dict] = {}
    for attempt in (await scripted_checks()).attempts:
        execution = attempt.execution
        # Archive the real tool exchanges, not the mock adapter's made-up token usage or costs.
        scripted[attempt.case.case_id] = {
            "status": attempt.status, "failures": attempt.evaluation.failed_checks,
            "prompt": attempt.case.prompt, "answer": execution.answer if execution else "",
            "channel_content": execution.channel_content if execution else None,
            "tools": json.loads(str(execution.metrics.get("_diagnostic_tool_fixtures_json", "[]"))) if execution else [],
        }
    for name, passed in {**await simulate_market_watches(), **await simulate_personal_controls()}.items():
        scripted[name] = {"status": "pass" if passed else "fail", "failures": []}
    scripted.update(await simulate_memory_timeline())
    probes = []
    for sample in range(repeats):
        probes.extend(await timed_probes(sample))
    return {"mode": "scripted offline replay; no new model judgments", "replay": checks, "timed": probes,
            "scripted": scripted}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timed", type=int, default=0, choices=range(1, 10), metavar="REPEATS",
                        help="Also exercise real deadlines with controlled delays (1-9 repeats).")
    parser.add_argument("--output", type=Path, help="New JSON result file. Existing files are never overwritten.")
    parser.add_argument("--compare", type=Path, nargs=2, metavar=("BEFORE", "AFTER"),
                        help="Compare two saved timing runs without replaying anything.")
    args = parser.parse_args()
    if args.compare:
        if args.timed or args.output:
            parser.error("--compare only reads existing files")
        before, after = (json.loads(path.read_text(encoding="utf-8")) for path in args.compare)
        medians, failures = compare_runs(before, after)
        for case, (start, end) in medians.items():
            print(f"{case}: {start:g} -> {end:g} ms")
        if failures:
            raise SystemExit("\n".join(failures))
        return
    with patch.object(socket.socket, "connect", side_effect=AssertionError("offline simulation")):
        report = asyncio.run(simulate(args.timed))
    if args.output:
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2)
            output.write("\n")
    changes: list[str] = []
    for name, rows in report["replay"].items():
        print(f"{name}: {sum(r['status'] == 'pass' for r in rows)}/{len(rows)}")
        changes.extend(r["case"] for r in rows if r["status"] != r["expected"] or not r["matched_tools"])
    for name, row in report["scripted"].items():
        print(f"scripted: {name} {row['status']}", *row["failures"])
        if row["status"] != "pass":
            changes.append(name)
    for row in report["timed"]:
        print(row["case"], row["elapsed_ms"], "ms", "ok" if row["passed"] else "FAIL")
    if changes or any(not r["passed"] for r in report["timed"]):
        raise SystemExit(f"Check changed outcomes: {changes}")


if __name__ == "__main__":
    main()
