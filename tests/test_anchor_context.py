import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest

from nycti.message_context_source import DiscordMessageContextSource


class Channel:
    def __init__(self, channel_id=10):
        self.id = channel_id
        self.guild = SimpleNamespace(id=1)
        self.messages = [SimpleNamespace(id=i, channel=self, guild=self.guild,
                         created_at=datetime.now(timezone.utc)) for i in range(1, 21)]
        self.calls = []

    async def history(self, *, limit, before=None, after=None, around=None, oldest_first=False):
        self.calls.append((before, after, around))
        rows = self.messages
        if around is not None:
            n = limit // 2
            rows = ([m for m in rows if m.id < around.id][-n:]
                    + [m for m in rows if m.id == around.id]
                    + [m for m in rows if m.id > around.id][:n])
        elif before is not None:
            rows = [m for m in rows if m.id < before.id]
        elif after is not None:
            rows = [m for m in rows if m.id > after.id]
        if not oldest_first:
            rows = list(reversed(rows))
        for row in rows[:limit]:
            yield row


def source(cache=()):
    return DiscordMessageContextSource(bot=SimpleNamespace(cached_messages=list(cache)),
        channel_context_limit=12, max_reply_chain_depth=3,
        max_linked_message_count=3, anchor_context_per_side=1)


class AnchorContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_anchor_window_sources_and_history_requests(self):
        # Each row builds fresh channels: (source cache, current, anchors, known_messages or None).
        last, anchor = (lambda c: c.messages[-1]), (lambda c: [c.messages[4]])
        cases = [
            # name, build, expected ids (None = unchecked), history calls, batched `around` request
            ("cold_anchor_is_one_batched_request",
             lambda c, o: ((), last(c), anchor(c), None), [4, 6], 1, True),
            ("warm_cache_avoids_history",
             lambda c, o: (c.messages, last(c), anchor(c), None), [4, 6], 0, False),
            ("overlapping_anchors_reuse_fetched_window",
             lambda c, o: ((), last(c), [c.messages[4], c.messages[5]], None), [4, 7], 1, False),
            ("recent_history_supplies_neighbors",
             lambda c, o: ((), last(c), anchor(c), c.messages[3:6]), [4, 6], 0, False),
            ("future_messages_and_other_channel_cache_excluded",
             lambda c, o: (o.messages, c.messages[5], anchor(c), None), [4], 1, False),
            ("missing_anchor_in_sparse_cache_requires_fetch",
             lambda c, o: ([c.messages[0], c.messages[-2]], last(c), anchor(c), None), None, 1, False),
        ]
        for name, build, expected_ids, expected_calls, expect_around in cases:
            with self.subTest(name):
                channel, other = Channel(), Channel(11)
                cache, current, anchors, known = build(channel, other)
                options = {} if known is None else {"known_messages": known}
                result = await source(cache)._collect_anchor_context_messages(
                    current, anchor_messages=anchors, **options)
                if expected_ids is not None:
                    self.assertEqual([m.id for m in result], expected_ids)
                    self.assertTrue(all(m.channel is channel for m in result))
                self.assertEqual(len(channel.calls), expected_calls)
                if expect_around:
                    self.assertIsNotNone(channel.calls[0][2])

    async def test_parallelism_bounded_and_cancelled_requests_are_drained(self):
        active, peak = 0, 0
        two_started = asyncio.Event()

        class WaitingChannel(Channel):
            async def history(self, **kwargs):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                if active == 2:
                    two_started.set()
                try:
                    await asyncio.Event().wait()
                    yield self.messages[0]
                finally:
                    active -= 1

        channels = [WaitingChannel(i) for i in range(3)]
        for index, channel in enumerate(channels):
            for item in channel.messages:
                item.id += index * 100
        current = SimpleNamespace(id=1000, channel=channels[0])
        task = asyncio.create_task(source()._collect_anchor_context_messages(
            current, anchor_messages=[c.messages[4] for c in channels]))
        try:
            await asyncio.wait_for(two_started.wait(), 1)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(peak, 2)
        self.assertEqual(active, 0)
