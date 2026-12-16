from __future__ import annotations

import asyncio
from types import SimpleNamespace
import unittest

from nycti.chat.run_state import RequestScope, ToolExecutionResult, ToolStatus
from nycti.chat.tool_runner import ToolBatchTimeout, ToolRunner
from tool_fakes import tool_call as _call


def _runner(execute) -> ToolRunner:
    return ToolRunner(SimpleNamespace(execute=execute))


def _returning(result: ToolExecutionResult) -> ToolRunner:
    async def execute(**_kwargs):
        return result

    return _runner(execute)


class ToolRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_execution_preserves_partial_success(self) -> None:
        async def execute(*, tool_name: str, **_kwargs):
            await asyncio.sleep(0)
            if tool_name == "quote":
                raise RuntimeError("provider down")
            return ToolExecutionResult("Useful result.", ToolStatus.OK, metrics={"web_search_ms": 1})

        outcomes = await _runner(execute).run([_call("ok", "web"), _call("bad", "quote")], scope=RequestScope(user_id=1))

        self.assertEqual([ToolStatus.OK, ToolStatus.ERROR], [outcome.result.status for outcome in outcomes])
        self.assertIn("RuntimeError", outcomes[1].result.content)

    async def test_tool_outcome_carries_latency_metrics_and_provenance(self) -> None:
        runner = _returning(ToolExecutionResult(
            "Official result: https://investor.example.com/results", ToolStatus.OK,
            metrics={"web_search_ms": 3}, provenance=("https://investor.example.com/results",),
        ))

        outcomes = await runner.run([_call("one", "web", '{"query":"earnings"}')], scope=RequestScope(user_id=1))

        self.assertGreaterEqual(outcomes[0].latency_ms, 0)
        self.assertEqual(("https://investor.example.com/results",), outcomes[0].result.provenance)
        self.assertEqual({"web_search_ms": 3}, outcomes[0].result.metrics)

    async def test_empty_extract_uses_registry_fallback_guidance(self) -> None:
        runner = _returning(ToolExecutionResult(
            "No extractable content found for: https://example.com/guessed", ToolStatus.EMPTY,
        ))

        outcomes = await runner.run(
            [_call("one", "url_extract", '{"url":"https://example.com/guessed"}')], scope=RequestScope(user_id=1),
        )

        self.assertEqual(ToolStatus.EMPTY, outcomes[0].result.status)
        self.assertIn("use web search to locate the exact source URL", outcomes[0].result.content)

    async def test_reads_overlap_edits_but_reports_wait_for_committed_basket(self):
        reading, committed = asyncio.Event(), asyncio.Event()
        owner = RequestScope(user_id=9, guild_id=1)
        calls = [_call("report", "market_report"), _call("edit", "watchlist"), _call("read", "web")]

        async def execute(*, tool_name, scope, **_):
            self.assertIs(scope, owner)
            if tool_name == "watchlist":
                await reading.wait()
                committed.set()
            elif tool_name == "web":
                reading.set()
                await committed.wait()
            elif not committed.is_set():
                self.fail("report saw old basket")
            return ToolExecutionResult(tool_name, ToolStatus.OK)

        results = await _runner(execute).run(calls, scope=owner, timeout_seconds=1)
        self.assertEqual([r.call.id for r in results], ["report", "edit", "read"])
        self.assertTrue(all(r.result.status == ToolStatus.OK for r in results))

    async def test_timeout_preserves_committed_edit_and_drains_slow_sibling(self):
        stopped = asyncio.Event()

        async def execute(*, tool_name, **_):
            if tool_name == "watchlist":
                return ToolExecutionResult("Updated", ToolStatus.OK, direct_reply="Saved")
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        calls = [_call("slow", "market_report"), _call("done", "watchlist")]
        with self.assertRaises(ToolBatchTimeout) as error:
            await _runner(execute).run(calls, scope=RequestScope(user_id=9), timeout_seconds=0.05)
        self.assertEqual([(o.call.id, o.result.direct_reply) for o in error.exception.completed], [("done", "Saved")])
        self.assertTrue(stopped.is_set())

    async def test_confirmed_receipt_wins_over_session_cleanup_error(self):
        receipt = ToolExecutionResult("Saved", ToolStatus.OK, direct_reply="Saved")

        async def execute(*, tool_name, scope, **_):
            if tool_name == "watchlist":
                scope.writes.latest = receipt
                raise RuntimeError("session cleanup")
            return ToolExecutionResult("Current basket", ToolStatus.OK)

        outcomes = await _runner(execute).run(
            [_call("save", "watchlist"), _call("report", "market_report")], scope=RequestScope(user_id=1),
        )
        self.assertIs(outcomes[0].result, receipt)
        self.assertEqual(outcomes[1].result.content, "Current basket")

    async def test_deadline_during_session_close_preserves_confirmed_save(self):
        scope = RequestScope(user_id=1)
        receipt = ToolExecutionResult("Saved", ToolStatus.OK, direct_reply="Saved")

        async def execute(**kwargs):
            scope.writes.latest = receipt
            await asyncio.Future()

        with self.assertRaises(ToolBatchTimeout) as error:
            await _runner(execute).run([_call("save", "watchlist")], scope=scope, timeout_seconds=0.05)
        self.assertIs(error.exception.completed[0].result, receipt)

    async def test_caller_cancellation_is_not_a_timeout_and_drains_all_children(self):
        started = asyncio.Event()
        active = set()

        async def execute(*, tool_name, **_):
            active.add(tool_name)
            if len(active) == 2:
                started.set()
            try:
                await asyncio.Future()
            finally:
                active.remove(tool_name)

        task = asyncio.create_task(_runner(execute).run(
            [_call("a", "quote"), _call("b", "web")], scope=RequestScope(user_id=7), timeout_seconds=5,
        ))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(active)


if __name__ == "__main__":
    unittest.main()
