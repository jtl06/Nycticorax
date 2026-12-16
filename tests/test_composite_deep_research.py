from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from research_fakes import QUESTION, FakeLLM, FakeTavily, make_service, usage
from tool_fakes import ScriptedModel, TelemetrySink, chat_turn, offline_executor, tool_outcome
from nycti.runtime import build_web_research_service
from nycti.chat.evidence import build_evidence_ledger
from nycti.chat.execution_plan import Conversation
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.contracts import EvidenceMode
from nycti.chat.tool_io import RequestScope, ToolStatus
from nycti.chat.tool_runner import ToolRunner
from nycti.market_models import MarketResult
from nycti.llm.tool_calls import LLMToolCall

ALPHA_SOURCE = "https://agency.gov/reports/official-alpha-report"


class CompositeDeepResearchIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def test_builder_prefers_configured_fallback_provider_for_research(self) -> None:
        fallback = SimpleNamespace(settings=SimpleNamespace(openai_chat_model="deepseek-ai/DeepSeek-V4-Pro"))
        primary = SimpleNamespace(fallback_client=fallback)
        settings = SimpleNamespace(openai_memory_model="primary-efficiency-model")
        tavily = SimpleNamespace(api_key="test-key")

        service = build_web_research_service(
            settings,  # type: ignore[arg-type]
            primary,  # type: ignore[arg-type]
            tavily,  # type: ignore[arg-type]
        )

        assert service is not None
        self.assertIs(service.llm_client, fallback)
        self.assertEqual("deepseek-ai/DeepSeek-V4-Pro", service.config.economy_model)

    async def test_provenance_survives_reduction_and_supports_citation_contract(self) -> None:
        tavily = FakeTavily()

        service = make_service(FakeLLM(("official alpha report", "official beta report")), tavily)
        tools = ToolRunner(offline_executor(deep_research_service=service, tavily_client=tavily))
        call = LLMToolCall("research", "deep_research", json.dumps({"question": QUESTION}))
        outcomes = await tools.run([call], scope=RequestScope(user_id=1))
        self.assertEqual([call], [outcome.call for outcome in outcomes])
        ledger = build_evidence_ledger(outcomes)

        observed_urls = {item.url for response in tavily.responses.values() for item in response.results}
        self.assertTrue(ledger.researched)
        self.assertTrue(set(ledger.provenance_urls).issubset(observed_urls))
        cited = ledger.audit_answer(f"The evidence supports the comparison. [{ledger.evidence_ids[0]}]")
        invented = ledger.audit_answer("The evidence supports the comparison: https://invented.example/report")
        self.assertTrue(cited.valid)
        self.assertFalse(invented.valid)
        self.assertEqual(("https://invented.example/report",), invented.unprovenanced_urls)


class CompositeResearchOrchestratorTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_calls_deep_research_then_strong_model_synthesizes(self) -> None:
        evidence_id = build_evidence_ledger([
            tool_outcome("reference", "deep_research", "{}", ToolStatus.OK, "Expected source", provenance=(ALPHA_SOURCE,)),
        ]).evidence_ids[0]
        orchestrator, foreground, economy = _orchestrator([
            ("", [LLMToolCall("research", "deep_research", '{"question":"Compare Alpha and Beta","focus":null}')]),
            (f"The primary evidence supports the comparison. [{evidence_id}]", []),
        ])
        metrics: dict[str, int | str] = {}
        answer = await _run_orchestrator(
            orchestrator, request_text="deep: Compare the latest Alpha and Beta reports with sources.", metrics=metrics,
        )

        self.assertEqual(["deep_research_plan", "deep_research_reduce"], [c["feature"] for c in economy.calls])
        self.assertEqual(1, metrics["agent_deep_research_call_count"])
        self.assertEqual(2, len(foreground.calls))
        self.assertEqual("strong-model", foreground.calls[0]["model"])
        self.assertEqual("chat_reply", foreground.calls[0]["feature"])
        first_tool_names = {tool["function"]["name"] for tool in foreground.calls[0]["tools"]}
        self.assertTrue({"deep_research", "quote", "yt_transcript"} <= first_tool_names)
        self.assertEqual(1, metrics["tool_call_count"])
        self.assertEqual(1, metrics["agent_tool_call_count"])
        self.assertEqual(60, metrics["agent_total_tokens"])
        self.assertIn(evidence_id, answer)
        self.assertIn("Sources:", answer)
        self.assertIn(ALPHA_SOURCE, answer)

    async def test_cancellation_queues_only_completed_model_calls_once(self):
        started = asyncio.Event()

        async def stall(*args, **kwargs):
            started.set()
            await asyncio.Future()

        chat, _, _ = _orchestrator([
            ("", [LLMToolCall("research", "deep_research", '{"question":"Compare Alpha and Beta"}')]),
        ])
        chat.telemetry_writer = sink = TelemetrySink()
        with patch.object(FakeTavily, "search", stall):
            task = asyncio.create_task(_run_orchestrator(chat, request_text="deep: Compare Alpha and Beta."))
            await asyncio.wait_for(started.wait(), timeout=2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        run, = sink.runs
        self.assertEqual("cancelled", run.stop_reason)
        self.assertEqual(["chat_reply", "deep_research_plan"], [u.feature for u in run.usage])
        self.assertEqual(1, run.tool_call_count)

    async def test_deep_research_is_never_forced_before_model_routing(self) -> None:
        orchestrator, foreground, economy = _orchestrator([("Direct answer without research.", [])])

        answer = await _run_orchestrator(
            orchestrator, request_text="Do rigorous research on the latest result with sources.",
        )

        self.assertEqual("Direct answer without research.", answer)
        self.assertEqual([], economy.calls)
        self.assertTrue(foreground.calls[0]["tools"])

    async def test_model_can_combine_deep_research_and_specialized_tools(self) -> None:
        orchestrator, _, _ = _orchestrator([
            ("", [
                LLMToolCall("research", "deep_research", '{"question":"Alpha","focus":null}'),
                LLMToolCall("quote-1", "quote", '{"symbols":["ALPHA"]}'),
            ]),
            (f"Combined answer {ALPHA_SOURCE}", []),
        ])
        metrics: dict[str, int | str] = {}
        quote = MarketResult("Twelve Data market quote for: Alpha (ALPHA)\nLast price: 10.0000")
        with patch("nycti.chat.tools.market.quote_results", return_value=[quote]) as fetch:
            await _run_orchestrator(
                orchestrator, request_text="Research Alpha rigorously and include its live quote.", metrics=metrics,
            )
        fetch.assert_awaited_once()
        self.assertEqual(2, metrics["tool_call_count"])
        self.assertEqual(1, metrics["stock_quote_success_symbol_count"])
        self.assertEqual(1, metrics["deep_research_tool_count"])


def _orchestrator(
    responses: list[tuple[str, list[LLMToolCall]]],
) -> tuple[ChatOrchestrator, ScriptedModel, FakeLLM]:
    turns = [chat_turn(text, *calls) for text, calls in responses]
    for turn in turns:
        turn.usage = usage("chat_reply", "strong-model")
    foreground = ScriptedModel(*turns)
    economy = FakeLLM(("official Alpha report", "independent Beta report"))
    tavily = FakeTavily(failing={"independent Beta report"})
    tools = ToolRunner(offline_executor(
        deep_research_service=make_service(economy, tavily), tavily_client=tavily,
        youtube_client=SimpleNamespace(enabled=True),
    ))
    orchestrator = ChatOrchestrator(
        settings=SimpleNamespace(max_completion_tokens=700, openai_quick_model=None,
                                 openai_deep_model="strong-model", openai_reasoning_effort=None),
        llm_client=foreground, tool_runner=tools,
    )
    return orchestrator, foreground, economy


async def _run_orchestrator(
    orchestrator: ChatOrchestrator, *, request_text: str, metrics: dict[str, int | str] | None = None,
) -> str:
    reply, _ = await orchestrator.run(
        Conversation(
            chat_model="default-model",
            messages=[{"role": "user", "content": request_text}],
            scope=RequestScope(user_id=1),
            request_text=request_text,
            depth_override=None,
            evidence_mode=EvidenceMode.CITED,
        ), metrics=metrics,
    )
    return reply.text


if __name__ == "__main__":
    unittest.main()
