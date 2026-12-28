from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
import logging
import time
from typing import TYPE_CHECKING

from nycti.discord.rate_limits import (
    DISCORD_OUTBOUND_CIRCUIT_BREAKER,
    DiscordRateLimitCircuitBreaker,
)
from nycti.progress import ResponseProgressPhase

if TYPE_CHECKING:
    import discord


LOGGER = logging.getLogger(__name__)
DEFAULT_PROGRESS_DELAY_SECONDS = 2.0
DEFAULT_PROGRESS_DEBOUNCE_SECONDS = 0.8
DEFAULT_DISCORD_OPERATION_TIMEOUT_SECONDS = 5.0
SLOW_PROGRESS_SECONDS = 15
TYPING_HEARTBEAT_SECONDS = 8.0
_MAX_TOOL_SUMMARY_CHARS = 48


_PHASE_ACTIVITY = {
    ResponseProgressPhase.CONTEXT: ("fatfrognote", "Reading context"),
    ResponseProgressPhase.MODEL: ("fatfroghmm", "Thinking"),
    ResponseProgressPhase.TOOLS: ("fatfrognote", "Checking sources"),
    ResponseProgressPhase.COMPOSING: ("fatfrogyap", "Writing reply"),
    ResponseProgressPhase.DELIVERING: ("fatfrognod", "Preparing reply"),
}
_TOOL_ACTIVITY = {
    "web": "Searching the web", "quote": "Checking prices", "market_report": "Checking prices",
    "earnings_card": "Checking earnings", "market_watch": "Preparing confirmation",
    "price_hist": "Checking price history", "deep_research": "Researching",
    "url_extract": "Reading pages",
    "channel_ctx": "Reading chat", "img_search": "Looking for images", "calc": "Calculating",
}


def render_response_progress(
    phase: ResponseProgressPhase,
    *,
    tool_names: Sequence[str] = (),
    reviewing_results: bool = False,
    elapsed_seconds: int = 0,
    emojis: dict[str, str] | None = None,
    symbol_count: int = 0,
) -> str:
    alias, label = _PHASE_ACTIVITY[phase]
    if phase == ResponseProgressPhase.MODEL and reviewing_results:
        alias, label = "fatfrognod", "Reviewing results"
    if phase == ResponseProgressPhase.TOOLS and tool_names:
        label = _format_tool_summary(tool_names)
        if symbol_count > 1 and label == "Checking prices":
            label = f"Checking {symbol_count} prices"
    emoji = (emojis or {}).get(alias)
    details = [f"{emoji} {label}" if emoji else label]
    if elapsed_seconds >= 2:
        details.append(f"{elapsed_seconds}s")
    if elapsed_seconds >= SLOW_PROGRESS_SECONDS:
        details.append("/cancel")
    return " · ".join(details)


def _format_tool_summary(tool_names: Sequence[str]) -> str:
    counts = Counter(_TOOL_ACTIVITY.get(name, "Checking sources") for name in tool_names)
    parts = [f"{name} x{count}" if count > 1 else name for name, count in counts.items()]
    summary = ", ".join(parts)
    if len(summary) <= _MAX_TOOL_SUMMARY_CHARS:
        return summary
    return f"Checking sources ({len(tool_names)} tool calls)"


class DiscordResponseProgress:
    """Own one delayed, editable Discord progress message for a response."""

    def __init__(
        self,
        source_message: discord.Message,
        *,
        delay_seconds: float = DEFAULT_PROGRESS_DELAY_SECONDS,
        debounce_seconds: float = DEFAULT_PROGRESS_DEBOUNCE_SECONDS,
        operation_timeout_seconds: float = DEFAULT_DISCORD_OPERATION_TIMEOUT_SECONDS,
        circuit_breaker: DiscordRateLimitCircuitBreaker = DISCORD_OUTBOUND_CIRCUIT_BREAKER,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        emojis: dict[str, str] | None = None,
        on_publish: Callable[[int], None] | None = None,
    ) -> None:
        self._on_publish = on_publish
        self._emojis = emojis
        self._source_message = source_message
        self._delay_seconds = max(delay_seconds, 0.0)
        self._debounce_seconds = max(debounce_seconds, 0.0)
        self._operation_timeout_seconds = max(operation_timeout_seconds, 0.001)
        self._circuit_breaker = circuit_breaker
        self._sleep = sleep
        self._started_at = time.monotonic()
        self._phase = ResponseProgressPhase.CONTEXT
        self._tool_names: tuple[str, ...] = ()
        self._symbol_count = 0
        self._has_run_tools = False
        self._updated = asyncio.Event()
        self._stopped = asyncio.Event()
        self._task: asyncio.Task[discord.Message | None] | None = None
        self._message: discord.Message | None = None
        self._cleanup_task: asyncio.Task[None] | None = None
        self._resolved = False

    @property
    def phase(self) -> ResponseProgressPhase:
        return self._phase

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> DiscordResponseProgress:
        if self._task is None:
            self._task = asyncio.create_task(self._run())
        return self

    async def advance(
        self,
        phase: ResponseProgressPhase,
        *,
        tool_names: Sequence[str] = (),
        symbol_count: int = 0,
    ) -> None:
        """Queue an activity update without performing Discord I/O."""
        if self._stopped.is_set():
            return
        normalized_tool_names = tuple(str(name) for name in tool_names if str(name))
        if phase == self._phase and normalized_tool_names == self._tool_names and symbol_count == self._symbol_count:
            return
        self._symbol_count = symbol_count
        self._phase = phase
        self._tool_names = normalized_tool_names if phase == ResponseProgressPhase.TOOLS else ()
        if phase == ResponseProgressPhase.TOOLS:
            self._has_run_tools = True
        self._updated.set()

    async def claim(self) -> discord.Message | None:
        """Stop progress edits and return the message for final-answer replacement."""
        return await self._stop_worker()

    def mark_resolved(self) -> None:
        """Skip cleanup after the bar was replaced or successfully removed."""
        self._resolved = True

    async def discard(self) -> None:
        """Stop and remove an unclaimed progress message, if one was posted."""
        if self._resolved:
            return
        message = await self._stop_worker()
        if message is None:
            return
        if self._circuit_breaker.is_open:
            self._schedule_deferred_cleanup(message)
            return
        try:
            await asyncio.wait_for(
                message.delete(),
                timeout=self._operation_timeout_seconds,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._circuit_breaker.record_exception(exc):
                self._schedule_deferred_cleanup(message)
            LOGGER.debug("Discord progress deletion failed; continuing.", exc_info=True)

    async def wait_for_deferred_cleanup(self) -> None:
        """Wait for a scheduled stale-progress cleanup, primarily during shutdown/tests."""
        task = self._cleanup_task
        if task is not None:
            await asyncio.shield(task)

    def _schedule_deferred_cleanup(self, message: discord.Message) -> None:
        task = self._cleanup_task
        if task is not None and not task.done():
            return
        self._cleanup_task = asyncio.create_task(self._delete_after_cooldown(message))

    async def _delete_after_cooldown(self, message: discord.Message) -> None:
        while not self._resolved:
            remaining_seconds = self._circuit_breaker.remaining_seconds
            if remaining_seconds > 0:
                await self._sleep(remaining_seconds)
                continue
            try:
                await asyncio.wait_for(
                    message.delete(),
                    timeout=self._operation_timeout_seconds,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._circuit_breaker.record_exception(exc):
                    continue
                LOGGER.debug(
                    "Deferred Discord progress deletion failed; leaving the stale bar in place.",
                    exc_info=True,
                )
                return
            self._resolved = True
            return

    async def _stop_worker(self) -> discord.Message | None:
        self._stopped.set()
        self._updated.set()
        task = self._task
        if task is None or (task.done() and task.cancelled()):
            return self._message
        try:
            return task.result() if task.done() else await asyncio.shield(task)
        except asyncio.CancelledError:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            raise
        except Exception:
            LOGGER.debug("Discord progress worker failed; continuing.", exc_info=True)
            return self._message

    async def _run(self) -> discord.Message | None:
        if await self._stops_within(self._delay_seconds) or self._circuit_breaker.is_open:
            return None

        rendered = self._render()
        try:
            message = await asyncio.wait_for(
                self._source_message.reply(rendered, mention_author=False),
                timeout=self._operation_timeout_seconds,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._circuit_breaker.record_exception(exc)
            LOGGER.debug("Discord progress message failed; continuing without it.", exc_info=True)
            return None

        self._message = message
        if self._on_publish and getattr(message, "id", None):
            self._on_publish(message.id)
        last_rendered = rendered
        last_edit_at = time.monotonic()
        while not self._stopped.is_set():
            until_slow = SLOW_PROGRESS_SECONDS - (time.monotonic() - self._started_at)
            if until_slow > 0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._updated.wait(), until_slow)
            else:
                await self._updated.wait()
            self._updated.clear()
            if self._stopped.is_set() or self._circuit_breaker.is_open:
                break
            remaining = self._debounce_seconds - (time.monotonic() - last_edit_at)
            if remaining > 0 and await self._stops_within(remaining):
                break
            rendered = self._render()
            if rendered == last_rendered:
                continue
            try:
                await asyncio.wait_for(
                    message.edit(content=rendered),
                    timeout=self._operation_timeout_seconds,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._circuit_breaker.record_exception(exc):
                    break
                LOGGER.debug("Discord progress edit failed; continuing.", exc_info=True)
                continue
            last_rendered = rendered
            last_edit_at = time.monotonic()
        return message

    def _render(self) -> str:
        return render_response_progress(
            self._phase,
            tool_names=self._tool_names,
            reviewing_results=self._has_run_tools,
            emojis=self._emojis,
            symbol_count=self._symbol_count,
            elapsed_seconds=int(time.monotonic() - self._started_at),
        )

    async def _stops_within(self, timeout_seconds: float) -> bool:
        if self._stopped.is_set():
            return True
        try:
            await asyncio.wait_for(self._stopped.wait(), timeout=timeout_seconds)
        except TimeoutError:
            return False
        return True


async def _try_send_typing_once(channel: object) -> None:
    if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
        return
    try:
        trigger_typing = getattr(channel, "trigger_typing", None)
        if trigger_typing is not None:
            await trigger_typing()
        elif (typing := getattr(channel, "typing", None)) is not None:
            async with typing():
                pass
    except Exception as exc:
        DISCORD_OUTBOUND_CIRCUIT_BREAKER.record_exception(exc)
        LOGGER.debug("Discord typing indicator failed; continuing without it.", exc_info=True)


async def _send_typing_while_pending(channel: object, done: asyncio.Event, *, send_initial: bool = True) -> None:
    if send_initial:
        await _try_send_typing_once(channel)
    while not done.is_set():
        try:
            await asyncio.wait_for(done.wait(), timeout=TYPING_HEARTBEAT_SECONDS)
        except asyncio.TimeoutError:
            await _try_send_typing_once(channel)
