"""Synthetic input for model evaluation, separate from a live caller's Discord request."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import TYPE_CHECKING

from nycti.chat.contracts import EvidenceMode
from nycti.chat.tool_io import IsolatedUserData, RequestScope

if TYPE_CHECKING:
    from nycti.chat.context import PreparedChatContext
    from nycti.chat.tool_runner import ToolRunner

BENCHMARK_USER_ID = 9_000_000_001
BENCHMARK_USER_NAME = "benchmark"


def benchmark_actor_id(name: str) -> int:
    if name.casefold() == "benchmark":
        return BENCHMARK_USER_ID
    return 900000000000000000 + int(hashlib.sha256(name.casefold().encode()).hexdigest()[:8], 16)


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class ReplayRequest:
    """Only synthetic data travels through this input, even from a live Discord command."""

    prompt: str
    prepared: PreparedChatContext
    actor: str = BENCHMARK_USER_NAME
    lines: tuple[str, ...] = ()
    caller_history: tuple[str, ...] = ()
    image_attachment_urls: tuple[str, ...] = ()
    image_context_lines: tuple[str, ...] = ()
    tools: ToolRunner | None = None
    evidence_mode: EvidenceMode = EvidenceMode.CITED
    request_started_at: float | None = None

    def scope(self) -> RequestScope:
        return RequestScope(
            user_id=benchmark_actor_id(self.actor),
            isolated=IsolatedUserData(self.prepared.market_watchlist_symbols),
        )
