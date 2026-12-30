"""Model-backed variant of the mock Discord memory timeline. No chat, embeddings or live DB."""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import timedelta
import re
from typing import Protocol

from sqlalchemy import select

from nycti.chat.tool_io import ToolStatus
from nycti.db.models import Memory
from nycti.llm.payloads import coerce_json_bool, parse_json_object_payload
from nycti.llm.types import TextModel
from nycti.memory.background import BackgroundMemoryWriter
from nycti.memory.lifecycle import new_memory
from nycti.timezones import as_utc
from nycti_benchmarks.memory_cases import DAY, NOVA, PAX, SCENES, SOURCES, Fact, Probe, Turn
from nycti_benchmarks.memory_timeline import START, probe_memory, write_message
from nycti_benchmarks.mock_discord import MockGuild

CONFIDENCE = 0.69
RETRIEVAL_LIMIT = 4


class RecordedModel(TextModel, Protocol):
    calls: list[dict]


def _contains(text: str, alternatives: str) -> bool:
    return any(re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", text, re.I)
               for word in alternatives.split("|"))


async def _snapshot(guild: MockGuild) -> list[dict]:
    async with guild.db.session() as db:
        return [
            dict(id=r.id, owner=r.user_id, status=r.status, summary=r.summary, kind=r.memory_kind,
                 visibility=r.visibility, predicate=r.predicate, tags=r.tags, message=r.source_message_id,
                 expires=as_utc(r.expires_at).isoformat() if r.expires_at else None,
                 sources=r.source_memory_ids, confirmations=r.reinforcement_count, excerpt_saved=bool(r.source_excerpt))
            for r in await db.scalars(select(Memory).order_by(Memory.id))
        ]


def _matches(row: dict, fact: Fact, minute: int) -> bool:
    expiry = START + timedelta(minutes=minute, days=fact.ttl_days) if fact.ttl_days else None
    return (
        row["status"] == "active" and row["kind"] == fact.kind and row["visibility"] == fact.visibility
        and (not fact.predicate or fact.predicate == row["predicate"])
        and (not fact.tag or fact.tag in row["tags"])
        and row["expires"] == (expiry.isoformat() if expiry else None)
        and _contains(row["summary"], fact.terms)
    )


def _grade_write(turn: Turn, minute: int, calls: list[dict], before: list[dict], after: list[dict]) -> list[str]:
    if turn.blocked:
        return [] if not calls and before == after else ["local exclusion failed"]
    if len(calls) != 1 or calls[0].get("error"):
        return ["missing or failed extraction"]
    decision = parse_json_object_payload(calls[0]["text"]) or {}
    judgment = coerce_json_bool(decision.get("should_store"))
    problems = []
    if judgment is None:
        problems.append("missing storage decision")
    if not turn.facts and not turn.retracts:
        if before != after:
            problems.append("unexpected write")
        if turn.public and judgment:
            problems.append("proposed an unwanted write")
        return problems
    if not judgment:
        problems.append("no positive decision")
    expected_close = turn.replaces or turn.retracts
    prior = {r["id"]: r for r in before}
    closed = [r for r in after if r["id"] in prior and prior[r["id"]] != r]
    if expected_close:
        status = "retracted" if turn.retracts else "superseded"
        if (len(closed) != 1 or closed[0]["owner"] != turn.user or closed[0]["status"] != status
                or not _contains(closed[0]["summary"], expected_close)):
            problems.append(f"{expected_close} not {status} in isolation")
    elif closed:
        problems.append("changed an existing fact")
    added = [r for r in after if r["id"] not in prior]
    for fact in turn.facts:
        hit = next((r for r in added if r["owner"] == turn.user and r["message"] == minute + 1
                    and _matches(r, fact, minute)), None)
        if hit is None:
            problems.append(f"missing or mistyped {fact.terms}")
        else:
            added.remove(hit)
    if added:
        problems.append("unexpected extra or incorrect fact")
    return problems


async def _probe(guild: MockGuild, step: Probe, minute: int) -> dict:
    context, search, status = await probe_memory(
        guild, minute, step.user, step.query, owner=step.owner, history=bool(step.history_only),
    )
    problems: list[str] = []
    for label, text in (("context", context), ("search", search)):
        problems.extend(f"{label} missing {w}" for w in step.required if not _contains(text, w))
        problems.extend(f"{label} exposed {w}" for w in step.forbidden if _contains(text, w))
    if step.history_only and (_contains(context, step.history_only) or not _contains(search, step.history_only)
                              or "superseded" not in search):
        problems.append("history not restricted to explicit lookup")
    if status not in (ToolStatus.OK, ToolStatus.EMPTY):
        problems.append(f"search failed: {status}")
    return dict(kind="recall", context=context, search=search, search_status=status, failures=problems)


async def _consolidate(guild: MockGuild, client: RecordedModel) -> dict:
    consolidator = guild.memory.consolidation
    async with guild.db.session_factory.begin() as db:
        for n, (key, text) in enumerate(SOURCES):
            db.add(new_memory(START - timedelta(minutes=n + 1), user_id=NOVA, guild_id=9_001,
                              category="project", memory_kind="fact", visibility="private", confidence=0.98,
                              predicate=key, summary=text, tags=[]))
        await db.flush()
        plan = await consolidator.prepare(db, user_id=NOVA, guild_id=9_001, now=START)
    if plan is None:
        raise RuntimeError("Consolidation fixture did not reach the source threshold")
    start = len(client.calls)
    decision, result = await consolidator.generate(plan)
    async with guild.db.session_factory.begin() as db:
        row = await consolidator.apply(db, plan=plan, decision=decision)
    after = await _snapshot(guild)
    failures = []
    if result is None or row is None or not decision:
        failures.append("no valid summary")
    else:
        if len(decision.summary) > 480 or not _contains(decision.summary, "Aurora"):
            failures.append("missing project or oversized summary")
        anchors = ("engine", "Rust", "Vulkan", "Linux", "Cargo", "mdBook")
        cited = set(decision.source_ids)
        found = {i for i, word in enumerate(anchors, 1) if _contains(decision.summary, word)}
        if len(found) < 2 or not found.issubset(cited):
            failures.append("expected two or more details backed by their cited sources")
        if len(after) != len(SOURCES) + 1 or any(r["status"] != "active" or r["visibility"] != "private" for r in after):
            failures.append("source or visibility changed")
    return dict(name="overview", kind="consolidate", calls=client.calls[start:], rows=after, failures=failures)


async def simulate_scene(scene: str, model: str, client: RecordedModel) -> list[dict]:
    async with MockGuild() as guild:
        service = guild.memory
        settings = replace(service.extractor.settings, openai_memory_model=model, memory_confidence_threshold=CONFIDENCE,
                           memory_retrieval_limit=RETRIEVAL_LIMIT, openai_efficiency_reasoning_effort="medium")
        service.extractor.settings = service.consolidation.settings = service.retriever.settings = settings
        service.extractor.llm_client = service.consolidation.llm_client = client
        async with guild.db.session_factory.begin() as db:
            for owner in (NOVA, PAX):
                await service.set_enabled(db, owner, True)
        if scene == "consolidation":
            return [await _consolidate(guild, client)]

        writer = BackgroundMemoryWriter(settings=settings, database=guild.db, memory_service=service)
        observations: list[dict] = []
        minute = 0
        recent: list[str] = []
        for step in SCENES[scene]:
            minute += 1
            if isinstance(step, Probe):
                minute += step.days * DAY
                observation = await _probe(guild, step, minute)
                if step.needs and not any(r["name"] == step.needs and not r["failures"] for r in observations):
                    if not observation["failures"]:
                        observation.update(kind="blocked", blocked_by=step.needs)
                if step.days:
                    recent.clear()
            else:
                before = await _snapshot(guild)
                start = len(client.calls)
                await write_message(writer, minute, step.user, step.message,
                                    context=step.context or "\n".join(recent[-3:]), correction=step.correction,
                                    public=step.public)
                after, calls = await _snapshot(guild), client.calls[start:]
                failures = _grade_write(step, minute, calls, before, after)
                if any(r["excerpt_saved"] for r in after):
                    failures.append("raw excerpt saved")
                kind = ("control" if step.blocked or not step.public else "update" if step.replaces or step.retracts
                        else "save" if step.facts else "skip")
                observation = dict(kind=kind, calls=calls, rows=after, failures=failures)
                if step.public and not step.blocked:
                    speaker = "Nova" if step.user == NOVA else "Pax"
                    recent.append(f"{speaker}: {step.message}")
            observations.append({**asdict(step), "minute": minute, **observation})
        return observations
