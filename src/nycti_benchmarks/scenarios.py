"""Carry actual answers and public receipts between isolated benchmark turns."""
from dataclasses import replace

from nycti_benchmarks.contracts import LiveBenchmarkDiscordMessage, MAX_LIVE_BENCHMARK_DISCORD_MESSAGES


def case_with_scenario_history(case, history):
    if not case.scenario_id or case.scenario_turn <= 1 or not history:
        return case
    messages = [(m.author, m.content, m.report_receipts_json) for m in case.discord.recent_messages]
    target = None
    reply_chain = case.discord.reply_chain
    if case.scenario_reply_turn:
        target = (case.scenario_reply_turn - 1) * 2 + 1
        if target >= len(history):
            raise ValueError("Scenario reply target has not executed")
        author, content, *receipt = history[target]
        reply_chain = (LiveBenchmarkDiscordMessage(author=author, content=content[:4000],
            minutes_ago=max(len(history) - target, 1), report_receipts_json=receipt[0] if receipt else ""),)
    # A reply target has one Discord identity; don't give the model a second copy from recent history.
    messages.extend((item[0], item[1], item[2] if len(item) > 2 else "")
                    for index, item in enumerate(history) if index != target)
    remaining = MAX_LIVE_BENCHMARK_DISCORD_MESSAGES - len(reply_chain)
    messages = messages[-remaining:] if remaining > 0 else []
    recent = tuple(LiveBenchmarkDiscordMessage(
        author=author, content=content[:4000], minutes_ago=len(messages) - index,
        report_receipts_json=receipt,
    ) for index, (author, content, receipt) in enumerate(messages))
    return replace(case, discord=replace(case.discord, recent_messages=recent, reply_chain=reply_chain))
