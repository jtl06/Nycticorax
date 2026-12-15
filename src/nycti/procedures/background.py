from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Iterable, Mapping

from nycti.background_worker import BoundedBackgroundWorker
from nycti.procedures.recipe import execution_recipe_from_steps
from nycti.procedures.service import ProcedureMemoryService, parse_procedure_ids, parse_tool_names

LOGGER = logging.getLogger(__name__)
DEFAULT_PROCEDURE_QUEUE_MAXSIZE = 32
NON_LEARNABLE_TOOLS = frozenset({"reminder", "send_msg", "profile_update"})
DIRECT_SINGLE_STEP_TOOLS = frozenset(
    "annual_perf calc channel_ctx img_search memory_search price_hist quote url_extract yt_transcript".split()
)


@dataclass(frozen=True, slots=True)
class ProcedureLearningJob:
    guild_id: int
    channel_id: int | None
    user_id: int | None
    source_message_id: int | None
    source_run_id: str | None
    request_text: str
    successful_tools: tuple[str, ...]
    selected_procedure_ids: tuple[int, ...]
    execution_recipe: tuple[str, ...] = ()


class BackgroundProcedureLearner:
    def __init__(
        self,
        *,
        database,
        service: ProcedureMemoryService,
        queue_maxsize: int = DEFAULT_PROCEDURE_QUEUE_MAXSIZE,
    ) -> None:
        self.database = database
        self.service = service
        self._jobs = BoundedBackgroundWorker[ProcedureLearningJob](
            handler=self.run,
            name="nycti-procedure-learner",
            maxsize=queue_maxsize,
            logger=LOGGER,
            error_label="Procedure learning",
        )

    @property
    def pending_count(self) -> int:
        return self._jobs.pending_count

    def start(self) -> None:
        self._jobs.start()

    async def close(self) -> None:
        await self._jobs.close()

    def schedule(
        self,
        *,
        guild_id: int | None,
        channel_id: int | None,
        user_id: int | None,
        source_message_id: int | None,
        source_run_id: str | None,
        request_text: str,
        successful_tools: Iterable[str],
        selected_procedure_ids: Iterable[int] = (),
        execution_recipe: Iterable[str] = (),
    ) -> bool:
        """Queue optional, guild-scoped learning; direct single-tool lookups never need a playbook."""
        tools = tuple(name for name in parse_tool_names(successful_tools) if name not in NON_LEARNABLE_TOOLS)
        if guild_id is None or not request_text.strip() or not tools:
            return False
        if len(tools) == 1 and tools[0] in DIRECT_SINGLE_STEP_TOOLS:
            return False
        job = ProcedureLearningJob(
            guild_id=guild_id,
            channel_id=channel_id,
            user_id=user_id,
            source_message_id=source_message_id,
            source_run_id=source_run_id,
            request_text=request_text,
            successful_tools=tools,
            selected_procedure_ids=parse_procedure_ids(selected_procedure_ids),
            execution_recipe=tuple(str(step)[:240] for step in execution_recipe)[:8],
        )
        if self._jobs.submit(job):
            return True
        LOGGER.warning("Procedure-learning queue is full; dropping optional run %s.", source_run_id)
        return False

    def schedule_from_metrics(
        self,
        *,
        guild_id: int | None,
        channel_id: int | None,
        user_id: int | None,
        source_message_id: int | None,
        request_text: str,
        metrics: Mapping[str, int | str] | None,
    ) -> bool:
        """Only uncorrected, successful final-text runs may feed candidate collection."""
        if (
            metrics is None
            or str(metrics.get("agent_final_status", "")).casefold() != "success"
            or str(metrics.get("agent_stop_reason", "")).casefold() != "final_text"
            or int(metrics.get("agent_correction_count", 0) or 0) > 0
        ):
            return False
        return self.schedule(
            guild_id=guild_id,
            channel_id=channel_id,
            user_id=user_id,
            source_message_id=source_message_id,
            source_run_id=str(metrics.get("agent_run_id", "") or "") or None,
            request_text=request_text,
            successful_tools=parse_tool_names(
                metrics.get("agent_successful_tool_sequence", metrics.get("routing_successful_tools", ""))
            ),
            selected_procedure_ids=parse_procedure_ids(metrics.get("procedure_memory_ids", "")),
            execution_recipe=execution_recipe_from_steps(metrics.get("_diagnostic_agent_steps_json", "")),
        )

    async def run(self, job: ProcedureLearningJob) -> None:
        from nycti.usage import record_usage

        # Transaction 1: reinforce an existing row. No session is held across the LLM call.
        async with self.database.session() as session:
            row = await self.service.reinforce_from_run(
                session,
                guild_id=job.guild_id,
                request_text=job.request_text,
                successful_tools=job.successful_tools,
                procedure_ids=job.selected_procedure_ids,
            )
            if row is not None:
                await session.commit()
                self.service.invalidate(job.guild_id)
                LOGGER.info("Procedure memory reinforced id=%s status=%s run=%s.", row.id, row.status, job.source_run_id)
                return

        candidate, result = await self.service.generate_candidate(
            request_text=job.request_text,
            successful_tools=job.successful_tools,
            execution_recipe=job.execution_recipe,
        )
        if result is None:
            return
        # Transaction 2: usage accounting and the optional candidate commit together.
        async with self.database.session() as session:
            await record_usage(
                session, usage=result.usage, guild_id=job.guild_id, channel_id=job.channel_id, user_id=job.user_id
            )
            if candidate is not None:
                row = await self.service.store_candidate(
                    session,
                    guild_id=job.guild_id,
                    source_message_id=job.source_message_id,
                    source_run_id=job.source_run_id,
                    candidate=candidate,
                )
                LOGGER.info("Procedure memory learned id=%s status=%s run=%s.", row.id, row.status, job.source_run_id)
            await session.commit()
            self.service.invalidate(job.guild_id)
