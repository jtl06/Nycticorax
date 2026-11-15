import json
import unittest

from nycti.agent_trace import AgentTrace
from nycti.chat.evidence import build_evidence_ledger
from nycti.chat.evidence_enforcement import append_evidence_guidance
from nycti.chat.loop_messages import append_tool_outcomes
from nycti.chat.run_state import AgentRun, ToolOutcome, ToolStatus
from nycti.llm.responses_adapter import RESPONSES_OUTPUT_ITEMS_KEY, build_responses_request


def outcome(call_id, content, **kwargs):
    return ToolOutcome(call_id=call_id, tool_name="web", arguments=json.dumps({"query": call_id}),
                       status=ToolStatus.OK, content=content, **kwargs)


class EvidenceCompactionTests(unittest.TestCase):
    def test_repeated_blocks_compact_but_changed_prices_failures_and_raw_facts_survive(self):
        run = AgentRun(messages=[])
        metrics = {}
        repeated = "A source block with dated background facts. " * 20
        first = outcome("first", repeated + "\n\nNVDA 100 USD at close, November 13",
                        provenance=("https://example.com/first",))
        second = outcome("second", repeated + "\n\nNVDA 102 USD overnight vs close 100",
                         provenance=("https://example.com/second",))
        trace = AgentTrace(enabled=False)
        append_tool_outcomes(run, [first, second], metrics=metrics, trace=trace)
        self.assertEqual(first.content, run.messages[0]["content"])
        self.assertNotIn(repeated, run.messages[1]["content"])
        self.assertIn("see tool call first", run.messages[1]["content"])
        self.assertIn("NVDA 102 USD overnight vs close 100", run.messages[1]["content"])
        self.assertIn(repeated, run.outcomes[1].content)
        self.assertGreater(metrics["tool_evidence_saved_chars"], 500)
        self.assertEqual({"https://example.com/first", "https://example.com/second"},
                         set(build_evidence_ledger(run.outcomes).provenance_urls))
        failed = outcome("failed", repeated)
        failed.status = ToolStatus.ERROR
        append_tool_outcomes(run, [failed], metrics=metrics, trace=trace)
        self.assertEqual(failed.model_content(), run.messages[-1]["content"])

    def test_fenced_results_and_distinct_long_facts_are_never_truncated(self):
        for content in ("```text\n" + "x" * 1000 + "\n```", "distinct fact " * 2000):
            run = AgentRun(messages=[])
            append_tool_outcomes(run, [outcome("a", content)], metrics=None, trace=AgentTrace(enabled=False))
            self.assertEqual(content.strip(), run.messages[0]["content"])

    def test_many_rounds_have_one_guidance_block_and_valid_responses_pairs(self):
        run = AgentRun(messages=[{"role": "user", "content": "Compare all these companies."}])
        shared = "The same dated business overview. " * 80
        for index in range(6):
            call_id = f"call{index}"
            run.messages.append({"role": "assistant", "content": "", RESPONSES_OUTPUT_ITEMS_KEY: [
                {"type": "reasoning", "id": f"r{index}", "encrypted_content": f"opaque{index}"},
                {"type": "function_call", "call_id": call_id, "name": "web", "arguments": "{}"}]})
            append_tool_outcomes(run, [outcome(call_id, shared + f"\n\nUnique observation {index}: USD {100+index}",
                provenance=(f"https://example.com/source/{index}",))],
                metrics=None, trace=AgentTrace(enabled=False))
            append_evidence_guidance(run, metrics=None)
        guidance = [m for m in run.messages if str(m.get("content", "")).startswith("Evidence ledger")]
        self.assertEqual(1, len(guidance))
        self.assertIs(run.messages[-1], run.evidence_guidance_message)
        request = build_responses_request(model="gpt-6.1-terra", messages=run.messages,
            max_tokens=1000, temperature=0.4, reasoning_effort="high", tools=[])
        items = request["input"]
        calls = [i["call_id"] for i in items if i.get("type") == "function_call"]
        outputs = [i["call_id"] for i in items if i.get("type") == "function_call_output"]
        self.assertEqual(calls, outputs)
        self.assertEqual(6, len([i for i in items if i.get("type") == "reasoning"]))
        for index in range(6):
            self.assertIn(f"Unique observation {index}", str(items))
        raw_chars = sum(len(o.content) for o in run.outcomes)
        model_chars = sum(len(str(m["content"])) for m in run.messages if m.get("role") == "tool")
        self.assertLess(model_chars, raw_chars // 3)
