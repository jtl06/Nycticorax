from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import time
from typing import Mapping

from nycti.bot_support import BENCHMARK_USER_ID, BENCHMARK_USER_NAME
from nycti.runtime import isolated_bot
from nycti.timing import elapsed_ms
from nycti.usage import build_additive_timing_metrics


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ask the deployed Nycti agent directly without posting to Discord."
    )
    parser.add_argument("prompt", help="One user prompt to run through the foreground agent.")
    parser.add_argument(
        "--depth",
        choices=("auto", "quick", "grounded", "deep"),
        default="auto",
    )
    parser.add_argument(
        "--context",
        action="append",
        default=[],
        help="Optional synthetic Discord context line; repeat for multiple lines.",
    )
    args = parser.parse_args()
    asyncio.run(
        run_smoke(
            prompt=args.prompt,
            depth=args.depth,
            context_lines=list(args.context),
        )
    )


async def run_smoke(
    *,
    prompt: str,
    depth: str = "auto",
    context_lines: list[str] | None = None,
) -> None:
    cleaned_prompt = " ".join(prompt.split()).strip()
    if not cleaned_prompt:
        raise ValueError("prompt must not be blank")
    if len(cleaned_prompt) > 2_000:
        raise ValueError("prompt must not exceed 2000 characters")

    async with isolated_bot() as bot:
        started_at = time.perf_counter()
        answer, raw_metrics = await bot._generate_reply(
            guild_id=None,
            channel_id=None,
            user_id=BENCHMARK_USER_ID,
            user_name=BENCHMARK_USER_NAME,
            user_global_name=BENCHMARK_USER_NAME,
            mentioned_user_ids=[],
            prompt=cleaned_prompt,
            context_lines=list(context_lines or ()),
            image_attachment_urls=[],
            image_context_lines=[],
            source_message_id=None,
            request_started_at=started_at,
            depth_override=None if depth == "auto" else depth,
            collect_latency_debug=True,
            include_memories=False,
        )
        metrics = dict(raw_metrics or {})
        metrics["context_fetch_ms"] = 0
        metrics["reply_send_ms"] = 0
        metrics["end_to_end_ms"] = elapsed_ms(started_at)
        print(
            json.dumps(
                build_smoke_result(
                    prompt=cleaned_prompt,
                    answer=answer,
                    depth=depth,
                    metrics=metrics,
                ),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
                default=str,
            )
        )


def build_smoke_result(
    *,
    prompt: str,
    answer: str,
    depth: str,
    metrics: Mapping[str, int | str],
) -> dict[str, object]:
    raw_steps = metrics.get("_diagnostic_agent_steps_json", "[]")
    try:
        steps = json.loads(raw_steps) if isinstance(raw_steps, str) else raw_steps
    except (json.JSONDecodeError, TypeError):
        steps = []
    public_metrics = {
        key: value
        for key, value in metrics.items()
        if not key.startswith("_")
    }
    return {
        "mode": "railway_headless_smoke",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "prompt": prompt,
        "depth": depth,
        "answer": answer,
        "metrics": public_metrics,
        "phases": build_additive_timing_metrics(public_metrics),
        "steps": steps,
    }


if __name__ == "__main__":
    main()
