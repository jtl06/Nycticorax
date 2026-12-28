from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
import time
from typing import Protocol

from nycti.chat.evidence import tool_provenance
from nycti.chat.tool_io import Evidence, RequestScope, ToolExecutionResult, ToolOutcome, ToolStatus
from nycti.chat.tools.registry import Schedule, get_tool_spec, tool_schedule
from nycti.llm.tool_calls import LLMToolCall
from nycti.timing import elapsed_ms


class ToolExecutorLike(Protocol):
    def available_tool_names(self, scope: RequestScope) -> frozenset[str]: ...

    async def execute(
        self, *, tool_name: str, arguments: str, scope: RequestScope,
    ) -> ToolExecutionResult: ...


class ToolBatchTimeout(TimeoutError):
    """The work window expired. Completed calls, including committed writes, are still authoritative."""

    def __init__(self, completed: list[ToolOutcome]) -> None:
        super().__init__("Tool batch timed out")
        self.completed = completed


class ToolRunner:
    def __init__(self, executor: ToolExecutorLike) -> None:
        self.executor = executor

    def available_tool_names(self, scope: RequestScope) -> frozenset[str]:
        return self.executor.available_tool_names(scope)

    async def run(
        self, tool_calls: Sequence[LLMToolCall], *, scope: RequestScope, timeout_seconds: float | None = None,
    ) -> list[ToolOutcome]:
        """Run independent reads concurrently, then admit dependent work only after successful saves."""
        results: list[ToolOutcome | None] = [None] * len(tool_calls)
        groups: dict[Schedule, list[int]] = {schedule: [] for schedule in Schedule}
        for index, call in enumerate(tool_calls):
            groups[tool_schedule(call.name)].append(index)

        async def execute(index: int) -> None:
            results[index] = await self._run_one(tool_calls[index], scope)

        async def save(index: int) -> bool:
            prior, started = scope.writes.latest, time.perf_counter()
            try:
                await execute(index)
            finally:
                # A deadline or exception during session cleanup cannot undo a confirmed commit.
                saved = scope.writes.latest
                if saved is not None and saved is not prior:
                    results[index] = ToolOutcome(tool_calls[index], saved, elapsed_ms(started))
            outcome = results[index]
            return outcome is not None and outcome.result.status == ToolStatus.OK

        def skip(index: int) -> None:
            results[index] = ToolOutcome(tool_calls[index], ToolExecutionResult(
                "Skipped because a required settings change was not confirmed. Do not use the old values.",
                ToolStatus.ERROR,
            ))

        try:
            async with asyncio.timeout(timeout_seconds):
                async with asyncio.TaskGroup() as group:
                    for i in groups[Schedule.INDEPENDENT]:
                        group.create_task(execute(i))
                    ready = not scope.writes.uncertain
                    for i in groups[Schedule.SETTINGS]:
                        if scope.writes.uncertain:
                            skip(i)
                        elif not await save(i):
                            ready = False
                    for i in groups[Schedule.AFTER_SETTINGS]:
                        if ready:
                            group.create_task(execute(i))
                        else:
                            skip(i)
        except TimeoutError as exc:
            raise ToolBatchTimeout([result for result in results if result is not None]) from exc
        return [result for result in results if result is not None]

    async def _run_one(self, tool_call: LLMToolCall, scope: RequestScope) -> ToolOutcome:
        started_at = time.perf_counter()
        try:
            execution = await self.executor.execute(
                tool_name=tool_call.name,
                arguments=tool_call.arguments,
                scope=scope,
            )
        except Exception as exc:
            # Exceptions may carry credentials or provider response bodies.
            execution = ToolExecutionResult(
                f"{tool_call.name} failed: {type(exc).__name__}.", ToolStatus.ERROR, retryable=True,
            )

        spec = get_tool_spec(tool_call.name)
        content = execution.content.strip()
        if execution.input_rejected:
            content += "\nNothing ran. Correct the arguments using the supplied context if possible."
        elif execution.status != ToolStatus.OK and spec is not None:
            content = f"{content}\nNext step: {spec.fallback}".strip()
        policy = spec.evidence if spec else Evidence.PRIVATE
        provenance = tool_provenance(policy, content, execution.provenance)
        if content != execution.content or provenance != execution.provenance:
            execution = replace(execution, content=content, provenance=provenance)
        return ToolOutcome(tool_call, execution, elapsed_ms(started_at), policy)
