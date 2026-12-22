"""The explicit inventory. Capabilities own schemas, handlers and admission policy."""
from collections.abc import Collection

from nycti.chat.tools import content, earnings, handlers, market, memory, research, stock_workflows
from nycti.chat.tools.schemas import Evidence, Schedule, ToolSpec

TOOL_SPECS: dict[str, ToolSpec] = {}
for group in (stock_workflows, earnings, market, research, memory, content, handlers):
    for spec in group.TOOLS:
        if spec.name in TOOL_SPECS:
            raise ValueError(f"Duplicate tool: {spec.name}")
        TOOL_SPECS[spec.name] = spec


PUBLIC_SOURCE_TOOL_NAMES = frozenset(s.name for s in TOOL_SPECS.values() if s.evidence is Evidence.PUBLIC)


def get_tool_spec(name: str) -> ToolSpec | None:
    return TOOL_SPECS.get(name)


def tool_schedule(name: str) -> Schedule:
    spec = get_tool_spec(name)
    return spec.schedule if spec is not None else Schedule.INDEPENDENT


def build_chat_tools(enabled_names: Collection[str] | None = None) -> list[dict[str, object]]:
    """Keep the provider's cache prefix stable; relevance hints belong to the user turn."""
    return [
        TOOL_SPECS[name].openai_schema() for name in sorted(TOOL_SPECS)
        if enabled_names is None or name in enabled_names
    ]
