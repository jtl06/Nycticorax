from __future__ import annotations


EFFICIENCY_FEATURES = frozenset(
    {
        "ambient_addressedness",
        "extended_context_summary",
        "deep_research_plan",
        "deep_research_reduce",
        "memory_consolidate",
        "memory_extract",
        "procedure_extract",
        "youtube_transcript_summary",
    }
)
REASONING_MODEL_PREFIXES = ("gpt-5", "o1", "o3", "o4")


def reasoning_effort_for_feature(
    *,
    feature: str,
    foreground_effort: str,
    efficiency_effort: str,
    override: str | None = None,
) -> str:
    if override:
        return override
    if feature in EFFICIENCY_FEATURES and efficiency_effort:
        return efficiency_effort
    return foreground_effort


def is_reasoning_model(model: str) -> bool:
    normalized = model.rsplit("/", 1)[-1].strip().casefold()
    return (
        normalized.startswith(REASONING_MODEL_PREFIXES)
        or normalized in ("gpt-6.1-terra", "gpt-6.1-sol")
        or normalized.startswith(("gpt-6.1-terra-", "gpt-6.1-sol-"))
    )


def reasoning_effort_for_model(*, model: str, effort: str) -> str:
    return effort if is_reasoning_model(model) else ""
