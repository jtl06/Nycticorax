"""CLI-only, text fixture replay with one non-expiring Claude spend ledger."""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, closing
from functools import partial
import json
import os
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
from typing import Unpack, cast

from dotenv import load_dotenv
import httpx
from sqlalchemy import insert, update

from nycti.agent import Agent, AgentRequest
from nycti.chat.context import ChatContextBuilder
from nycti.chat.contracts import AgentReply
from nycti.chat.orchestrator import ChatOrchestrator, Turn
from nycti.chat.tool_runner import ToolRunner
from nycti.config import ConfigurationError, Settings
from nycti.db.inspection import read_sqlite
from nycti.db.models import AppState, Base
from nycti.db.session import Database
from nycti.llm.claude_budget import KEY, ClaudeBudget
from nycti.llm.claude_chat import PROFILES, ClaudeChat
from nycti.llm.client import OpenAIClient
from nycti.llm.types import LLMChatTurn, TurnOptions
from nycti.replay import ReplayRequest
from nycti.vision import VisionContextService
from nycti_benchmarks.contracts import LiveBenchmarkManifest, LiveBenchmarkMode
from nycti_benchmarks.fixtures import LiveBenchmarkFixtureExecutor

PROFILE = "fable-low-fast"
MODEL = "claude-fable-5-2"
# Independent pricing pins: changing application profiles must not expand an existing approval.
REVIEWED = {
    PROFILE: (MODEL, "low", "fast", 16, 80),
    "fable-low-standard": (MODEL, "low", "standard", 8, 40),
    "opus-medium": ("claude-opus-5-5", "medium", "standard", 4, 20),
    "sonnet-medium": ("claude-sonnet-5-5", "medium", "standard", 2, 10),
}


class BudgetStop(BaseException):
    """Never turn a spending stop into a retry, answer repair or another case."""


class _AuditRequired(BudgetStop):
    """Even the original hold may no longer be an upper bound."""


def microdollars(raw: str) -> int:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,6})?", raw):
        raise argparse.ArgumentTypeError("Use positive USD with at most six decimal places.")
    dollars, _, fraction = raw.partition(".")
    amount = int(dollars) * 1_000_000 + int(fraction.ljust(6, "0"))
    if not amount:
        raise argparse.ArgumentTypeError("The USD cap must be positive.")
    return amount


def _settings(path: Path, profile: str | None) -> Settings:
    # This is an allowlist, not an overlay on the bot's providers or credentials.
    load_dotenv()
    if profile is None and os.environ.get("ANTHROPIC_CHAT_PROFILE", "").strip() != PROFILE:
        raise BudgetStop(f"Require ANTHROPIC_CHAT_PROFILE={PROFILE} for the Fable-only runner.")
    name = PROFILE if profile is None else profile
    if name not in REVIEWED or os.environ.get("ANTHROPIC_BASE_URL"):
        raise BudgetStop("Require a reviewed Claude profile and no endpoint override.")
    # Pin the reviewed route and upper rates. ClaudeChat owns serialization and pricing.
    route = PROFILES.get(name)
    if not route or route != REVIEWED[name] or not all(type(rate) is int for rate in route[3:]):
        raise BudgetStop("Claude profile or pricing changed; verify before running.")
    try:
        return Settings.from_env({
            "DISCORD_TOKEN": "disabled", "OPENAI_API_KEY": "disabled", "OPENAI_CHAT_MODEL": route[0],
            "DATABASE_URL": f"sqlite+aiosqlite:///{path}", "ANTHROPIC_CHAT_PROFILE": name,
            "ANTHROPIC_API_KEY": os.environ.get("ANTHROPIC_API_KEY", ""),
            "ANTHROPIC_CREDIT": os.environ.get("ANTHROPIC_CREDIT", ""),
        })
    except ConfigurationError:
        raise BudgetStop("Require ANTHROPIC_API_KEY and positive whole-dollar ANTHROPIC_CREDIT.") from None


def _spent(path: Path, approval_key: str, approval: str) -> int:
    """Check before opening an existing file for writes. Never adopt an app DB or reset a missing row."""
    try:
        with closing(read_sqlite(path)) as db:
            if db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() != [("app_state",)]:
                raise BudgetStop("Not an isolated benchmark ledger.")
            rows = dict(db.execute("SELECT key, value FROM app_state"))
        if rows.get(approval_key) != approval or set(rows) != {approval_key, KEY}:
            raise BudgetStop("Ledger approval, pricing or cap mismatch; refusing to reset.")
        entries = json.loads(rows[KEY])
        if not isinstance(entries, dict) or any(
            not re.fullmatch("[0-9a-f]{32}", ticket) or not isinstance(entry, list) or len(entry) != 2
            or entry[0] != 0 or type(entry[1]) is not int or entry[1] <= 0
            for ticket, entry in entries.items()
        ):
            raise BudgetStop("Invalid Claude ledger entries.")
        return sum(entry[1] for entry in entries.values())
    except (OSError, sqlite3.Error, ValueError, TypeError):
        raise BudgetStop("Cannot verify the existing Claude ledger.") from None


async def _check_response(response: httpx.Response, *, model: str, speed: str) -> None:
    """Before settlement, reject nonstandard billing or a different route. Leave the full hold."""
    if response.status_code != 200:
        delay = response.headers.get("retry-after", "")
        retry = f" Retry after {delay}s." if delay.isdecimal() else ""
        raise BudgetStop(f"{model} HTTP {response.status_code}; reservation retained.{retry}")
    await response.aread()
    data = response.json()
    usage = data["usage"]
    if (data.get("model") != model or usage.get("speed", "standard") != speed
            or usage.get("service_tier", "standard") != "standard"
            or usage.get("cache_creation_input_tokens") or usage.get("cache_read_input_tokens")
            or any((usage.get("server_tool_use") or {}).values())):
        raise _AuditRequired("Unexpected Claude route or usage; audit the ledger before resuming.")
    if (usage["input_tokens"] > len(response.request.content) + 2048
            or usage["output_tokens"] > json.loads(response.request.content)["max_tokens"]):
        raise _AuditRequired("Usage exceeded the reservation bounds; stop and audit the ledger.")


class _CappedClaude(ClaudeChat):
    async def _turn(self, **options: Unpack[TurnOptions]) -> LLMChatTurn:
        if (self.disabled or options["model"] != self.model or options["feature"] not in tuple(Turn)
                or type(options["max_tokens"]) is not int or not 0 < options["max_tokens"] <= 8192
                or not all(isinstance(m.get("content"), str) for m in options["messages"])):
            raise BudgetStop("Only bounded Claude foreground text turns are permitted.")
        try:
            # Use the production Messages adapter, but never enter its overflow path.
            turn = await self._attempt(options)
        except asyncio.CancelledError:
            self.disabled = True  # An outer wait_for may turn cancellation into a recovery attempt.
            raise
        except Exception as exc:
            raise BudgetStop(f"Claude request failed ({type(exc).__name__}); check the ledger.") from None
        if turn is None or self.disabled:
            raise BudgetStop("Claude cap insufficient or turn could not be verified; no fallback.")
        return turn


class _FixtureAgent(Agent):
    async def respond(self, request: AgentRequest | ReplayRequest) -> AgentReply:
        chat = self.orchestrator.llm_client
        if (not isinstance(request, ReplayRequest) or request.prepared is None or request.image_attachment_urls
                or type(request.tools) is not ToolRunner or type(request.tools.executor) is not LiveBenchmarkFixtureExecutor
                or not isinstance(chat, _CappedClaude)):
            raise BudgetStop("Capped Claude accepts only prepared text replays with frozen tools.")
        try:
            return await super().respond(request)
        finally:
            # The suite is sequential. Never carry signed tool history across attempts.
            chat.tool_turns.clear()


@asynccontextmanager
async def capped_claude_agent(
    cap: int, ledger: Path, *, manifest: LiveBenchmarkManifest, case_ids: Sequence[str] | None,
    profile: str | None = None, outputs: Sequence[Path] = (), transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[Agent]:
    """One approval per ledger, including all repeats, scenario prefixes and aborted attempts."""
    if type(cap) is not int or cap <= 0:
        raise BudgetStop("Require a positive integer microdollar cap.")
    fixtures = [case for case in manifest.cases if case.mode == LiveBenchmarkMode.FIXTURES]
    chosen = [case for case in fixtures if case_ids is None or case.case_id in case_ids]
    if not chosen or (case_ids and set(case_ids) != {case.case_id for case in chosen}):
        raise BudgetStop("Select only known fixture case IDs.")
    for case in fixtures:
        if case.image_fixture and any(
            case == end or (case.scenario_id and case.scenario_id == end.scenario_id and case.scenario_turn <= end.scenario_turn)
            for end in chosen
        ):
            raise BudgetStop("Claude fixture runs must be text only, including scenario prerequisites.")

    path = ledger.resolve()
    if ledger.is_symlink() or path.suffix not in {".db", ".sqlite", ".sqlite3"} or "?" in str(path):
        raise BudgetStop("Use a dedicated .db, .sqlite or .sqlite3 file, not a link or URL.")
    if any(Path(str(path) + suffix) in outputs for suffix in ("", "-wal", "-shm", "-journal")):
        raise BudgetStop("Ledger and SQLite sidecars must be separate from all report files.")
    settings = _settings(path, profile)
    model, _, speed, _, _ = REVIEWED[settings.anthropic_chat_profile]
    if profile is None:  # Fable-only approvals cannot be broadened by changing CLI flags.
        approval_key, approval = "benchmark:fable:v1", json.dumps([cap, PROFILE, REVIEWED[PROFILE]])
    else:
        approval_key, approval = "benchmark:claude:v2", json.dumps([cap, REVIEWED], sort_keys=True)
    spent = partial(_spent, path, approval_key, approval)
    database = Database(settings)
    try:
        # A fixed clock turns the rolling budget into a lifetime limit, including after restart.
        budget = ClaudeBudget(database, settings.anthropic_credit_usd, clock=lambda: 0)
        if cap > budget.limit:
            raise BudgetStop("Cap exceeds 90% of configured ANTHROPIC_CREDIT.")
        budget.limit = cap
        if path.exists():
            if not path.is_file() or path.stat().st_nlink != 1 or spent() >= cap:
                raise BudgetStop("Ledger must be a dedicated file with budget remaining.")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(mode=0o600, exist_ok=False)
            async with database.engine.begin() as connection:
                await connection.run_sync(Base.metadata.tables[AppState.__tablename__].create)
                await connection.execute(insert(AppState), [
                    {"key": approval_key, "value": approval}, {"key": KEY, "value": "{}"},
                ])

        async with httpx.AsyncClient(
            transport=transport, trust_env=False, event_hooks={"response": [partial(_check_response, model=model, speed=speed)]},
        ) as http:
            # The production adapter reads credentials through fallback.settings. No OpenAI client exists here.
            credentials = cast(OpenAIClient, SimpleNamespace(settings=settings))
            chat = _CappedClaude(credentials, budget=budget, http=http)
            agent = _FixtureAgent(
                settings=settings, database=database, vision=VisionContextService(settings, chat),
                context_builder=ChatContextBuilder(memory_service=None, channel_alias_service=None, member_alias_service=None),
                orchestrator=ChatOrchestrator(
                    settings=settings, llm_client=chat, tool_runner=ToolRunner(LiveBenchmarkFixtureExecutor()),
                ),
            )
            try:
                yield agent
            finally:
                charged = spent()
                print(f"model={model} claude_cap_micro_usd={cap} charged_including_holds_micro_usd={charged}", flush=True)
    except _AuditRequired:
        # Keep every charge and hold, but invalidate approval for subsequent CLI invocations.
        async with database.session_factory.begin() as session:
            await session.execute(update(AppState).where(AppState.key == approval_key).values(value="audit required"))
        raise
    finally:
        await database.engine.dispose()
