from __future__ import annotations

import json
from typing import Mapping


def argument_field_names(arguments: str) -> tuple[str, ...]:
    """Return bounded argument keys without retaining any argument values."""

    try:
        payload = json.loads(arguments)
    except (TypeError, ValueError):
        return ()
    if not isinstance(payload, dict):
        return ()
    return tuple(sorted(str(key)[:64] for key in payload)[:12])


def execution_recipe_from_steps(raw_steps: object) -> tuple[str, ...]:
    """Build a value-free tool recipe from serialized agent step telemetry."""

    from nycti.agent_trace import diagnostic_steps

    batches: dict[int, list[str]] = {}
    for raw in diagnostic_steps(raw_steps):
        if not raw.get("tool_name") or str(raw.get("status", "")).casefold() != "ok":
            continue
        details = raw.get("details")
        details = details if isinstance(details, Mapping) else {}
        try:
            batch_index = int(details.get("batch_index"))
        except (TypeError, ValueError):
            batch_index = 0
        if batch_index <= 0:
            batch_index = len(batches) + 1
        raw_fields = details.get("argument_fields")
        fields = tuple(str(field)[:64] for field in raw_fields[:12]) if isinstance(raw_fields, list) else ()
        tool = str(raw["tool_name"])[:64]
        rendered = f"{tool}({', '.join(fields)})" if fields else tool
        if rendered not in batches.setdefault(batch_index, []):
            batches[batch_index].append(rendered)
    return tuple(f"batch {index}: {' + '.join(tools)}" for index, tools in sorted(batches.items()) if tools)[:8]
