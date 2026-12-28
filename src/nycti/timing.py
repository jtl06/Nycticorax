"""Timing vocabulary: one declarative table for context profiling and additive request phases."""
from __future__ import annotations

import time
from typing import Mapping

CONTEXT_PROFILE_TIMING_PARTS = tuple(f"ctx_{name}_ms" for name in (
    "discord recent reply links anchor msg_format member_write prepare tz mem_flag profile snapshot "
    "watchlist chan_alias member_alias member_ids procedure skills related_auth embed mem_query related_mem "
    "prepare_format prompt"
).split())

# Reply-phase claims are granted in this order from the budget left after context and send.
_REPLY_PHASE_SOURCES = (
    ("timing_model_ms", "chat_llm_ms"), ("timing_tools_ms", "tool_execution_wall_ms"),
    ("timing_memory_ms", "memory_retrieval_ms"), ("timing_vision_ms", "vision_wait_ms"),
    ("timing_db_ms", "chat_commit_ms"),
)
ADDITIVE_TIMING_PARTS = (
    "timing_total_ms", "timing_model_ms", "timing_tools_ms", "timing_memory_ms", "timing_context_ms",
    "timing_send_ms", "timing_vision_ms", "timing_db_ms", "timing_other_ms",
)


def elapsed_ms(started_at: float) -> int:
    return round(max(time.perf_counter() - started_at, 0.0) * 1000)


def build_additive_timing_metrics(metrics: Mapping[str, int | str]) -> dict[str, int]:
    """Partition one request's wall time into non-overlapping phases."""
    def claim(key: str, budget: int | None = None) -> int:
        value = metrics.get(key, 0)
        value = max(value, 0) if isinstance(value, int) else 0
        return value if budget is None else min(value, budget)

    total = claim("end_to_end_ms")
    if total <= 0:
        return {}
    context = claim("context_fetch_ms", total)
    send = claim("reply_send_ms", total - context)
    phases = {"timing_total_ms": total}
    remaining = total - context - send
    for part, source in _REPLY_PHASE_SOURCES:
        phases[part] = claim(source, remaining)
        remaining -= phases[part]
    return {**phases, "timing_context_ms": context, "timing_send_ms": send, "timing_other_ms": remaining}
