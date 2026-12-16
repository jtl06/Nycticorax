from __future__ import annotations

import asyncio
from typing import Any, Protocol


class LLMTransport(Protocol):
    """Send one already-built request; the endpoint owns timing, parsing and attempt records."""

    async def create(
        self, *, client: Any, request: dict[str, object], responses: bool,
        timeout_seconds: float | None, max_retries: int | None,
    ) -> Any: ...


class OpenAISDKTransport:
    """Apply per-request client options without exposing SDK cloning to callers."""

    async def create(
        self, *, client: Any, request: dict[str, object], responses: bool,
        timeout_seconds: float | None, max_retries: int | None,
    ) -> Any:
        options = {key: value for key, value in (("timeout", timeout_seconds), ("max_retries", max_retries))
                   if value is not None}
        if options and hasattr(client, "with_options"):
            client = client.with_options(**options)
        # SDK timeouts bound socket phases, not total attempt wall time.
        async with asyncio.timeout(timeout_seconds):
            endpoint = client.responses if responses else client.chat.completions
            return await endpoint.create(**request)
