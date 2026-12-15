"""One foreground entry point for Discord, smoke requests and isolated replays."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import time

from nycti.bot_support import BENCHMARK_USER_NAME, benchmark_actor_id
from nycti.chat.context import (
    ChatContextBuilder, PreparedChatContext, build_user_prompt, required_watchlist_symbols_for_request,
)
from nycti.chat.context_session import prepare_chat_context
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.run_state import AgentReply, AnswerProfile, EvidenceMode
from nycti.chat.tool_runner import ToolRunner
from nycti.chat.tools.schemas import GET_CHANNEL_CONTEXT_TOOL_NAME
from nycti.config import Settings
from nycti.db.session import Database
from nycti.formatting import (
    NO_IMAGE_ANALYSIS, append_debug_block, build_multimodal_user_content, format_memory_debug_block,
    format_thinking_block, should_include_images_in_chat_request, strip_think_blocks,
)
from nycti.progress import ResponseProgressReporter
from nycti.prompts import get_system_prompt
from nycti.timing import elapsed_ms
from nycti.usage import record_usage
from nycti.vision import VisionContextService


@dataclass(frozen=True, slots=True, repr=False)
class ReplayContext:
    prepared: PreparedChatContext
    lines: tuple[str, ...] = ()
    tools: ToolRunner | None = None
    actor: str = BENCHMARK_USER_NAME


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class AgentRequest:
    prompt: str
    user_id: int
    user_name: str
    user_global_name: str
    guild_id: int | None = None
    channel_id: int | None = None
    source_message_id: int | None = None
    context_lines: list[str] = field(default_factory=list)
    mentioned_user_ids: list[int] = field(default_factory=list)
    image_attachment_urls: list[str] = field(default_factory=list)
    image_context_lines: list[str] = field(default_factory=list)
    request_started_at: float | None = None
    depth_override: AnswerProfile | str | None = None
    collect_memory_debug: bool = False
    show_think_enabled: bool = False
    include_memories: bool = True
    tool_allowlist: frozenset[str] | None = None
    progress: ResponseProgressReporter | None = None
    replay: ReplayContext | None = None


@dataclass(slots=True, kw_only=True, repr=False)
class Agent:
    settings: Settings
    database: Database
    context_builder: ChatContextBuilder
    vision: VisionContextService
    orchestrator: ChatOrchestrator
    emoji_prompt: Callable[[int, str], str] | None = None

    @property
    def tools(self) -> ToolRunner:
        return self.orchestrator.tool_runner

    async def close(self) -> None:
        writer = self.orchestrator.telemetry_writer
        if writer is not None:
            await writer.close()

    async def respond(self, request: AgentRequest) -> AgentReply:
        started = time.perf_counter()
        if request.replay is not None:
            # Do not allow a replay launched from Discord to inherit live identity or history.
            actor = request.replay.actor
            request = replace(
                request, user_id=benchmark_actor_id(actor), user_name=actor,
                user_global_name=actor, guild_id=None, channel_id=None,
                source_message_id=None, mentioned_user_ids=[], include_memories=False,
                context_lines=list(request.replay.lines),
            )
        model = self.settings.openai_chat_model
        metrics: dict[str, int | str] = {
            "chat_model": model, "active_chat_model": model,
            "memory_model": self.settings.openai_memory_model,
            "vision_model": self.settings.openai_vision_model or "(none)",
            "image_attachment_count": len(request.image_attachment_urls),
        }
        recent = "\n".join(request.context_lines[-self.settings.channel_context_limit:]) or "(no recent context)"
        context, analysis = await self._prepare(request, recent, metrics)
        messages = await self._messages(request, recent, context, analysis, metrics)
        reply, reasoning = await self.orchestrator.run_chat_with_tools(
            chat_model=model, messages=messages, metrics=metrics,
            guild_id=request.guild_id, channel_id=request.channel_id, user_id=request.user_id,
            source_message_id=request.source_message_id,
            request_text=request.prompt, request_context_text=recent,
            market_watchlist_symbols=context.market_watchlist_symbols,
            required_quote_symbols=required_watchlist_symbols_for_request(
                request.prompt, context.market_watchlist_symbols,
            ),
            tool_runner=request.replay.tools if request.replay else None,
            depth_override=request.depth_override, request_started_at=request.request_started_at,
            evidence_mode=EvidenceMode.CITED if request.replay else EvidenceMode.INTERNAL,
            tool_allowlist=request.tool_allowlist, progress=request.progress,
        )
        text = strip_think_blocks(reply.text) or "I didn't get enough signal there. Try asking again with a little more detail."
        if request.show_think_enabled and reasoning:
            if block := format_thinking_block(reasoning):
                text = append_debug_block(text, block, limit=None)
        if request.collect_memory_debug:
            text = append_debug_block(text, self._memory_debug(context), limit=None)
        metrics["reply_generation_ms"] = elapsed_ms(started)
        return replace(reply, text=text)

    def _direct_images(self, request: AgentRequest, analysis: str) -> bool:
        return should_include_images_in_chat_request(
            request.image_attachment_urls, vision_model=self.settings.openai_vision_model,
            vision_context_block=analysis, chat_model=self.settings.openai_chat_model,
        )

    async def _prepare(
        self, request: AgentRequest, recent: str, metrics: dict[str, int | str],
    ) -> tuple[PreparedChatContext, str]:
        analysis = NO_IMAGE_ANALYSIS
        task = None
        if request.image_attachment_urls and self.settings.openai_vision_model and not self._direct_images(request, analysis):
            task = asyncio.create_task(self.vision.build_context(
                prompt=request.prompt, image_attachment_urls=request.image_attachment_urls,
                image_context_lines=request.image_context_lines,
            ))
        try:
            if request.replay:
                context = request.replay.prepared
                metrics.update(benchmark_isolated="yes", memory_retrieval_ms=0, chat_commit_ms=0)
            else:
                context = await prepare_chat_context(
                    self.context_builder, self.database, guild_id=request.guild_id, user_id=request.user_id,
                    prompt=request.prompt, context_text=recent, include_memories=request.include_memories,
                    mentioned_user_ids=request.mentioned_user_ids, now=datetime.now(timezone.utc),
                    timing_metrics=metrics,
                )
        except BaseException:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            raise
        if task is not None:
            wait_started = time.perf_counter()
            result = await task
            metrics["vision_wait_ms"] = elapsed_ms(wait_started)
            analysis = result.text
            if result.elapsed_ms > 0:
                metrics["vision_summary_ms"] = result.elapsed_ms
            if result.usage is not None:
                async with self.database.session() as session:
                    await record_usage(session, usage=result.usage, guild_id=request.guild_id,
                                       channel_id=request.channel_id, user_id=request.user_id)
                    await session.commit()
        return context, analysis

    async def _messages(
        self, request: AgentRequest, recent: str, context: PreparedChatContext,
        analysis: str, metrics: dict[str, int | str],
    ) -> list[dict[str, object]]:
        started = time.perf_counter()
        images = "(no included images)"
        if request.image_attachment_urls:
            images = "\n".join(request.image_context_lines) or "(included image)"
        prompt = build_user_prompt(
            user_name=request.user_name, user_id=request.user_id, user_global_name=request.user_global_name,
            owner_context="" if request.replay else self._owner_context(request.user_id),
            current_datetime_text=context.current_datetime_text, prompt=request.prompt, context_block=recent,
            extended_context_block="" if request.replay else (
                f"(not requested yet; use `{GET_CHANNEL_CONTEXT_TOOL_NAME}` if older Discord context is needed)"
            ),
            image_context_block=images, vision_context_block=analysis,
            personal_profile_block=context.personal_profile_block, memories_block=context.memories_block,
            channel_alias_block=context.channel_alias_block, member_alias_block=context.member_alias_block,
            mentioned_user_memories_block=context.mentioned_user_memories_block,
            memory_snapshot_block=context.memory_snapshot_block, procedure_memory_block=context.procedure_memory_block,
            market_watchlist_block=context.market_watchlist_block,
        )
        metrics.update(
            ctx_prompt_ms=elapsed_ms(started), memory_snapshot_chars=len(context.memory_snapshot_block),
            memory_snapshot_source_count=context.memory_snapshot_source_count,
            procedure_memory_count=len(context.procedure_memory_ids),
            procedure_memory_ids=", ".join(map(str, context.procedure_memory_ids)),
            procedure_memory_chars=len(context.procedure_memory_block),
        )
        content: object = prompt
        if self._direct_images(request, analysis):
            inputs = await self.vision.prepare_image_inputs_for_model(
                model=self.settings.openai_chat_model, image_urls=request.image_attachment_urls,
            )
            content = build_multimodal_user_content(prompt, inputs)
        system = get_system_prompt()
        if self.emoji_prompt and request.guild_id:
            system += self.emoji_prompt(request.guild_id, f"{request.prompt}\n{recent}")
        return [{"role": "system", "content": system}, {"role": "user", "content": content}]

    def _memory_debug(self, context: PreparedChatContext) -> str:
        settings = self.settings
        separate = bool(settings.openai_embedding_api_key)
        return format_memory_debug_block(
            memory_enabled=context.memory_enabled, memory_retrieval_ms=context.memory_retrieval_ms,
            embedding_model=settings.openai_embedding_model,
            embedding_api_key_mode="separate-configured" if separate else "inherits-openai-api-key",
            embedding_base_url_mode=(
                "separate-configured" if settings.openai_embedding_base_url
                else "openai-default" if separate or not settings.openai_base_url else "shared-openai-base-url"
            ),
            memories=context.retrieved_memories,
        )

    def _owner_context(self, user_id: int) -> str:
        owner_id = self.settings.discord_admin_user_id
        if owner_id is None:
            return "No owner/admin user ID is configured."
        if user_id == owner_id:
            return f"Current user is the configured bot owner/admin (Discord user ID {owner_id})."
        return f"Configured bot owner/admin Discord user ID: {owner_id}. Current user is not the owner/admin."
