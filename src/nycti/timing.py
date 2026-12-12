from __future__ import annotations

import time


CONTEXT_PROFILE_TIMING_PARTS = (
    "ctx_discord_ms",
    "ctx_recent_ms",
    "ctx_reply_ms",
    "ctx_links_ms",
    "ctx_anchor_ms",
    "ctx_msg_format_ms",
    "ctx_member_write_ms",
    "ctx_prepare_ms",
    "ctx_tz_ms",
    "ctx_mem_flag_ms",
    "ctx_profile_ms",
    "ctx_snapshot_ms",
    "ctx_watchlist_ms",
    "ctx_chan_alias_ms",
    "ctx_member_alias_ms",
    "ctx_member_ids_ms",
    "ctx_procedure_ms",
    "ctx_related_auth_ms",
    "ctx_embed_ms",
    "ctx_mem_query_ms",
    "ctx_related_mem_ms",
    "ctx_prepare_format_ms",
    "ctx_prompt_ms",
)


def elapsed_ms(started_at: float) -> int:
    return round(max(time.perf_counter() - started_at, 0.0) * 1000)
