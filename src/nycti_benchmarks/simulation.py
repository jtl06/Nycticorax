"""Offline delay and fault probes: production orchestration, synthetic users and providers."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
import json
from statistics import median
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from nycti.agent import AgentRequest
from nycti.chat.tool_io import WriteReceipts
from nycti.discord.reply_controls import reply_actions, reply_view
from nycti.page_watches import poll_page_watches
from nycti.request_control import RequestUpdates
from nycti.runtime import Runtime, build_application
from nycti.tavily.models import TavilyExtractResponse, TavilyExtractResult

from nycti.chat.action_confirmation import ActionConfirmationError, ActionConfirmationStore
from nycti.chat.execution_plan import Conversation
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.tool_io import RequestScope
from nycti.chat.tool_runner import ToolRunner
from nycti.chat.tools.registry import TOOL_SPECS
from nycti.chat.tools.actions import ActionService
from nycti.config import Settings
from nycti.db.models import UserSettings
from nycti.discord.reply_controls import LABELS, _dispatch
from nycti.llm.tool_calls import LLMToolCall
from nycti.llm.types import LLMChatTurn, LLMResult, LLMUsage
from nycti.market_receipts import RECEIPTS_KEY
from nycti.market_monitor import poll_market_watches
from nycti.market_watches import leaderboard, personal_watches
from nycti.market_reports import MarketReceipt
from nycti.request_control import ActiveRequestRegistry
from nycti.timing import elapsed_ms
from nycti.yahoo import YahooFinanceHTTPError
from nycti.yahoo.models import YahooMarketSnapshot
from nycti.twelvedata.models import TwelveDataTimeSeries, TwelveDataTimeSeriesPoint
from nycti_benchmarks.contracts import LIVE_BENCHMARK_FIXTURE_NOW as NOW
from nycti_benchmarks.fixture_tools import FixtureLedger, frozen_runtime
from nycti_benchmarks.mock_discord import MockGuild

# Seven-day aggregate p25 / median / p90 in ms, 2026-12-18. Feed splits are
# controlled hypotheses: telemetry measures the quote/report, not each vendor.
DELAYS = {"model": (858, 1172, 2960), "web": (2109, 2391, 3431),
          "quote": (319, 559, 1863), "report": (1742, 1906, 2269)}


def offline_settings() -> Settings:
    return Settings.from_env({"DISCORD_TOKEN": "disabled", "OPENAI_API_KEY": "disabled",
                              "OPENAI_CHAT_MODEL": "scripted", "DATABASE_URL": "sqlite+aiosqlite:///:memory:"})


def turn(feature: str, text: str, calls: list[LLMToolCall]) -> LLMChatTurn:
    usage = LLMUsage(feature, "scripted", 100, 20, 120, 0.0, provider="offline")
    return LLMChatTurn(text, text, usage, calls, "", "tool_calls" if calls else "stop")


class Probe:
    """One isolated conversation. Never open a provider client or real guild."""

    def __init__(self, name: str, sample: int) -> None:
        self.name = name
        self.sample = sample
        self.events: list[dict] = []
        self.calls = 0
        self.runtime: Any = frozen_runtime(FixtureLedger(), minute=12)
        self.start = time.perf_counter()

    async def delay(self, label: str, profile: str | int) -> None:
        ms = DELAYS[profile][self.sample % 3] if isinstance(profile, str) else profile
        event = {"op": label, "start_ms": elapsed_ms(self.start), "delay_ms": ms, "status": "completed"}
        self.events.append(event)
        try:
            await asyncio.sleep(ms / 1000)
        except asyncio.CancelledError:
            event["status"] = "cancelled"
            raise
        finally:
            event["end_ms"] = elapsed_ms(self.start)

    def available_tool_names(self, scope):
        return frozenset({"web", "url_extract", "market_report", "channel_ctx"})

    async def execute(self, *, tool_name, arguments, scope):
        return await TOOL_SPECS[tool_name].invoke(self.runtime, arguments, replace(scope, as_of=NOW))

    def inject(self) -> None:
        runtime = self.runtime
        primary = runtime.market_data_client.get_market_quote
        yahoo = runtime.yahoo_finance_client.get_market_snapshot
        web = runtime.tavily_client.search

        async def snapshot(symbol):
            await self.delay("yahoo", "report" if self.name == "feed-primary-first" else "quote")
            if self.name == "feed-outage":
                raise YahooFinanceHTTPError("Synthetic outage")
            stamp = NOW - (timedelta(days=1) if self.name == "feed-stale" else timedelta(seconds=5))
            return replace(await yahoo(symbol), regular_timestamp=int(stamp.timestamp()),
                           regular_price=99 if self.name == "feed-stale" else 101,
                           regular_previous_close=100, market_state="REGULAR",
                           extended_price=None, extended_timestamp=None, extended_session=None)

        async def quote(symbol):
            await self.delay("primary", "quote" if self.name == "feed-primary-first" else "report")
            return replace(await primary(symbol), close=102, previous_close=100,
                           percent_change=2, is_market_open=True)

        async def search(query, **options):
            await self.delay(f"web:{query}", "web")
            return await web(query, **options)

        runtime.yahoo_finance_client.get_market_snapshot = snapshot
        runtime.market_data_client.get_market_quote = quote
        runtime.tavily_client.search = search
        runtime.settings.channel_context_limit = 12
        runtime.bot = SimpleNamespace(get_channel=lambda _: self)
        runtime.llm_client = self

    async def fetch_message(self, message_id):
        return SimpleNamespace(id=message_id, created_at=NOW)

    async def history(self, **kwargs):
        author = SimpleNamespace(id=2, display_name="Nova", name="Nova", global_name=None, bot=False)
        yield SimpleNamespace(id=1, author=author, created_at=NOW - timedelta(minutes=20), edited_at=None,
                              content="Meet at gate C7.", attachments=[], embeds=[], mentions=[])
        if self.name == "history-long":
            for i in range(30):
                yield SimpleNamespace(id=i+10, author=author, created_at=NOW - timedelta(minutes=21+i), edited_at=None,
                                      content="Prior discussion. " * 10, attachments=[], embeds=[], mentions=[])

    async def complete_chat(self, **kwargs):
        await self.delay("summary", 15_009)
        return LLMResult("Meet at gate C7.", LLMUsage(kwargs["feature"], "offline", 40, 6, 46, 0))

    async def complete_chat_turn(self, **kwargs):
        feature = kwargs["feature"]
        self.calls += 1
        if self.name.startswith("recovery"):
            if self.calls == 1:
                await self.delay("provider-error", 551)
                raise RuntimeError("Synthetic failure")
            await self.delay("recovery", 11_013 if self.name == "recovery" else 60_000)
            return turn(feature, "Recovered.", [])

        await self.delay(feature, "model")

        def call(name, **args):
            return turn(feature, "", [LLMToolCall(str(self.calls), name, json.dumps(args))])

        if self.name.startswith("feed-"):
            return call("market_report", symbols=["AMD"], session="latest", finish=True)
        evidence = " ".join(m["content"] for m in kwargs["messages"] if m["role"] == "tool")
        if self.name.startswith("history"):
            if self.calls == 1:
                return call("channel_ctx", mode="summary")
            return turn(feature, "Gate C7." if "C7" in evidence else "Unknown.", [])
        if self.name == "overlap":
            if self.calls <= 2:
                extra = "ferry" if self.calls == 1 else "solvik"
                return call("web", queries=["Northwind earnings", extra])
            answer = "EPS: 4.21 and 2.18." if "4.21" in evidence and "2.18" in evidence else "Unknown."
            return turn(feature, answer, [])
        # A stubborn researcher tries another variation whenever web remains offered.
        queries = ("Northwind earnings", "Northwind sales", "Northwind outlook", "Northwind Q4")
        if self.calls <= len(queries) and any(t["function"]["name"] == "web" for t in kwargs["tools"] or ()):
            return call("web", queries=[queries[self.calls - 1]])
        return turn(feature, "No Q4 guide." if "not providing" in evidence else "Unknown.", [])

    async def _button(self) -> dict:
        async with MockGuild() as guild:
            self.runtime.database, self.runtime.memory_service = guild.db, guild.memory
            async with guild.db.session_factory.begin() as db:
                db.add(UserSettings(user_id=1, memory_enabled=True, market_watchlist=["AMD"]))
            public = {"requested_symbols": ["MU"], "requested_session": "overnight"}
            snapshot = SimpleNamespace(metrics={RECEIPTS_KEY: json.dumps([public])})
            bot = SimpleNamespace(database=guild.db, agent=SimpleNamespace(tools=ToolRunner(self)),
                                  diagnostics=SimpleNamespace(lookup=AsyncMock(return_value=snapshot)),
                                  _active_requests=ActiveRequestRegistry(), _reply_cooldowns={})
            interaction = SimpleNamespace(id=3, channel_id=1, guild_id=1, user=SimpleNamespace(id=1),
                                          message=SimpleNamespace(id=2))
            self.start = time.perf_counter()
            result = await _dispatch(bot, interaction, "my_stocks")
            passed = (isinstance(result, MarketReceipt) and result.symbols == ("AMD",)
                      and "AMD: $101.00" in result.text and not self.calls)
            return {"case": self.name, "sample": self.sample, "elapsed_ms": elapsed_ms(self.start),
                    "passed": passed, "answer": result.text if isinstance(result, MarketReceipt) else str(result),
                    "model_calls": self.calls, "events": self.events}

    async def run(self) -> dict:
        self.inject()
        if self.name == "my-stocks":
            return await self._button()
        scope = RequestScope(user_id=1, guild_id=1, channel_id=1, source_message_id=2, as_of=NOW)
        chat = ChatOrchestrator(settings=offline_settings(), llm_client=self, tool_runner=ToolRunner(self))
        prompt, expected = PROBES[self.name]
        self.start = time.perf_counter()
        reply, _ = await chat.run(Conversation(
            scope=scope, chat_model="scripted", messages=[{"role": "user", "content": prompt}], request_text=prompt,
        ))
        status = {"recovery": "recovered", "recovery-stall": "fallback"}.get(self.name, "success")
        return {"case": self.name, "sample": self.sample, "elapsed_ms": elapsed_ms(self.start),
                "passed": reply.status == status and expected in reply.text, "status": reply.status,
                "stop": reply.stop_reason, "answer": reply.text, "model_calls": self.calls, "events": self.events}


PROBES = {
    "feed-current": ("quote AMD", "AMD: $101.00"),
    "feed-primary-first": ("quote AMD", "AMD: $101.00"),
    "feed-stale": ("quote AMD", "AMD: $102.00"),
    "feed-outage": ("quote AMD", "AMD: $102.00"),
    "overlap": ("EPS for Northwind and Solvik?", "4.21 and 2.18"),
    "stalled-search": ("Northwind Q4 guidance?", "No Q4 guide."),
    "history": ("where did we say we'd meet?", "Gate C7."),
    "history-long": ("where did we say we'd meet?", "Gate C7."),
    "recovery": ("still there?", "Recovered."),
    "recovery-stall": ("still there?", "couldn't generate a clean reply"),
}


async def timed_probes(sample: int) -> list[dict]:
    cases = [*PROBES]
    if "my_stocks" in LABELS:  # The pre-button baseline has no equivalent click.
        cases.append("my-stocks")
    return list(await asyncio.gather(*(Probe(name, sample).run() for name in cases)))


async def simulate_market_watches() -> dict[str, bool]:
    """Exercise real proposals, permissions, SQLite, one-shot delivery and scoring without a Discord connection."""
    async with MockGuild() as guild:
        permissions = SimpleNamespace(view_channel=True, send_messages=True)
        server = SimpleNamespace(id=11, me=object(), get_member=lambda uid: SimpleNamespace(id=uid))
        channel = SimpleNamespace(guild=server, permissions_for=lambda _: permissions, send=AsyncMock())
        bot = SimpleNamespace(get_channel=lambda cid: channel if cid == 22 else None)
        initial = YahooMarketSnapshot("ACME", currency="USD", regular_timestamp=int(NOW.timestamp()),
                                      regular_price=100, regular_previous_close=100)

        async def history(symbol, **kwargs):
            bar = TwelveDataTimeSeriesPoint("2026-07-13", high=115, low=95, close=101)
            return TwelveDataTimeSeries(symbol, None, None, None, "USD", "1day", [bar])

        yahoo = SimpleNamespace(get_market_snapshot=AsyncMock(return_value=initial), get_price_history=history)
        actions = ActionService(bot, None, guild.db, None, None, ActionConfirmationStore(now=lambda: NOW), yahoo=yahoo)
        runtime: Any = SimpleNamespace(bot=bot, actions=actions, yahoo_finance_client=yahoo)
        checks = {}
        for user, kind, condition, target in (
            (1, "price", "below", "99"), (1, "move", "either", "5"),
            (2, "prediction", "at_least", "115"), (3, "prediction", "above", "115"),
        ):
            who = dict(guild_id=11, channel_id=22, user_id=user)
            scope = RequestScope(guild_id=11, channel_id=22, user_id=user, source_message_id=33, as_of=NOW)
            args = dict(kind=kind, symbol="ACME", comparison=condition, target=target, through="2026-07-13")
            proposal = (await TOOL_SPECS["market_watch"].invoke(runtime, json.dumps(args), scope)).proposal
            if proposal is None:
                return {"mock-watch-proposal": False}
            if kind == "price":
                checks["mock-before-confirm"] = not await personal_watches(guild.db, **who, now=NOW)
                try:
                    await actions.confirm_action(proposal.proposal_id, guild_id=11, channel_id=22, user_id=4)
                except ActionConfirmationError as exc:
                    checks["mock-wrong-owner"] = exc.code == "wrong_user"
                else:
                    checks["mock-wrong-owner"] = False
            receipt = await actions.confirm_action(proposal.proposal_id, **who)
            if "saved #" not in receipt and "locked #" not in receipt:
                return {"mock-watch-confirm": False}
        later = NOW + timedelta(minutes=5)
        yahoo.get_market_snapshot.reset_mock()
        yahoo.get_market_snapshot.return_value = replace(initial, regular_price=95, regular_timestamp=int(later.timestamp()))
        await poll_market_watches(actions, guild_id=11, now=later)
        sent = channel.send.await_args
        checks["mock-shared-alert"] = bool(sent and yahoo.get_market_snapshot.await_count == 1
            and sent.args[0].count("Alert #") == 2 and [u.id for u in sent.kwargs["allowed_mentions"].users] == [1])
        # New process, same volume. Only the two predictions should remain active.
        restarted = ActionService(bot, None, guild.db, None, None, yahoo=yahoo)
        after_close = NOW + timedelta(days=3, hours=7)
        await poll_market_watches(restarted, guild_id=11, now=after_close)
        await poll_market_watches(restarted, guild_id=11, now=after_close)
        scores = await leaderboard(guild.db, guild_id=11, channel_id=22)
        checks["mock-prediction-resolve"] = "<@2>  +1" in scores and "<@3>  -1" in scores
        checks["mock-no-double-ping"] = channel.send.await_count == 3
        checks["mock-channel-privacy"] = "No scored" in await leaderboard(guild.db, guild_id=11, channel_id=23)
        return checks


async def simulate_personal_controls() -> dict[str, bool]:
    """The production agent, two members, disposable settings and scripted, non-billable decisions."""
    async with MockGuild() as guild:
        permissions = SimpleNamespace(view_channel=True, send_messages=True)
        server = SimpleNamespace(id=11, me=object(), get_member=lambda uid: SimpleNamespace(id=uid))
        channel = SimpleNamespace(guild=server, permissions_for=lambda _: permissions, send=AsyncMock())
        settings = offline_settings()
        llm: Any = SimpleNamespace(complete_chat_turn=AsyncMock(), complete_chat=AsyncMock(), fallback_client=None)
        bot: Any = SimpleNamespace(get_channel=lambda cid: channel if cid == 22 else None, user=SimpleNamespace(id=9),
                                   settings=settings, database=guild.db, llm_client=llm, emoji_prompt=None)
        agent, services = build_application(Runtime(settings, guild.db, llm), discord_client=bot)
        agent.orchestrator.telemetry_writer = None  # Single in-memory connection.
        async with guild.db.session_factory.begin() as session:
            for user in (1, 2):
                session.add(UserSettings(user_id=user, memory_enabled=True, market_watchlist=["AAA"]))
        actions = services.actions
        actions.action_confirmations = ActionConfirmationStore(now=lambda: NOW)
        who = dict(guild_id=11, channel_id=22, user_id=1)
        caller = AgentRequest(prompt="Add ABC", source_message_id=33, user_name="Tester",
                              user_global_name="Example", updates=RequestUpdates(33),
                              guild_id=11, channel_id=22, user_id=1)
        registry = ActiveRequestRegistry()
        checks: dict[str, bool] = {}

        async def edit(**options):
            if llm.complete_chat_turn.await_count == 1:
                checks["mock-steer-scope"] = (not registry.steer((22, 2), 34, "wrong caller")
                                              and registry.steer((22, 1), 35, "actually add XYZ instead"))
                symbol = "ABC"
            else:
                symbol = "XYZ" if "actually add XYZ" in str(options["messages"][-1]) else "BAD"
            return turn(options["feature"], "", [LLMToolCall("change", "watchlist", json.dumps(
                {"action": "add", "symbols": [symbol], "finish": True}))])

        llm.complete_chat_turn.side_effect = edit
        reply = await registry.run((22, 1), agent.respond(caller), updates=caller.updates)
        checks["mock-steer-before-write"] = (
            await guild.watchlist(1) == ("AAA", "XYZ") and await guild.watchlist(2) == ("AAA",)
            and len(reply.receipts) == 1 and len(reply.usage) == 2
        )
        view = reply_view(reply_actions(reply), undo=caller.writes.undo)
        if view:
            button: Any = next(b for b in view.children if getattr(b, "label", "") == "Undo")
            click = SimpleNamespace(client=bot, guild_id=11, channel_id=22, user=SimpleNamespace(id=2, bot=False),
                                    message=SimpleNamespace(id=99, author=bot.user),
                                    response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
            await button.callback(click)
            checks["mock-undo-deny-member"] = await guild.watchlist(1) == ("AAA", "XYZ")
            click.user.id = 1
            await button.callback(click)
            checks["mock-undo-watchlist"] = (await guild.watchlist(1) == ("AAA",)
                                             and click.followup.send.await_args.kwargs["ephemeral"])
        else:
            checks["mock-undo-button"] = False

        name, step = "earnings brief", "Compare actuals against consensus and separate guidance."
        learn = LLMToolCall("teach", "skill", json.dumps({"action": "save", "name": name, "steps": [step]}))
        llm.complete_chat_turn.side_effect = [turn("chat_reply", "", [learn])]
        taught = await agent.respond(replace(caller, prompt="Remember this earnings format", updates=None,
                                            writes=WriteReceipts()))
        proposal_id = taught.text.partition("Proposal: `")[2].split("`")[0]
        if not proposal_id:
            return {**checks, "mock-skill-confirmation": False}
        checks["mock-skill-preview"] = (step in taught.text and "Nothing has been executed" in taught.text
                                         and len(taught.usage) == 1)
        await actions.confirm_action(proposal_id, **who)
        llm.complete_chat_turn.reset_mock()
        load = LLMToolCall("use", "skill", json.dumps({"action": "load", "name": name}))
        llm.complete_chat_turn.side_effect = [turn("chat_reply", "", [load]), turn("chat_reply", "Brief.", []),
                                              turn("chat_reply", "", [load]), turn("chat_reply", "No method.", [])]
        for user in (1, 2):
            await agent.respond(replace(caller, user_id=user, prompt="latest results?", updates=None,
                                        writes=WriteReceipts()))
            first, second = llm.complete_chat_turn.await_args_list[-2:]
            initial = str(first.kwargs["messages"][1])
            loaded = str([m["content"] for m in second.kwargs["messages"] if m["role"] == "tool"])
            checks[f"mock-skill-user-{user}"] = ((name in initial) == (user == 1) and step not in initial
                                                 and (step in loaded) == (user == 1))

        url = "https://ir.example.org/news"
        extract = AsyncMock()
        tavily = SimpleNamespace(api_key="offline", extract=extract)
        actions.tavily = tavily
        runtime: Any = SimpleNamespace(bot=bot, actions=actions, tavily_client=tavily)
        proposal = (await TOOL_SPECS["watch_page"].invoke(runtime, json.dumps({
            "url": url, "event": "New guidance published", "hours": 1,
        }), caller.scope())).proposal
        if not proposal:
            return {**checks, "mock-page-proposal": False}
        checks["mock-no-early-poll"] = not extract.await_count

        def page(text):
            extract.return_value = TavilyExtractResponse(url, [TavilyExtractResult(url, text)])

        page("News and updates\nPrior results")
        await actions.confirm_action(proposal.proposal_id, **who)
        page("Prior results\nNews and   updates")
        await poll_page_watches(actions, guild_id=11, now=NOW + timedelta(minutes=5))
        checks["mock-quiet-page"] = (extract.await_count == 2 and not llm.complete_chat.await_count
                                    and not channel.send.await_count)
        llm.complete_chat.return_value = LLMResult('{"match":1}', LLMUsage(
            "watch_page_match", "offline", 50, 5, 55, 0))
        page("The company published its outlook today.\nPrior results")
        await poll_page_watches(actions, guild_id=11, now=NOW + timedelta(minutes=10))
        await poll_page_watches(actions, guild_id=11, now=NOW + timedelta(minutes=15))
        sent = channel.send.await_args
        checks["mock-page-once"] = bool(sent and "published its outlook" in sent.args[0] and url in sent.args[0]
                                        and channel.send.await_count == llm.complete_chat.await_count == 1)
        await agent.close()
        return checks


def compare_runs(before: dict, after: dict) -> tuple[dict[str, tuple[float, float]], list[str]]:
    """Compare the same delay samples, never an average across unrelated scenarios."""
    failures = []
    if before["replay"] != after["replay"]:
        failures.append("replayed answers, tool checks or grades changed")

    def scripted(run: dict) -> dict:
        if "delivery" in run:  # The previous format recorded only the chart probe.
            return {"mock-ytd-1": run["delivery"]}
        return run.get("scripted", {})

    current_scripts = scripted(after)
    for case in sorted(scripted(before).keys() | current_scripts.keys()):
        if current_scripts.get(case, {}).get("status") != "pass":
            failures.append(f"{case}: scripted check failed or disappeared")

    def samples(run: dict) -> dict[str, dict[int, dict]]:
        groups: dict[str, dict[int, dict]] = {}
        for row in run["timed"]:
            group = groups.setdefault(row["case"], {})
            if row["sample"] in group or not row["passed"]:
                failures.append(f"{row['case']}: duplicate or failing sample {row['sample']}")
            group[row["sample"]] = row
        return groups

    old, new = samples(before), samples(after)
    if not old:
        failures.append("no baseline timings")
    medians = {}
    for case, baseline in old.items():
        current = new.get(case, {})
        if len(baseline) < 3 or baseline.keys() != current.keys():
            failures.append(f"{case}: need at least three matching samples")
            continue
        for index, prior in baseline.items():
            row = current[index]
            if row["answer"] != prior["answer"] or row["model_calls"] > prior["model_calls"]:
                failures.append(f"{case}: changed result or more model calls on sample {index}")
        start = median(r["elapsed_ms"] for r in baseline.values())
        end = median(r["elapsed_ms"] for r in current.values())
        medians[case] = start, end
        if end > max(start * 1.15, start + 250):
            failures.append(f"{case}: slower median")
    return medians, failures
