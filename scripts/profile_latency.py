"""Read-only SQLite latency/feature profile. No raw messages, credentials, or writes."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import math
import sqlite3

from nycti.db.inspection import read_sqlite


def profile(path: str, days: int = 7) -> dict:
    if not 1 <= days <= 30:
        raise ValueError("days must be 1-30")
    with closing(read_sqlite(path)) as db:
        db.row_factory = sqlite3.Row
        since = f"-{days} days"
        phases = db.execute(
            "SELECT source_message_id,part,latency_ms FROM message_debug_events "
            "WHERE created_at>=datetime('now',?) AND part GLOB 'timing_*' AND source_message_id IS NOT NULL "
            "ORDER BY created_at DESC LIMIT 50000", (since,),
        ).fetchall()
        grouped: dict[int, dict[str, int]] = {}
        for row in phases:
            grouped.setdefault(row['source_message_id'], {}).setdefault(row['part'], row['latency_ms'])
        complete = [v for v in grouped.values() if 'timing_total_ms' in v]
        complete.sort(key=lambda r: r['timing_total_ms'], reverse=True)
        slow = complete[:max(1, math.ceil(len(complete) / 10))]
        means = {key: round(sum(r.get(key, 0) for r in slow) / len(slow))
                 for key in sorted({key for r in slow for key in r})} if slow else {}
        usage = [dict(row) for row in db.execute(
            "SELECT feature,count(*) calls,sum(total_tokens) tokens FROM usage_events "
            "WHERE created_at>=datetime('now',?) GROUP BY feature ORDER BY calls DESC", (since,))]
        tools = [dict(row) for row in db.execute(
            "SELECT tool_name,status,count(*) calls,round(avg(latency_ms)) avg_ms,max(latency_ms) max_ms "
            "FROM tool_call_events WHERE created_at>=datetime('now',?) GROUP BY tool_name,status", (since,))]
        coverage = dict(db.execute("SELECT min(created_at) oldest,max(created_at) newest FROM usage_events").fetchone())
        procedures = [dict(row) for row in db.execute(
            "SELECT status,count(*) records,coalesce(sum(times_retrieved),0) retrievals,"
            "max(last_retrieved_at) last_retrieved_at FROM procedure_memories GROUP BY status")]
        return {'requested_days': days, 'retained_usage_coverage': coverage,
                'sampled_replies': len(complete), 'phase_row_limit_reached': len(phases) == 50000,
                'slowest_decile_count': len(slow), 'slowest_decile_phase_means_ms': means,
                'slowest_10_phase_rows': complete[:10], 'feature_usage': usage, 'tools': tools,
                'procedure_inventory_all_time': procedures,
                'note': 'Retained telemetry only; absence is not proof a feature is unused. Missing phases count as zero.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', default='/data/nycti.db')
    parser.add_argument('--days', type=int, default=7)
    args = parser.parse_args()
    print(json.dumps(profile(args.database, args.days), indent=2))
