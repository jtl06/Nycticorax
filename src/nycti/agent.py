"""One foreground entry point for Discord, smoke requests and isolated replays."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import time

from nycti.chat.context import (
    ChatContextBuilder, PreparedChatContext, required_watchlist_symbols_for_request,
)
from nycti.chat.context_session import prepare_chat_context
from nycti.chat.execution_plan import Conversation
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.contracts import AgentReply, AnswerProfile, EvidenceMode
from nycti.chat.tool_io import IsolatedUserData, RequestScope, WriteReceipts
from nycti.chat.tool_runner import ToolRunner
from nycti.chat.tools.schemas import GET_CHANNEL_CONTEXT_TOOL_NAME
from nycti.config import Settings
from nycti.db.session import Database
from nycti.formatting import (
    NO_IMAGE_ANALYSIS, append_debug_block, build_multimodal_user_content, format_memory_debug_block,
    format_thinking_block, should_include_images_in_chat_request, strip_think_blocks,
)
from nycti.progress import ResponseProgressReporter
from nycti.prompts import build_user_prompt, get_system_prompt
from nycti.replay import ReplayRequest
from nycti.timing import elapsed_ms
from nycti.usage import record_usage
from nycti.vision import VisionContextService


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
    writes: WriteReceipts = field(default_factory=WriteReceipts, compare=False)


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

    async def respond(self, request: AgentRequest | ReplayRequest) -> AgentReply:
        started = time.perf_counter()
        if isinstance(request, ReplayRequest):
            replay = request
            scope = replay.scope()
            request = AgentRequest(
                prompt=replay.prompt, user_id=scope.user_id, user_name=replay.actor, user_global_name=replay.actor,
                context_lines=list(replay.lines), image_attachment_urls=list(replay.image_attachment_urls),
                image_context_lines=list(replay.image_context_lines), request_started_at=replay.request_started_at,
                include_memories=False,
            )
        else:
            replay = None
            scope = RequestScope(
                guild_id=request.guild_id, channel_id=request.channel_id, user_id=request.user_id,
                source_message_id=request.source_message_id, writes=request.writes,
                isolated=None if request.include_memories else IsolatedUserData(),
            )
        model = self.settings.openai_chat_model
        metrics: dict[str, int | str] = {
            "chat_model": model, "active_chat_model": model,
            "memory_model": self.settings.openai_memory_model,
            "vision_model": self.settings.openai_vision_model or "(none)",
            "image_attachment_count": len(request.image_attachment_urls),
        }
        recent = "\n".join(request.context_lines[-self.settings.channel_context_limit:]) or "(no recent context)"
        context, analysis = await self._prepare(request, recent, metrics, replay.prepared if replay else None)
        messages = await self._messages(request, recent, context, analysis, metrics)
        conversation = Conversation(
            chat_model=model, messages=messages,
            scope=scope,
            request_text=request.prompt, request_context_text=recent,
            market_watchlist_symbols=context.market_watchlist_symbols,
            required_quote_symbols=required_watchlist_symbols_for_request(
                request.prompt, context.market_watchlist_symbols,
            ),
            depth_override=request.depth_override, request_started_at=request.request_started_at,
            evidence_mode=replay.evidence_mode if replay else EvidenceMode.INTERNAL,
            tool_allowlist=request.tool_allowlist,
        )
        reply, reasoning = await self.orchestrator.run(
            conversation, metrics=metrics, progress=request.progress,
            tool_runner=replay.tools if replay else None,
        )
        text = strip_think_blocks(reply.text) or "I didn't get enough signal there. Try asking again with a little more detail."
        if request.show_think_enabled and reasoning:
            if block := format_thinking_block(reasoning):
                text = append_debug_block(text, block, limit=None)
        if request.collect_memory_debug:
            text = append_debug_block(text, self._memory_debug(context), limit=None)
        metrics["reply_generation_ms"] = elapsed_ms(started)
        return replace(reply, text=text, procedure_ids=context.procedure_memory_ids)

    def _direct_images(self, request: AgentRequest, analysis: str) -> bool:
        return should_include_images_in_chat_request(
            request.image_attachment_urls, vision_model=self.settings.openai_vision_model,
            vision_context_block=analysis, chat_model=self.settings.openai_chat_model,
        )

    async def _prepare(
        self, request: AgentRequest, recent: str, metrics: dict[str, int | str], prepared: PreparedChatContext | None,
    ) -> tuple[PreparedChatContext, str]:
        analysis = NO_IMAGE_ANALYSIS
        task = None
        if request.image_attachment_urls and self.settings.openai_vision_model and not self._direct_images(request, analysis):
            task = asyncio.create_task(self.vision.build_context(
                prompt=request.prompt, image_attachment_urls=request.image_attachment_urls,
                image_context_lines=request.image_context_lines,
            ))
        try:
            if prepared is not None:
                context = prepared
                metrics.update(benchmark_isolated="yes", memory_retrieval_ms=0, chat_commit_ms=0)
            else:
                timings: dict[str, int] = {}
                context = await prepare_chat_context(
                    self.context_builder, self.database, guild_id=request.guild_id, user_id=request.user_id,
                    prompt=request.prompt, context_text=recent, include_memories=request.include_memories,
                    mentioned_user_ids=request.mentioned_user_ids, now=datetime.now(timezone.utc),
                    timing_metrics=timings,
                )
                metrics.update(timings)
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
        emoji = ""
        if self.emoji_prompt and request.guild_id:
            emoji = self.emoji_prompt(request.guild_id, f"{request.prompt}\n{recent}")
        prompt = build_user_prompt(
            context,
            user_name=request.user_name, user_id=request.user_id, user_global_name=request.user_global_name,
            owner_context=self._owner_context(request.user_id) if request.guild_id else "",
            prompt=request.prompt, context_block=recent,
            extended_context_block="" if request.source_message_id is None else (
                f"(not requested yet; use `{GET_CHANNEL_CONTEXT_TOOL_NAME}` if older Discord context is needed)"
            ),
            image_context_block=images, vision_context_block=analysis,
            emoji_block=emoji,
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
        return [{"role": "system", "content": get_system_prompt()}, {"role": "user", "content": content}]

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
        if user_id == owner_id:
            return f"Current user is the configured bot owner/admin (Discord user ID {owner_id})."
        return ""
