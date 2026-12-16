"""Bounded, read-only production evidence for Nycti maintenance tasks."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from statistics import quantiles

from sqlalchemy import String, cast, func, select
from sqlalchemy.engine import Connection

from nycti.db.inspection import inspection_connection
from nycti.db.models import AgentRunEvent as Run, AgentStepEvent as Step, BadBotFeedbackRecord as Feedback, Memory

MAX_SAMPLE = 50_000


def collect_snapshot(connection: Connection, *, guild_id: int, hours: int, limit: int,
                     include_bundles: bool = False) -> dict:
    if guild_id <= 0 or not 1 <= hours <= 168 or not 1 <= limit <= 50:
        raise ValueError("Require a positive guild ID, 1-168 hours, and 1-50 records.")
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)

    def rows(query):
        return [dict(row) for row in connection.execute(query).mappings()]

    fields = [Feedback.feedback_message_id, Feedback.created_at, Feedback.feedback_text]
    if include_bundles:
        fields.append(Feedback.bundle)
    incidents = rows(select(*fields).where(
        Feedback.guild_id == guild_id, Feedback.created_at >= since,
    ).order_by(Feedback.created_at.desc()).limit(limit))

    window = (Run.guild_id == guild_id, Run.created_at >= since)
    # SQLite has no built-in percentile_cont. Interpolate the same bounded sample on either backend.
    samples = defaultdict(list)
    times = connection.execute(select(Run.final_status, Run.stop_reason, Run.latency_ms)
                               .where(*window).order_by(Run.created_at.desc()).limit(MAX_SAMPLE))
    for status, reason, latency in times:
        samples[status, reason].append(latency)
    run_summary = []
    for (status, reason), values in samples.items():
        deciles = quantiles(values if len(values) > 1 else values * 2, n=10, method="inclusive")
        run_summary.append(dict(final_status=status, stop_reason=reason, runs=len(values),
                                p50_ms=deciles[4], p90_ms=deciles[8]))
    run_summary.sort(key=lambda item: item["runs"], reverse=True)
    slow_runs = rows(select(Run.run_id, Run.created_at, Run.final_status, Run.stop_reason, Run.latency_ms,
                            Run.model_turn_count, Run.tool_call_count, Run.correction_count)
                     .where(*window).order_by(Run.latency_ms.desc()).limit(limit))
    run_ids = [row["run_id"] for row in slow_runs]
    steps = rows(select(Step.run_id, Step.step_index, Step.state, Step.feature, Step.active_model,
                        Step.provider, Step.tool_name, Step.status, Step.latency_ms, Step.total_tokens)
                 .where(Step.guild_id == guild_id, Step.run_id.in_(run_ids))
                 .order_by(Step.run_id, Step.step_index).limit(500)) if run_ids else []
    dimensions = (Memory.visibility, Memory.status, Memory.category)
    stale = Memory.expires_at < now
    unused = Memory.times_retrieved == 0
    active = Memory.status == "active"
    memory_summary = rows(select(
        *dimensions, func.count().label("memories"),
        func.count().filter(unused).label("never_retrieved"),
        func.count().filter(active & stale).label("expired_active"),
        func.count().filter(Memory.embedding.is_(None) | (cast(Memory.embedding, String) == "null"))
        .label("missing_embedding"),
    ).where(Memory.guild_id == guild_id).group_by(*dimensions).order_by(*dimensions))
    memory_candidates = rows(select(
        Memory.id, *dimensions, Memory.confidence, Memory.created_at, Memory.last_retrieved_at, Memory.times_retrieved,
    ).where(Memory.guild_id == guild_id, active, stale | (unused & (Memory.created_at < now - timedelta(days=30))))
        .order_by(Memory.created_at).limit(limit))
    return {
        "schema_version": 1, "captured_at": now, "guild_id": guild_id, "window_start": since,
        "incidents": incidents, "incident_limit": limit, "run_summary": run_summary,
        "run_sample_limit_reached": sum(map(len, samples.values())) == MAX_SAMPLE,
        "slow_runs": slow_runs, "slow_run_steps": steps,
        "memory_summary": memory_summary, "memory_audit_candidates": memory_candidates,
        "notes": ["Latency here is agent-run latency, not necessarily Discord end-to-end latency.",
                  "Memory counters identify audit candidates, not proof a memory is wrong.",
                  "All production access was read-only; reports are local, not bot memory."],
    }


def write_snapshot(snapshot: dict, output: Path, *, root: Path) -> None:
    private = (root / ".local" / "maintenance").resolve()
    destination = output.resolve()
    if not private.is_relative_to(root.resolve()) or not destination.is_relative_to(private):
        raise ValueError("Maintenance reports must stay under .local/maintenance/ (git-ignored).")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        os.fchmod(file.fileno(), 0o600)
        json.dump(snapshot, file, default=str, ensure_ascii=False, indent=2)
        file.write("\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, help="Existing SQLite file instead of the environment URL")
    parser.add_argument("--guild-id", type=int, required=True)
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--include-bundles", action="store_true")
    parser.add_argument("--output", type=Path, default=Path(".local/maintenance/latest.json"))
    args = parser.parse_args()
    if args.guild_id <= 0 or not 1 <= args.hours <= 168 or not 1 <= args.limit <= 50:
        parser.error("Require a positive guild ID, 1-168 hours, and 1-50 records.")
    source = args.database or os.environ.get("DATABASE_URL")
    if not source:
        parser.error("Pass --database or configure DATABASE_URL.")
    with inspection_connection(source) as connection:
        snapshot = collect_snapshot(connection, guild_id=args.guild_id, hours=args.hours, limit=args.limit,
                                    include_bundles=args.include_bundles)
    write_snapshot(snapshot, args.output, root=Path.cwd())
    print(json.dumps({"output": str(args.output), "incidents": len(snapshot["incidents"]),
                      "slow_runs": len(snapshot["slow_runs"]), "memory_groups": len(snapshot["memory_summary"])}))


if __name__ == "__main__":
    main()
