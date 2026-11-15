"""Carry actual answers and public receipts between isolated benchmark turns."""
from dataclasses import replace
import hashlib


def benchmark_actor_id(name: str) -> int:
    from nycti.bot_support import BENCHMARK_USER_ID
    if name.casefold() == "benchmark":
        return BENCHMARK_USER_ID
    return 900000000000000000 + int(hashlib.sha256(name.casefold().encode()).hexdigest()[:8], 16)


def case_with_scenario_history(case, history):
    from nycti.live_benchmarks import LiveBenchmarkDiscordMessage, MAX_LIVE_BENCHMARK_DISCORD_MESSAGES
    if not case.scenario_id or case.scenario_turn <= 1 or not history:
        return case
    messages = [(m.author, m.content, m.report_receipts_json) for m in case.discord.recent_messages]
    messages.extend((item[0], item[1], item[2] if len(item) > 2 else "") for item in history)
    reply_chain = case.discord.reply_chain
    if case.scenario_reply_turn:
        index = (case.scenario_reply_turn - 1) * 2 + 1
        if index >= len(history):
            raise ValueError("Scenario reply target has not executed")
        author, content, *receipt = history[index]
        reply_chain = (LiveBenchmarkDiscordMessage(author=author, content=content[:4000],
            minutes_ago=max(len(history) - index, 1), report_receipts_json=receipt[0] if receipt else ""),)
    messages = messages[-(MAX_LIVE_BENCHMARK_DISCORD_MESSAGES - len(reply_chain)):]
    recent = tuple(LiveBenchmarkDiscordMessage(
        author=author, content=content[:4000], minutes_ago=len(messages) - index,
        report_receipts_json=receipt,
    ) for index, (author, content, receipt) in enumerate(messages))
    return replace(case, discord=replace(case.discord, recent_messages=recent, reply_chain=reply_chain))
