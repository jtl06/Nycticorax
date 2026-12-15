from __future__ import annotations

import asyncio
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class TransportTiming:
    request_ms: int = 0


class LLMTransport(Protocol):
    async def create(
        self, *, client: Any, request: dict[str, object], responses: bool,
        timeout_seconds: float | None, max_retries: int | None,
    ) -> Any: ...


class OpenAISDKTransport:
    """Apply per-request client options without exposing SDK cloning to callers."""

    def __init__(self) -> None:
        self._timing: ContextVar[TransportTiming] = ContextVar("nycti_transport_timing", default=TransportTiming())

    def timing(self) -> TransportTiming:
        return self._timing.get()

    async def create(
        self, *, client: Any, request: dict[str, object], responses: bool,
        timeout_seconds: float | None, max_retries: int | None,
    ) -> Any:
        self._timing.set(TransportTiming())
        options = {key: value for key, value in (("timeout", timeout_seconds), ("max_retries", max_retries))
                   if value is not None}
        if options and hasattr(client, "with_options"):
            client = client.with_options(**options)
        started = time.perf_counter()
        try:
            # SDK timeouts bound socket phases, not total attempt wall time.
            async with asyncio.timeout(timeout_seconds):
                endpoint = client.responses if responses else client.chat.completions
                return await endpoint.create(**request)
        finally:
            self._timing.set(TransportTiming(request_ms=max(round((time.perf_counter() - started) * 1000), 0)))


def transport_timing(transport: object) -> TransportTiming:
    getter = getattr(transport, "timing", None)
    value = getter() if callable(getter) else None
    return value if isinstance(value, TransportTiming) else TransportTiming()
