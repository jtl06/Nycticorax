import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nycti.message_context as message_context_module
from nycti.message_context import MessageContextCollector, clean_trigger_content
from nycti.market_receipts import RECEIPTS_KEY
from nycti.context_assembly import (
    ContextAssemblyInput,
    assemble_context,
    collect_image_refs,
    collect_message_members,
    dedupe_image_refs,
    expand_user_mentions,
    format_message_line,
    image_refs_for_message,
    message_has_visible_content,
)


class _FakeHistoryChannel:
    def __init__(
        self,
        messages: list[object],
        *,
        resolved_messages: dict[int, object] | None = None,
        channel_id: int | None = None,
        guild: object | None = None,
        history_error: Exception | None = None,
        view_allowed: bool = True,
    ) -> None:
        self.messages = messages
        self.resolved_messages = resolved_messages or {}
        self.id = channel_id
        self.guild = guild
        self.history_error = history_error
        self.view_allowed = view_allowed
        self.history_calls = 0
        self.fetch_message_calls = 0
        for message in self.messages:
            if getattr(message, "channel", None) is None:
                message.channel = self

    async def history(
        self,
        *,
        limit: int,
        before: object | None = None,
        around: object | None = None,
        oldest_first: bool,
    ):  # type: ignore[no-untyped-def]
        self.history_calls += 1
        if self.history_error is not None:
            raise self.history_error
        selected = list(self.messages)
        if around is not None:
            center = around.id
            half = limit // 2
            selected = ([item for item in selected if item.id < center][-half:]
                        + [item for item in selected if item.id == center]
                        + [item for item in selected if item.id > center][:half])
        if before is not None:
            selected = [item for item in selected if item.id < before.id]
        if not oldest_first:
            selected = list(reversed(selected))
        selected = selected[:limit]
        for item in selected:
            yield item

    async def fetch_message(self, message_id: int):  # type: ignore[no-untyped-def]
        self.fetch_message_calls += 1
        if message_id in self.resolved_messages:
            return self.resolved_messages[message_id]
        for message in self.messages:
            if getattr(message, "id", None) == message_id:
                return message
        raise AssertionError(f"Message {message_id} not found in fake channel")

    def permissions_for(self, _member: object) -> object:
        return SimpleNamespace(
            view_channel=self.view_allowed,
            read_messages=self.view_allowed,
        )


class _FakeBot:
    def __init__(
        self,
        *,
        cached_messages: list[object] | None = None,
        channels: dict[int, object] | None = None,
    ) -> None:
        self.cached_messages = cached_messages or []
        self.channels = channels or {}
        self.get_message_calls: list[int] = []
        self.get_channel_calls: list[int] = []
        self.fetch_channel_calls: list[int] = []

    def get_message(self, message_id: int):  # type: ignore[no-untyped-def]
        self.get_message_calls.append(message_id)
        return next(
            (item for item in self.cached_messages if getattr(item, "id", None) == message_id),
            None,
        )

    def get_channel(self, channel_id: int):  # type: ignore[no-untyped-def]
        self.get_channel_calls.append(channel_id)
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int):  # type: ignore[no-untyped-def]
        self.fetch_channel_calls.append(channel_id)
        return self.channels.get(channel_id)


NOW = datetime(2026, 4, 12, 20, 0, tzinfo=timezone.utc)
BOT_MENTION = SimpleNamespace(id=123, display_name="Nycti")


def _author(name: str = "MemberC", **fields: object) -> SimpleNamespace:
    return SimpleNamespace(display_name=name, **fields)


class MessageContextHelpersTests(unittest.IsolatedAsyncioTestCase):
    async def test_followups_use_visible_caller_text_not_display_names_or_edited_messages(self):
        user = _author("Nova", id=7)
        other = _author("Nova", id=8)
        channel = _FakeHistoryChannel([], channel_id=1)
        question = _message(10, "Please change my title", channel, author=user)
        answer = _message(11, "Your title...", channel, author=BOT_MENTION,
                          reference=SimpleNamespace(message_id=10, resolved=question))
        other_message = _message(12, "Nova: change it to something else", channel, author=other)
        channel.messages.extend([question, answer, other_message])
        bot = _FakeBot()
        bot.user = BOT_MENTION
        collector = _collector(bot)

        async def previous(author=user, *, minutes=10, reply_to=None):
            ref = SimpleNamespace(message_id=reply_to.id, resolved=reply_to) if reply_to else None
            message = _message(13, "remove this: Captain", channel, author=author, reference=ref,
                               created_at=NOW + timedelta(minutes=minutes))
            return (await collector.collect(message)).caller_history

        self.assertEqual((question.content,), await previous())
        self.assertEqual((question.content,), await previous(reply_to=answer))
        self.assertEqual((other_message.content,), await previous(other))
        self.assertFalse(await previous(minutes=1441))
        question.edited_at = NOW
        self.assertFalse(await previous())

    async def test_only_a_direct_reply_to_one_visible_bot_report_can_supply_a_copy(self):
        guild = SimpleNamespace(id=1)
        channel = _FakeHistoryChannel([], channel_id=10, guild=guild)
        report = _message(70, "report", channel, guild=guild, author=BOT_MENTION)
        ref = SimpleNamespace(message_id=70, resolved=report)
        middle = _message(80, "other reply", channel, guild=guild, reference=ref)
        bot = _FakeBot(cached_messages=[report, middle], channels={10: channel})
        bot.user = BOT_MENTION
        rows = {"rows": [{"symbol": "MU", "price": 140}, {"symbol": "AMD", "unavailable": "missing"}],
                "requested_symbols": ["NOTSHOWN"]}
        snapshot = SimpleNamespace(guild_id=1, metrics={RECEIPTS_KEY: json.dumps([rows])})
        bot.diagnostics = SimpleNamespace(database=None, find=lambda **_: snapshot)
        collector = _collector(bot)

        async def symbols(reference):
            message = _message(100, "add these https://discord.com/channels/1/10/70", channel,
                               guild=guild, reference=reference)
            return (await collector.collect(message)).reply_report_symbols

        self.assertEqual(("MU", "AMD"), await symbols(ref))
        self.assertEqual((), await symbols(None))
        self.assertEqual((), await symbols(SimpleNamespace(message_id=80, resolved=middle)))
        report.flags = SimpleNamespace(ephemeral=True)
        self.assertEqual((), await symbols(ref))
        report.flags.ephemeral = False
        report.author = _author("Nycti", id=999)
        self.assertEqual((), await symbols(ref))
        report.author = BOT_MENTION
        for stored in ([], [rows, rows], [rows, None], [{"rows": [{"symbol": "MU"}, None]}]):
            snapshot.metrics[RECEIPTS_KEY] = json.dumps(stored)
            self.assertEqual((), await symbols(ref))

    def test_public_report_symbols_survive_truncation_only_for_own_bot(self):
        report = SimpleNamespace(content="Quotes (overnight):\n" + "\n".join(
            f"- \U0001f7e2 {symbol}: USD 100 | +1% overnight" for symbol in ("NVDA", "MU", "SPCX", "QQQ")),
            attachments=[], embeds=[], mentions=[], author=SimpleNamespace(id=42, display_name="Nycti"))
        line = format_message_line(report, content_char_limit=40, bot_user_id=42)
        self.assertIn("visible report symbols: NVDA, MU, SPCX, QQQ", line)
        self.assertNotIn("visible report symbols", format_message_line(report, content_char_limit=40, bot_user_id=99))

    async def test_attachment_context_survives_without_expanding_message_budget(self) -> None:
        current = _message(99, "read this file", _FakeHistoryChannel([]))
        collector = _collector(SimpleNamespace(cached_messages=[]), context_limit=1)
        with patch("nycti.message_context.collect_text_attachments", new_callable=AsyncMock) as read:
            read.return_value = ["Attached files: example content"]
            lines = (await collector.collect(current)).lines
        read.assert_awaited_once_with([current])
        self.assertEqual(len(lines), 1)
        self.assertIn("read this file", lines[0])
        self.assertIn("Attached files: example content", lines[0])

    def test_pure_assembly_bounds_lines_and_keeps_extras_without_discord(self) -> None:
        current = _message(12, "current ask", author=_author("user", id=7), attachments=[
            SimpleNamespace(content_type="image/png", filename="a.png", url="https://cdn/a.png")])
        inputs = ContextAssemblyInput(
            message=current, history=[_message(10, "older"), _message(11, "newer")],
            replies=[_message(1, "reply point")], linked=[], anchors=[], bot_user_id=None, line_limit=2, image_limit=1,
        )

        result = assemble_context(inputs, report_receipts=["receipt"], attachment_lines=["file text"])

        self.assertEqual(
            ["[reply depth 1] [2026-04-12 20:00 UTC] user: reply point", "user: current ask\nreceipt\nfile text"],
            result.lines,
        )
        self.assertEqual(["https://cdn/a.png"], result.image_urls)
        self.assertEqual(["- image 1: current message from user"], result.image_lines)
        self.assertEqual([current.author], result.members)

    def test_collect_message_members_dedupes_authors_and_mentions(self) -> None:
        MemberA = SimpleNamespace(id=123, display_name="MemberA")
        MemberC = SimpleNamespace(id=456, display_name="MemberC")
        messages = [
            SimpleNamespace(author=MemberA, mentions=[MemberC]),
            SimpleNamespace(author=MemberC, mentions=[MemberA]),
        ]

        self.assertEqual([MemberA, MemberC], collect_message_members(messages))

    def test_clean_trigger_content(self) -> None:
        cases = [
            ("removes_bot_mentions", "<@123> hey <@!123> can you check this", [], {"bot_user_id": 123},
             "hey can you check this"),
            ("removes_named_trigger_word", "nycti, can you check this", [], {"bot_user_id": None},
             "can you check this"),
            ("preserves_name_when_subject", "What does Nycti mean?", [],
             {"bot_user_id": None, "strip_invocation_name": False}, "What does Nycti mean?"),
            ("only_removes_leading_named_invocation", "Hey Nycti, what does Nycti mean?", [],
             {"bot_user_id": None}, "what does Nycti mean?"),
            ("handles_punctuated_bot_mentions", "<@123>, what does Nycti mean?", [],
             {"bot_user_id": 123, "strip_invocation_name": False}, "what does Nycti mean?"),
            ("expands_other_user_mentions", "<@123> what about <@456>",
             [SimpleNamespace(id=123, display_name="Nycti"), SimpleNamespace(id=456, display_name="MemberB")],
             {"bot_user_id": 123}, "what about @MemberB (user_id=456)"),
        ]
        for name, content, mentions, options, expected in cases:
            with self.subTest(name):
                message = SimpleNamespace(content=content, mentions=mentions)
                self.assertEqual(clean_trigger_content(message, **options), expected)

    def test_message_has_visible_content_accepts_non_text_messages(self) -> None:
        cases = [
            ("attachment_only", SimpleNamespace(content="   ", attachments=[SimpleNamespace()])),
            ("embed_only", SimpleNamespace(
                content="   ", attachments=[],
                embeds=[SimpleNamespace(title="NVDA Earnings", description="Beat and raise")])),
        ]
        for name, message in cases:
            with self.subTest(name):
                self.assertTrue(message_has_visible_content(message))

    def test_format_message_line_rendering(self) -> None:
        cases = [
            ("attachment_placeholder_when_text_empty",
             lambda: SimpleNamespace(content="", attachments=[SimpleNamespace(), SimpleNamespace()],
                                     author=_author()),
             {}, "MemberC: [2 attachment(s)]"),
            ("embed_preview_when_text_empty",
             lambda: SimpleNamespace(content="", attachments=[], author=_author(), embeds=[SimpleNamespace(
                 title="SPX Update", description="Index closes higher",
                 provider=SimpleNamespace(name="Bloomberg"))]),
             {}, "MemberC: [embed: Bloomberg: SPX Update — Index closes higher]"),
            ("appends_embed_preview_to_text",
             lambda: SimpleNamespace(content="check this link", attachments=[], author=_author(),
                                     embeds=[SimpleNamespace(title="Cartier Tank", description="Product page")]),
             {}, "MemberC: check this link [embed: Cartier Tank — Product page]"),
            ("includes_timestamp",
             lambda: SimpleNamespace(content="check this", attachments=[], author=_author(),
                                     created_at=datetime(2026, 4, 12, 21, 5, tzinfo=timezone.utc)),
             {"include_timestamp": True}, "[2026-04-12 21:05 UTC] MemberC: check this"),
            ("expands_user_mentions",
             lambda: SimpleNamespace(content="replying to <@!456>", attachments=[], author=_author(),
                                     mentions=[SimpleNamespace(id=456, display_name="MemberB")]),
             {}, "MemberC: replying to @MemberB (user_id=456)"),
        ]
        for name, build, options, expected in cases:
            with self.subTest(name):
                self.assertEqual(format_message_line(build(), **options), expected)

    def test_format_message_line_caps_content_text_to_280_chars_by_default(self) -> None:
        message = SimpleNamespace(content="x" * 320, attachments=[], mentions=[], author=_author())
        rendered = format_message_line(message)
        self.assertTrue(rendered.startswith("MemberC: "))
        content = rendered.split("MemberC: ", 1)[1]
        self.assertEqual(len(content), 280)
        self.assertTrue(content.endswith("..."))

    def test_expand_user_mentions_uses_global_name_fallback(self) -> None:
        rendered = expand_user_mentions(
            "cc <@456>",
            [SimpleNamespace(id=456, display_name="", global_name="Garrett", name="MemberB")],
        )
        self.assertEqual(rendered, "cc @Garrett (user_id=456)")

    async def test_recent_and_history_have_no_gaps_even_with_pins_or_repeated_text(self):
        for pinned in (None, 4, 19):
            with self.subTest(pinned=pinned):
                messages = [_message(i, f"line {i}") for i in range(1, 21)]
                messages[-1].content = messages[-2].content = "same"
                channel = _FakeHistoryChannel(messages, channel_id=1)
                reference = (SimpleNamespace(message_id=pinned, channel_id=1, resolved=messages[pinned-1])
                             if pinned else None)
                source = _message(21, "question", channel, reference=reference)
                result = await _collector(_FakeBot(), context_limit=10, anchor_context_per_side=1).collect(source)
                self.assertEqual(9, len(result.message_ids))
                self.assertNotIn(source.id, result.message_ids)
                if pinned:
                    self.assertIn(pinned, result.message_ids)
                self.assertEqual(2, sum(line.endswith("same") for line in result.lines))
                older = await message_context_module.fetch_older_context_lines(
                    channel, before=source, seen_ids=result.message_ids, limit=11,
                )
                self.assertEqual(
                    [m.content for m in messages if m.id not in result.message_ids],
                    [line.partition("user: ")[2] for line in older],
                )

    async def test_search_returns_a_bounded_excerpt_at_the_match_even_in_an_already_previewed_message(self):
        content = "preamble " * 100 + "I'll bring the projector and HDMI cable."
        channel = _FakeHistoryChannel([_message(1, content)], channel_id=1)
        source = _message(2, "What else is coming?", channel)
        result = await _collector(_FakeBot()).collect(source)
        self.assertNotIn("projector", result.lines[0])
        line, = await message_context_module.fetch_older_context_lines(
            channel, before=source, seen_ids=result.message_ids, query="projector", limit=5, content_char_limit=90,
        )
        self.assertIn("projector and HDMI", line)
        self.assertLessEqual(len(line.split("user: ")[1]), 90)

    def test_image_refs_for_message_labels_sources(self) -> None:
        message = SimpleNamespace(
            attachments=[SimpleNamespace(content_type="image/png", filename="chart.png",
                                         url="https://cdn.example.com/chart.png")],
            author=_author(),
        )
        self.assertEqual(
            image_refs_for_message(message, label="current message", image_limit=3),
            [("current message from MemberC", "https://cdn.example.com/chart.png")],
        )

    def test_vision_only_reads_unrelated_images_on_visual_callback(self) -> None:
        def item(mid, content="", attached=True):
            image = SimpleNamespace(content_type="image/png", filename="chart.png", url=f"https://cdn/{mid}")
            return SimpleNamespace(id=mid, content=content, attachments=[image] if attached else [],
                                   author=SimpleNamespace(display_name="MemberA"))

        def urls(current, chain=(), links=()):
            inputs = ContextAssemblyInput(
                current, [item(2), item(1)], chain, links, [item(0)], bot_user_id=None, line_limit=5, image_limit=3,
            )
            return [url for _, url in collect_image_refs(inputs)]

        self.assertEqual([], urls(item(4, "how is MU?", False)))
        self.assertEqual(["https://cdn/2"], urls(item(4, "explain the screenshot", False)))
        self.assertEqual(["https://cdn/4", "https://cdn/3", "https://cdn/1"],
                         urls(item(4, "this picture"), [item(3)], [item(1)]))

    def test_dedupe_image_refs_dedupes_by_url_and_respects_cap(self) -> None:
        refs = [
            ("current message from MemberC", "https://cdn.example.com/a.png"),
            ("reply depth 1 from MemberC", "https://cdn.example.com/a.png"),
            ("recent context from joe", "https://cdn.example.com/b.png"),
            ("linked message from joe", "https://cdn.example.com/c.png"),
        ]
        self.assertEqual(
            dedupe_image_refs(refs, max_count=2),
            [
                ("current message from MemberC", "https://cdn.example.com/a.png"),
                ("recent context from joe", "https://cdn.example.com/b.png"),
            ],
        )

    async def test_build_message_context_keeps_reply_chain_within_limit(self) -> None:
        history = [_message(index, f"history {index}", author=_author(f"user{index}")) for index in range(10, 16)]
        replied_to = _message(1, "important older point", author=_author("MemberB"))
        current_message = _message(
            99, "<@123> reply here", _FakeHistoryChannel(history, resolved_messages={1: replied_to}),
            mentions=[BOT_MENTION], author=_author(), reference=SimpleNamespace(message_id=1, resolved=replied_to),
        )
        collector = _collector(SimpleNamespace(), context_limit=4, max_reply_chain_depth=1,
                               max_linked_message_count=0, anchor_context_per_side=1)

        result = await collector.collect(current_message)
        context_lines, image_urls, image_context_lines = result.lines, result.image_urls, result.image_lines

        self.assertEqual(len(context_lines), 4)
        self.assertIn("reply depth 1", context_lines[0])
        self.assertTrue(any("important older point" in line for line in context_lines))
        self.assertEqual(image_urls, [])
        self.assertEqual(image_context_lines, [])

    async def test_build_message_context_records_non_overlapping_stage_timings(self) -> None:
        current_message = _message(99, "<@123> profile this request", _FakeHistoryChannel([]), author=_author(id=7))
        collector = _collector(SimpleNamespace(cached_messages=[]), context_limit=4, max_reply_chain_depth=1,
                               max_linked_message_count=1, max_context_image_count=1, anchor_context_per_side=1)
        timings: dict[str, int] = {}

        await collector.collect(current_message, timing_metrics=timings)

        expected = {"ctx_recent_ms", "ctx_reply_ms", "ctx_links_ms", "ctx_anchor_ms",
                    "ctx_msg_format_ms", "ctx_discord_ms"}
        self.assertTrue(expected <= timings.keys())
        self.assertTrue(all(timings[key] >= 0 for key in expected))

    async def test_recent_history_and_reply_chain_start_concurrently(self) -> None:
        history_started = asyncio.Event()
        reply_started = asyncio.Event()
        current_message = _message(99, "current ask", SimpleNamespace(), author=_author(id=7))
        collector = _collector(SimpleNamespace(cached_messages=[]), context_limit=4, max_reply_chain_depth=1,
                               max_linked_message_count=0)

        async def fetch_history(_channel, *, before):  # type: ignore[no-untyped-def]
            history_started.set()
            await asyncio.wait_for(reply_started.wait(), timeout=1)
            return []

        async def fetch_reply_chain(_message):  # type: ignore[no-untyped-def]
            reply_started.set()
            await asyncio.wait_for(history_started.wait(), timeout=1)
            return []

        collector._fetch_context_messages = fetch_history  # type: ignore[method-assign]
        collector._collect_reply_chain_messages = fetch_reply_chain  # type: ignore[method-assign]

        context = await asyncio.wait_for(
            collector.collect(current_message), timeout=2,
        )

        self.assertTrue(history_started.is_set())
        self.assertTrue(reply_started.is_set())
        self.assertTrue(any("current ask" in line for line in context.lines))

    async def test_build_message_context_omits_recent_timestamps_and_skips_older_than_24h(self) -> None:
        old_message = _message(1, "old context", author=_author("old"),
                               created_at=datetime(2026, 4, 10, 19, 59, tzinfo=timezone.utc))
        recent_message = _message(2, "recent context", author=_author("recent"),
                                  created_at=datetime(2026, 4, 12, 19, 30, tzinfo=timezone.utc))
        current_message = _message(3, "<@123> current ask", _FakeHistoryChannel([old_message, recent_message]),
                                   mentions=[BOT_MENTION], author=_author())
        collector = _collector(SimpleNamespace(), max_reply_chain_depth=0, max_linked_message_count=0)

        context_lines = (await collector.collect(current_message)).lines

        self.assertIn("recent: recent context", context_lines)
        self.assertNotIn("old context", "\n".join(context_lines))
        self.assertFalse(any("2026-04-12" in line for line in context_lines))

    async def test_build_message_context_includes_anchor_neighbor_lines(self) -> None:
        def plain(message_id, content, name):  # type: ignore[no-untyped-def]
            return _message(message_id, content, author=_author(name))

        anchor = plain(41, "main anchor message", "MemberB")
        channel = _FakeHistoryChannel([
            plain(40, "context before anchor", "MemberA"), anchor, plain(42, "context after anchor", "MemberC"),
            plain(90, "recent one", "joe"), plain(91, "recent two", "joe"),
        ], resolved_messages={41: anchor})
        current_message = _message(99, "<@123> thoughts?", channel, mentions=[BOT_MENTION], author=_author(),
                                   reference=SimpleNamespace(message_id=41, resolved=anchor))
        collector = _collector(SimpleNamespace(), max_reply_chain_depth=1, max_linked_message_count=0,
                               anchor_context_per_side=1)

        context_lines = (await collector.collect(current_message)).lines

        self.assertTrue(any("main anchor message" in line for line in context_lines))
        self.assertTrue(any("anchor context" in line and "context before anchor" in line for line in context_lines))
        self.assertTrue(any("anchor context" in line and "context after anchor" in line for line in context_lines))
        self.assertTrue(any("recent two" in line for line in context_lines))

    async def test_recent_context_cache_and_history_selection(self) -> None:
        def full_same_channel_cache(guild):
            channel = _FakeHistoryChannel([], channel_id=10, guild=guild)
            other_channel = _FakeHistoryChannel([], channel_id=11, guild=guild)
            wrong_guild_channel = _FakeHistoryChannel([], channel_id=10, guild=SimpleNamespace(id=2))
            cached = [
                _message(3, "third", channel),
                _message(1, "first", channel),
                _message(2, "second", channel),
                _message(4, "too old", channel, created_at=datetime(2026, 4, 10, 18, 0, tzinfo=timezone.utc)),
                _message(5, "other channel", other_channel),
                _message(6, "wrong guild", wrong_guild_channel),
                _message(101, "after current", channel),
            ]
            return channel, cached

        def partial_cache(guild):
            names = ("first", "second", "third", "fourth")
            channel = _FakeHistoryChannel([_message(i, name, guild=guild) for i, name in enumerate(names, 1)],
                                          channel_id=10, guild=guild)
            return channel, [_message(5, "fifth", channel, guild=guild)]

        def cache_overlaps_history(guild):
            channel = _FakeHistoryChannel([_message(i, f"history {i}", guild=guild) for i in range(1, 6)],
                                          channel_id=10, guild=guild)
            return channel, [_message(4, "cached fourth", channel, guild=guild),
                             _message(5, "cached fifth", channel, guild=guild)]

        def history_fetch_fails(guild):
            channel = _FakeHistoryChannel([], channel_id=10, guild=guild,
                history_error=message_context_module.discord.HTTPException(
                    SimpleNamespace(status=503, reason="Unavailable", headers={}), "history unavailable"))
            return channel, [_message(5, "cached fifth", channel, guild=guild)]

        def cache_has_no_useful_message(guild):
            channel = _FakeHistoryChannel([_message(1, "first"), _message(2, "second")], channel_id=10, guild=guild)
            other_channel = _FakeHistoryChannel([], channel_id=11, guild=guild)
            return channel, [_message(3, "not this channel", other_channel)]

        cases = [
            ("full_same_channel_cache_skips_history", full_same_channel_cache, 2, [2, 3], 0, None),
            ("partial_cache_fetches_and_merges", partial_cache, 5, [1, 2, 3, 4, 5], 1, None),
            ("cache_overlap_deduplicated_with_history", cache_overlaps_history, 5, [1, 2, 3, 4, 5], 1,
             ["cached fourth", "cached fifth"]),
            ("history_failure_keeps_partial_cache", history_fetch_fails, 5, [5], 1, None),
            ("useless_cache_falls_back_to_history", cache_has_no_useful_message, 5, [1, 2], 1, None),
        ]
        for name, build, limit, expected_ids, expected_history_calls, expected_tail in cases:
            with self.subTest(name):
                guild = SimpleNamespace(id=1)
                channel, cached = build(guild)
                current = _message(100, "current", channel, guild=guild)
                collector = _collector(_FakeBot(cached_messages=cached), context_limit=limit)

                messages = await collector._fetch_context_messages(channel, before=current)

                self.assertEqual(expected_ids, [item.id for item in messages])
                self.assertEqual(expected_history_calls, channel.history_calls)
                if expected_tail is not None:
                    self.assertEqual(expected_tail, [item.content for item in messages[-len(expected_tail):]])

    async def test_reply_resolution_prefers_client_cache_then_fetches(self) -> None:
        for cached in (True, False):
            with self.subTest("client_cache_hit" if cached else "cache_miss_fetches"):
                guild = SimpleNamespace(id=1)
                referenced = _message(40, "cached reply" if cached else "fetched reply", guild=guild)
                channel = _FakeHistoryChannel([], resolved_messages={} if cached else {40: referenced},
                                              channel_id=10, guild=guild)
                referenced.channel = channel
                bot = _FakeBot(cached_messages=[referenced] if cached else None)
                current = _message(50, "reply", channel, guild=guild,
                                   reference=SimpleNamespace(message_id=40, resolved=None, cached_message=None))

                resolved = await _collector(bot)._resolve_referenced_message(current)

                self.assertIs(referenced, resolved)
                self.assertEqual(0 if cached else 1, channel.fetch_message_calls)
                if cached:
                    self.assertEqual([40], bot.get_message_calls)

    async def test_link_resolution_checks_acl_before_cache_or_fetch(self) -> None:
        cases = [
            # name, view_allowed, cached, expect_resolved, expected_fetch_calls
            ("acl_checked_then_cache_hit", True, True, True, 0),
            ("cache_miss_fetches_message", True, False, True, 1),
            ("requester_without_access_denied", False, True, False, 0),
        ]
        for name, view_allowed, cached, expect_resolved, expected_fetch_calls in cases:
            with self.subTest(name):
                guild = SimpleNamespace(id=1)
                fallback = _FakeHistoryChannel([], channel_id=10, guild=guild)
                linked = _message(80, "linked", guild=guild)
                linked_channel = _FakeHistoryChannel(
                    [], resolved_messages={} if cached else {80: linked},
                    channel_id=20, guild=guild, view_allowed=view_allowed,
                )
                linked.channel = linked_channel
                bot = _FakeBot(cached_messages=[linked] if cached else None, channels={20: linked_channel})

                resolved = await _collector(bot)._fetch_linked_message(
                    guild=guild, fallback_channel=fallback, requester=SimpleNamespace(id=7),
                    channel_id=20, message_id=80,
                )

                if expect_resolved:
                    self.assertIs(linked, resolved)
                else:
                    self.assertIsNone(resolved)
                self.assertEqual([20], bot.get_channel_calls)
                self.assertEqual(expected_fetch_calls, linked_channel.fetch_message_calls)

    async def test_retry_checks_clicker_not_original_author_for_private_link(self) -> None:
        guild = SimpleNamespace(id=1)
        channel = _FakeHistoryChannel([], channel_id=10, guild=guild)
        target = _FakeHistoryChannel([], channel_id=20, guild=guild)
        target.permissions_for = lambda member: SimpleNamespace(view_channel=member.id == 7)
        linked = _message(80, "restricted context", target, guild=guild)
        original = _message(90, "https://discord.com/channels/1/20/80", channel, guild=guild,
                            author=_author("user", id=7))
        collector = _collector(_FakeBot(cached_messages=[linked], channels={20: target}))
        owner = (await collector.collect(original)).lines
        guest = (await collector.collect(original, requester=SimpleNamespace(id=8))).lines
        self.assertIn("restricted context", "\n".join(owner))
        self.assertNotIn("restricted context", "\n".join(guest))


def _collector(bot: object, *, context_limit: int = 5, **overrides: int) -> MessageContextCollector:
    options = {"max_reply_chain_depth": 2, "max_linked_message_count": 2,
               "max_context_image_count": 0, "anchor_context_per_side": 0, **overrides}
    return MessageContextCollector(bot=bot, channel_context_limit=context_limit, **options)  # type: ignore[arg-type]


def _message(
    message_id: int,
    content: str,
    channel: object | None = None,
    *,
    created_at: datetime = NOW,
    guild: object | None = None,
    author: object | None = None,
    **fields: object,
) -> SimpleNamespace:
    """Discord-like message; `fields` override defaults such as mentions, attachments or reference."""
    values: dict[str, object] = {
        "id": message_id, "content": content, "attachments": [], "embeds": [], "mentions": [],
        "author": author or _author("user"), "created_at": created_at, "channel": channel,
        "guild": guild, "reference": None,
    }
    values.update(fields)
    return SimpleNamespace(**values)


if __name__ == "__main__":
    unittest.main()
