from __future__ import annotations

from typing import TYPE_CHECKING

from nycti.chat.deep_research import DeepResearchConfig, WebResearchService

if TYPE_CHECKING:
    from nycti.config import Settings
    from nycti.llm.client import OpenAIClient
    from nycti.tavily.client import TavilyClient


def build_web_research_service(
    settings: Settings, llm_client: OpenAIClient, tavily_client: TavilyClient,
) -> WebResearchService | None:
    """Build the callable research tool using the cheapest configured planning client."""
    if not getattr(tavily_client, "api_key", None):
        return None
    fallback = llm_client.fallback_client
    return WebResearchService(
        llm_client=fallback if fallback is not None else llm_client,
        tavily_client=tavily_client,
        config=DeepResearchConfig(
            economy_model=fallback.settings.openai_chat_model if fallback is not None
            else settings.openai_memory_model,
        ),
    )
