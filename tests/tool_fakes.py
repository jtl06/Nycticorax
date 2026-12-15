"""Offline tool wiring. Each test supplies just the collaborators it exercises."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

from nycti.chat.tools.executor import ChatToolExecutor


def offline_executor(**overrides) -> ChatToolExecutor:
    dependencies = {name: SimpleNamespace() for name in (
        "database", "llm_client", "market_data_client", "tavily_client", "memory_service",
        "channel_alias_service", "reminder_service", "bot",
    )}
    dependencies["settings"] = SimpleNamespace(channel_context_limit=12, openai_memory_model="cheap-model")
    executor = ChatToolExecutor(**(dependencies | overrides))
    executor.market_page_client = SimpleNamespace(get=AsyncMock(side_effect=ValueError("offline fixture")))
    return executor
