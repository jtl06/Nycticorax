from dataclasses import replace
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from nycti.discord.reply_delivery import send_message_reply_chunks
from nycti.market_report_images import (
    COLOR_LIMIT_PERCENT, GREEN, RED, NEUTRAL, ROW_HEIGHT, TOP, WIDTH, STICKER_SIZE, STICKER_OPACITY, STICKER_ANGLES,
    change_color, render_receipt_images, render_market_report_images,
    extreme_move_sticker,
)
from nycti.market_data import select_quote_row
from nycti.market_models import AnalysisRow, MarketAnalysis, MarketReport, QuoteRow
from nycti.market_reports import MarketReceipt, render_market_report
from nycti.yahoo.models import YahooMarketSnapshot
from nycti.context_assembly import ContextAssemblyInput, collect_image_refs


def sample_report():
    return MarketReport((
        QuoteRow("AAA", 85, "USD", -15, "regular", "vs prev close", reference_price=100),
        QuoteRow("BBB", 98, "USD", -2, "regular", "vs prev close", reference_price=100),
        QuoteRow("CCC", 118, "USD", 18, "after-hours", "vs regular close", reference_price=100),
        QuoteRow("DDD", unavailable="no usable quote"),
    ), "latest")


def receipts(report, display="image"):
    return (MarketReceipt(report, display),)


class MarketReportImageTests(unittest.TestCase):
    def test_return_charts_show_the_actual_prices_dates_and_unclipped_moves(self):
        from PIL import ImageDraw

        original = ImageDraw.ImageDraw.text
        labels = []

        def record(draw, position, text, **kwargs):
            labels.append(text)
            return original(draw, position, text, **kwargs)

        first = AnalysisRow("AAA", "USD", 315, 215, 100, "2025-12-31", "2026-12-18")
        second = replace(first, symbol="BBB", price=90, percent=-10, end_date="2026-12-17")
        report = MarketAnalysis((first, second, AnalysisRow("NEW", unavailable="no anchor")), "performance", "ytd")
        with patch.object(ImageDraw.ImageDraw, "text", record):
            result = render_receipt_images("Commentary.", receipts(report))
        self.assertEqual("Commentary.", result.text)
        self.assertTrue({"Watchlist: YTD price returns", "$100.00", "$315.00", "+215.00%", "-10.00%",
                         "2026-12-17", "2026-12-18", "N/A"}.issubset(labels))
        with Image.open(BytesIO(result.images[0].data)) as image:
            self.assertEqual([GREEN, change_color(-10), NEUTRAL],
                             [image.getpixel((WIDTH - 30, TOP + i * ROW_HEIGHT + 2)) for i in range(3)])

        high = replace(second, reference_date="2026-03-10")
        drawdown = MarketAnalysis((high,), "drawdown", "ytd")
        labels.clear()
        with patch.object(ImageDraw.ImageDraw, "text", record):
            render_receipt_images("", receipts(drawdown))
        self.assertTrue({"Range high", "2026-03-10", "Drawdown"}.issubset(labels))
        self.assertNotIn("AH / Overnight / Pre", labels)
        valuation = MarketAnalysis((AnalysisRow("AAA", "USD", market_cap=5e9),), "valuation", "1mo")
        result = render_receipt_images("", receipts(valuation))
        self.assertFalse(result.images)
        self.assertIn("USD 5.00B", result.text)

    def test_refresh_separates_comparable_moves_from_daily_and_extended_changes(self):
        receipt = MarketReceipt(sample_report(), "image")
        previous = {"rows": [
            {"symbol": "BBB", "price": 0, "currency": "USD", "session": "regular"},
            {"symbol": "AAA", "price": 80, "currency": "USD", "session": "regular"},
            {"symbol": "CCC", "price": 115, "currency": "USD", "session": "overnight"},
            {"symbol": "DDD", "price": 200, "currency": "USD", "session": "regular"},
        ]}
        refreshed = receipt.compared_to(previous)
        self.assertEqual([6.25, None, None, None], [r.since_check for r in refreshed.report.rows])
        self.assertIn("-15.00% vs prev close $100.00 | regular | +6.25% since last check", refreshed.text)
        self.assertNotIn("since last check", receipt.text)
        self.assertEqual(receipt, receipt.compared_to({"view": "drawdown", **previous}))
        output = render_receipt_images("", (refreshed,))
        self.assertEqual("", output.text)
        with Image.open(BytesIO(output.images[0].data)) as img:
            self.assertGreater(img.width, WIDTH)
            self.assertEqual(change_color(6.25), img.getpixel((WIDTH, TOP + 2)))
            self.assertEqual(NEUTRAL, img.getpixel((WIDTH, TOP + ROW_HEIGHT + 2)))

    def test_sticker_rotation_changes_per_render_not_cached_with_asset(self):
        for percent in (-30, 30):
            with patch("nycti.market_report_images.random.choice", side_effect=[-22, 22]) as choose:
                left = extreme_move_sticker(percent)
                right = extreme_move_sticker(percent)
            self.assertEqual(2, choose.call_count)
            choose.assert_called_with(STICKER_ANGLES)
            self.assertNotEqual(left.tobytes(), right.tobytes())
        self.assertTrue(all(8 <= abs(angle) <= 22 for angle in STICKER_ANGLES))

    def test_provider_selection_retains_both_sessions_and_distinct_bases(self):
        now = datetime(2026, 11, 5, 23, tzinfo=timezone.utc)
        snapshot = YahooMarketSnapshot("AAA", currency="USD", market_state="POST",
            regular_price=100, regular_previous_close=125,
            regular_timestamp=int(now.timestamp()) - 7200,
            extended_price=102, extended_session="post",
            extended_timestamp=int(now.timestamp()) - 60)
        row = select_quote_row("AAA", None, snapshot, requested_session="latest", now=now)
        self.assertEqual(102, row.price)
        self.assertEqual(100, row.regular_price)
        self.assertAlmostEqual(-20, row.regular_percent)
        self.assertAlmostEqual(2, row.extended_percent)
        self.assertEqual("after-hours", row.extended_session)
        stale = replace(snapshot, extended_timestamp=int(now.timestamp()) - 20 * 3600)
        stale_row = select_quote_row("AAA", None, stale, requested_session="latest", now=now)
        self.assertIsNone(stale_row.extended_price)
        self.assertEqual(100, stale_row.regular_price)

    def test_extreme_moves_get_tilted_stickers_without_changing_thresholds(self):
        for value in (None, 0, -25, 25, float("nan")):
            self.assertIsNone(extreme_move_sticker(value))
        for value in (-25.01, 25.01):
            sticker = extreme_move_sticker(value)
            self.assertEqual((STICKER_SIZE, STICKER_SIZE), sticker.size)
            self.assertGreater(STICKER_SIZE, 3 * ROW_HEIGHT)
            self.assertEqual("RGBA", sticker.mode)
            self.assertIsNotNone(sticker.getbbox())
            self.assertEqual(0, sticker.getpixel((0, 0))[3])
            self.assertLessEqual(sticker.getchannel("A").getextrema()[1], round(255 * STICKER_OPACITY))
        self.assertNotEqual(extreme_move_sticker(-30).tobytes(), extreme_move_sticker(30).tobytes())

    def test_continuous_scale_caps_color_not_numeric_values(self):
        self.assertEqual(15, COLOR_LIMIT_PERCENT)
        for value, color in ((-15, RED), (-90, RED), (15, GREEN), (90, GREEN),
                             (0, NEUTRAL), (None, NEUTRAL), (float("nan"), NEUTRAL)):
            with self.subTest(value=value):
                self.assertEqual(color, change_color(value))
        self.assertLess(change_color(-1)[0], change_color(-5)[0])
        self.assertLess(change_color(-5)[0], change_color(-15)[0])

    def test_render_is_deterministic_and_colored_with_missing_rows(self):
        report = sample_report()
        a = render_market_report_images(report)[0]
        b = render_market_report_images(report)[0]
        self.assertEqual(a.data, b.data)
        image = Image.open(BytesIO(a.data))
        self.assertEqual((WIDTH, TOP + 4 * ROW_HEIGHT + 16), image.size)
        self.assertEqual(RED, image.getpixel((132, TOP + 2)))
        self.assertEqual(change_color(-2), image.getpixel((132, TOP + ROW_HEIGHT + 2)))
        self.assertEqual(GREEN, image.getpixel((412, TOP + 2 * ROW_HEIGHT + 2)))
        self.assertEqual(NEUTRAL, image.getpixel((412, TOP + 3 * ROW_HEIGHT + 2)))
        drawn = []
        from PIL import ImageDraw
        original = ImageDraw.ImageDraw.text

        def record(draw, position, text, **kwargs):
            drawn.append(text)
            return original(draw, position, text, **kwargs)

        with patch.object(ImageDraw.ImageDraw, "text", record):
            render_market_report_images(report)
        self.assertIn("+18.00%", drawn)  # Never clamp the displayed return to 15%.
        self.assertIn("vs prev close", drawn)
        self.assertTrue(any(text.startswith("AH vs close") for text in drawn))
        self.assertFalse(any("Color intensity" in text for text in drawn))

    def test_40_rows_paginate_without_losing_scope(self):
        report = MarketReport(tuple(replace(sample_report().rows[0], symbol=f"T{i}") for i in range(40)), "regular")
        images = render_market_report_images(report)
        self.assertEqual(2, len(images))
        self.assertTrue(all(Image.open(BytesIO(image.data)).height == TOP + 20 * ROW_HEIGHT + 16 for image in images))

    def test_both_sessions_survive_receipt_roundtrip_with_independent_colors(self):
        report = MarketReport((QuoteRow("AAA", 102, "USD", 2, "after-hours", "vs regular close",
            reference_price=100, regular_price=100, regular_percent=-5,
            extended_price=102, extended_percent=2, extended_session="after-hours"),), "latest")
        result = render_receipt_images("", receipts(report))
        self.assertEqual("", result.text)
        image = Image.open(BytesIO(result.images[0].data))
        self.assertEqual(change_color(-5), image.getpixel((132, TOP + 2)))
        self.assertEqual(change_color(2), image.getpixel((412, TOP + 2)))

    def test_only_exact_authoritative_reports_become_images(self):
        report = sample_report()
        text = render_market_report(report)
        result = render_receipt_images("Extra analysis stays here.", ("Saved.", *receipts(report)))
        self.assertEqual("Saved.\n\nExtra analysis stays here.", result.text)
        self.assertEqual(1, len(result.images))
        # Model output alone never authorizes an attachment, even an exact echo.
        for narrative in (text, text.replace("$85.00", "$86.00")):
            untouched = render_receipt_images(narrative, ())
            self.assertEqual(narrative, untouched.text)
            self.assertFalse(untouched.images)
            echoed = render_receipt_images(narrative, receipts(report))
            self.assertEqual(1, len(echoed.images))
            self.assertEqual(narrative, echoed.text)
        explicit = render_receipt_images("", receipts(report, "text"))
        self.assertEqual(text, explicit.text)
        self.assertFalse(explicit.images)

    def test_receipt_avoids_vision_for_own_chart_not_other_images(self):
        bot = SimpleNamespace(user=SimpleNamespace(id=9, display_name="Nycti"))
        attachment = SimpleNamespace(url="https://example.invalid/chart.png", filename="nycti-watchlist-1-1.png", content_type="image/png")
        own = SimpleNamespace(id=100, author=bot.user, attachments=[attachment], embeds=[])
        current = SimpleNamespace(id=101, content="explain this chart",
                                  author=SimpleNamespace(id=3, display_name="User"), attachments=[], embeds=[])
        inputs = ContextAssemblyInput(current, [own], [], [], [], bot_user_id=9, line_limit=5, image_limit=3)
        self.assertFalse(collect_image_refs(inputs, covered_report_ids={100}))
        self.assertTrue(collect_image_refs(inputs))  # No receipt: keep the image as evidence.
        own.author = current.author
        self.assertTrue(collect_image_refs(inputs, covered_report_ids={100}))


class MarketReportImageDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_image_reply_has_no_duplicate_price_text_and_resolves_progress(self):
        report = sample_report()
        sent = SimpleNamespace(id=10)
        message = SimpleNamespace(reply=AsyncMock(return_value=sent), channel=SimpleNamespace(send=AsyncMock()))
        progress_message = SimpleNamespace(delete=AsyncMock(), edit=AsyncMock(return_value=sent))
        progress = SimpleNamespace(mark_resolved=Mock())
        result = await send_message_reply_chunks(SimpleNamespace(), message, "",
            receipts=receipts(report), progress_message=progress_message, progress=progress)
        self.assertTrue(result.complete)
        self.assertEqual(result.messages, (sent,))
        kwargs = progress_message.edit.await_args.kwargs
        self.assertEqual(1, len(kwargs["attachments"]))
        self.assertIsNone(kwargs["content"])
        self.assertTrue(kwargs["attachments"][0].filename.startswith("nycti-watchlist-"))
        progress_message.delete.assert_not_awaited()
        message.reply.assert_not_awaited()
        progress.mark_resolved.assert_called_once()

    async def test_render_failure_and_missing_attachment_permission_keep_text(self):
        report = sample_report()
        for allowed in (True, False):
            message = SimpleNamespace(reply=AsyncMock(), guild=SimpleNamespace(me=object()),
                channel=SimpleNamespace(send=AsyncMock(), permissions_for=lambda _: SimpleNamespace(attach_files=allowed)))
            with patch("nycti.discord.reply_delivery.render_receipt_images", side_effect=ValueError("renderer unavailable")):
                result = await send_message_reply_chunks(SimpleNamespace(), message, "",
                    receipts=receipts(report))
            self.assertTrue(result.complete)
            self.assertIn("Quotes:", message.reply.await_args.args[0])
            self.assertEqual([], message.reply.await_args.kwargs["files"])
