"""One foreground entry point for Discord, smoke requests and isolated replays."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import time
from typing import TYPE_CHECKING

from nycti.chat.context import (
    ChatContextBuilder, PreparedChatContext, required_watchlist_symbols_for_request,
)
from nycti.chat.context_session import prepare_chat_context
from nycti.chat.execution_plan import Conversation
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.contracts import AgentReply, AnswerProfile, EvidenceMode, StopReason
from nycti.chat.tool_io import IsolatedUserData, RequestScope, WriteReceipts
from nycti.chat.tool_runner import ToolRunner
from nycti.config import Settings
from nycti.db.session import Database
from nycti.formatting import (
    NO_IMAGE_ANALYSIS, append_debug_block, build_multimodal_user_content, format_memory_debug_block,
    format_thinking_block, should_include_images_in_chat_request, strip_think_blocks,
)
from nycti.memory.profile import ProfileEdit
from nycti.progress import ResponseProgressReporter
from nycti.prompts import build_user_prompt, get_system_prompt
from nycti.replay import ReplayRequest
from nycti.timing import elapsed_ms
from nycti.usage import record_usage
from nycti.vision import VisionContextService

if TYPE_CHECKING:
    from nycti.memory.background import BackgroundMemoryWriter
    from nycti.procedures import BackgroundProcedureLearner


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
    previous_prompt: str = ""
    context_message_ids: frozenset[int] = frozenset()
    reply_report_symbols: tuple[str, ...] = ()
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

    def scope(self) -> RequestScope:
        return RequestScope(
            guild_id=self.guild_id, channel_id=self.channel_id, user_id=self.user_id,
            source_message_id=self.source_message_id, writes=self.writes, context_message_ids=self.context_message_ids,
            reply_report_symbols=self.reply_report_symbols,
            isolated=None if self.include_memories else IsolatedUserData(),
        )

    def message_ids(self) -> dict[str, int]:
        if self.guild_id is None or self.channel_id is None or self.source_message_id is None:
            raise ValueError("A delivered message requires a guild, channel and source message.")
        return dict(guild_id=self.guild_id, channel_id=self.channel_id, user_id=self.user_id,
                    source_message_id=self.source_message_id)

    def recent_context(self, limit: int) -> str:
        return "\n".join(self.context_lines[-limit:])

    def failed_reply(self) -> AgentReply:
        text = self.writes.interrupted("I couldn't finish that request. Try again in a moment.")
        return AgentReply(text, {"agent_final_status": "failed"}, StopReason.PROVIDER_ERROR, "failed")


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
        scope = request.scope()
        if isinstance(request, ReplayRequest):
            replay = request
            request = AgentRequest(
                prompt=replay.prompt, user_id=scope.user_id, user_name=replay.actor, user_global_name=replay.actor,
                context_lines=list(replay.lines), image_attachment_urls=list(replay.image_attachment_urls),
                image_context_lines=list(replay.image_context_lines), request_started_at=replay.request_started_at,
                include_memories=False, writes=scope.writes, previous_prompt=replay.previous_prompt,
            )
        else:
            replay = None
        model = self.settings.openai_chat_model
        metrics: dict[str, int | str] = {
            "chat_model": model, "active_chat_model": model,
            "memory_model": self.settings.openai_memory_model,
            "vision_model": self.settings.openai_vision_model or "(none)",
            "image_attachment_count": len(request.image_attachment_urls),
        }
        recent = request.recent_context(self.settings.channel_context_limit) or "(no recent context)"
        context, messages = await self._prepare(request, recent, metrics, replay.prepared if replay else None)
        note = context.personal_profile_block if context.memory_enabled else None
        if edit := ProfileEdit.requested(request.prompt, note, recent, previous_prompt=request.previous_prompt):
            scope = replace(scope, profile_edit=edit)
        conversation = Conversation(
            chat_model=model, messages=messages, scope=scope,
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
        text = strip_think_blocks(reply.answer)
        if not text and not reply.receipts:
            text = "I didn't get enough signal there. Try asking again with a little more detail."
        if request.show_think_enabled and (block := format_thinking_block(reasoning)):
            text = append_debug_block(text, block, limit=None)
        if request.collect_memory_debug:
            text = append_debug_block(text, self._memory_debug(context), limit=None)
        metrics["reply_generation_ms"] = elapsed_ms(started)
        return replace(reply, answer=text, procedure_ids=context.procedure_memory_ids)

    def after_delivery(
        self, request: AgentRequest, reply: AgentReply, *, complete: bool,
        memory: BackgroundMemoryWriter, procedures: BackgroundProcedureLearner | None,
    ) -> None:
        """Only a delivered live answer can feed learning. Procedures apply stricter checks."""
        if not complete or not request.include_memories or reply.status not in {"success", "recovered"}:
            return
        if reply.successful_tools & {"market_watch", "profile_update"}:
            # Do not learn a proposed trade or re-extract text the user just removed.
            return
        ids = request.message_ids()
        memory.schedule(
            **ids, current_message=request.prompt,
            recent_context=request.recent_context(self.settings.channel_context_limit),
            correction_context=reply.correction_context,
        )
        queued = procedures is not None and procedures.schedule_from_reply(
            **ids, request_text=request.prompt, reply=reply,
        )
        if reply.metrics is not None:
            reply.metrics["procedure_learning_queued"] = int(queued)

    async def _prepare(
        self, request: AgentRequest, recent: str, metrics: dict[str, int | str], prepared: PreparedChatContext | None,
    ) -> tuple[PreparedChatContext, list[dict[str, object]]]:
        urls, settings = request.image_attachment_urls, self.settings
        analysis = NO_IMAGE_ANALYSIS
        direct = should_include_images_in_chat_request(
            urls, vision_model=settings.openai_vision_model, vision_context_block=analysis, chat_model=settings.openai_chat_model,
        )
        task = None
        if urls and settings.openai_vision_model and not direct:
            task = asyncio.create_task(self.vision.build_context(
                prompt=request.prompt, image_attachment_urls=urls, image_context_lines=request.image_context_lines,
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
        prompt = self._prompt(request, recent, context, analysis, metrics)
        content: object = prompt
        if direct:
            inputs = await self.vision.prepare_image_inputs_for_model(model=settings.openai_chat_model, image_urls=urls)
            content = build_multimodal_user_content(prompt, inputs)
        return context, [{"role": "system", "content": get_system_prompt()}, {"role": "user", "content": content}]

    def _prompt(
        self, request: AgentRequest, recent: str, context: PreparedChatContext,
        analysis: str, metrics: dict[str, int | str],
    ) -> str:
        started = time.perf_counter()
        owner = emoji = images = ""
        if request.image_attachment_urls:
            images = "\n".join(request.image_context_lines) or "(included image)"
        if request.guild_id:
            if request.user_id == self.settings.discord_admin_user_id:
                owner = f"Current user is the configured bot owner/admin (Discord user ID {request.user_id})."
            if self.emoji_prompt:
                emoji = self.emoji_prompt(request.guild_id, f"{request.prompt}\n{recent}")
        prompt = build_user_prompt(
            context,
            user_name=request.user_name, user_id=request.user_id, user_global_name=request.user_global_name,
            prompt=request.prompt, context_block=recent, owner_context=owner,
            image_context_block=images, vision_context_block=analysis, emoji_block=emoji,
        )
        metrics.update(
            ctx_prompt_ms=elapsed_ms(started), memory_snapshot_chars=len(context.memory_snapshot_block),
            memory_snapshot_source_count=context.memory_snapshot_source_count,
            procedure_memory_count=len(context.procedure_memory_ids),
            procedure_memory_ids=", ".join(map(str, context.procedure_memory_ids)),
            procedure_memory_chars=len(context.procedure_memory_block),
        )
        return prompt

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
