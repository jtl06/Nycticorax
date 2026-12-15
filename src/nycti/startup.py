from __future__ import annotations

try:
    import discord
except ModuleNotFoundError:  # pragma: no cover - test environments may not install discord.py
    discord = None  # type: ignore[assignment]

MAX_DISCORD_START_RETRIES = 6
DISCORD_START_BACKOFF_BASE_SECONDS = 15
DISCORD_START_BACKOFF_MAX_SECONDS = 300
RETRYABLE_START_MARKERS = ("cloudflare", "1015", "rate limited", "temporarily from accessing")


def is_retryable_discord_start_error(exc: Exception) -> bool:
    is_discord_http_error = discord is not None and isinstance(exc, discord.HTTPException)
    if not is_discord_http_error and not hasattr(exc, "status"):
        return False
    message = str(exc).lower()
    return getattr(exc, "status", None) == 429 or any(marker in message for marker in RETRYABLE_START_MARKERS)


def compute_discord_start_backoff_seconds(attempt: int) -> int:
    delay = DISCORD_START_BACKOFF_BASE_SECONDS * 2 ** (max(attempt, 1) - 1)
    return min(delay, DISCORD_START_BACKOFF_MAX_SECONDS)
