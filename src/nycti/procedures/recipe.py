"""Project a value-free recipe from typed tool steps, independent of debug serialization."""
from __future__ import annotations

from collections.abc import Iterable

from nycti.chat.run_state import AgentStepRecord


def execution_recipe_from_steps(steps: Iterable[AgentStepRecord]) -> tuple[str, ...]:
    """Group eligible, successful steps by model turn, preserving tool order within a batch."""
    batches: dict[int, list[str]] = {}
    for step in steps:
        index = step.details.get("batch_index") or len(batches) + 1
        names = step.details.get("argument_fields", ())
        rendered = f"{step.tool_name}({', '.join(names)})" if names else step.tool_name
        batch = batches.setdefault(index, [])
        if rendered not in batch:
            batch.append(rendered)
    return tuple(f"batch {index}: {' + '.join(tools)}" for index, tools in sorted(batches.items()))[:8]
