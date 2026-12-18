"""Carry actual answers and public receipts between isolated benchmark turns."""
from dataclasses import replace

from nycti_benchmarks.contracts import (
    MAX_LIVE_BENCHMARK_DISCORD_MESSAGES, LiveBenchmarkCase, LiveBenchmarkDiscordMessage, LiveBenchmarkExecution,
)


def case_with_scenario_history(
    case: LiveBenchmarkCase,
    history: list[tuple[LiveBenchmarkCase, LiveBenchmarkExecution | None]],
    repeat: int,
) -> LiveBenchmarkCase:
    if not case.scenario_id:
        return case
    if case.scenario_reply_turn and not any(prev.scenario_turn == case.scenario_reply_turn for prev, _ in history):
        raise ValueError("Scenario reply target has not executed")
    recent: list[LiveBenchmarkDiscordMessage] = []
    replies = case.discord.reply_chain
    for previous, execution in history:
        age = 0
        if case.scenario_minute is not None:
            age = case.scenario_minute - (previous.scenario_minute or 0)
            recent.extend(replace(m, minutes_ago=m.minutes_ago + age) for m in previous.discord.recent_messages)
        recent.append(LiveBenchmarkDiscordMessage(previous.discord.requester, previous.prompt, age))
        delivered = (execution.channel_content or execution.answer) if execution else ""
        receipt = str(execution.metrics.get("_market_report_receipts_json", "")) if execution else ""
        answer = LiveBenchmarkDiscordMessage("Nycti", delivered[:4000] or "(no usable response)", age, receipt)
        if previous.scenario_turn == case.scenario_reply_turn:
            # One Discord identity: the referenced reply must not appear twice.
            if case.scenario_minute is None:
                answer = replace(answer, minutes_ago=2 * (case.scenario_turn - previous.scenario_turn) - 1)
            replies = (answer,)
        else:
            recent.append(answer)

    if case.scenario_minute is not None:
        recent.extend(case.discord.recent_messages)
        recent.sort(key=lambda m: -m.minutes_ago)  # Stable order within the same minute.
    elif history:
        # Original untimed fixtures supply a standalone background for each turn.
        recent = [*case.discord.recent_messages, *recent]
        recent = [replace(m, minutes_ago=len(recent) - i) for i, m in enumerate(recent)]
    else:
        recent = list(case.discord.recent_messages)
    limit = MAX_LIVE_BENCHMARK_DISCORD_MESSAGES - len(replies)
    discord = replace(case.discord, recent_messages=tuple(recent[-limit:] if limit else []), reply_chain=replies)
    return replace(case, discord=discord, scenario_repeat=repeat)
