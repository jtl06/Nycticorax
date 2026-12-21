"""Model-facing report receipts, independent of the stored button and diagnostic format."""
from datetime import UTC, datetime
import json
from types import SimpleNamespace
import unittest

from nycti.feedback import ResponseDiagnostics
from nycti.feedback_store import ResponseDiagnosticSnapshot
from nycti.market_models import AnalysisRow, MarketAnalysis, MarketReport, QuoteRow
from nycti.market_receipts import RECEIPTS_KEY, serialize_receipts, visible_report_context
from nycti.market_reports import MarketReceipt

NOW = datetime(2026, 10, 5, 15, tzinfo=UTC)


def _expand(payload):
    reports = json.loads(payload)
    for report in reports:
        report["rows"] = [
            dict(zip(group["columns"], values, strict=True))
            for group in report.pop("groups") for values in group["rows"]
        ]
    return reports


class PublicReceiptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = SimpleNamespace(user=SimpleNamespace(id=9), diagnostics=ResponseDiagnostics())

    def _message(self, mid, stored):
        snapshot = ResponseDiagnosticSnapshot(
            captured_at=NOW, guild_id=1, channel_id=2, source_message_id=mid - 1, source_message_url="",
            source_user_id=3, prompt="private prompt", context_lines=("private history",), image_context_lines=(),
            reply_text="private reply", metrics={RECEIPTS_KEY: stored, "other": "private diagnostics"},
        )
        self.bot.diagnostics.record(snapshot, bot_message_ids=[mid])
        return SimpleNamespace(id=mid, author=self.bot.user, guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=2))

    async def test_quote_and_analysis_rows_round_trip_at_less_than_half_the_previous_size(self):
        quotes = tuple(QuoteRow(
            symbol=f"T{i}", price=102.125 + i, currency="USD", percent=-0.0123456789,
            session="overnight", basis="vs regular close", timestamp="2026-10-05T00:30:00Z",
            reference_price=105.5, regular_price=105.5, regular_percent=0.0,
            extended_price=102.125 + i, extended_percent=-0.0123456789, extended_session="overnight",
            source="private provider",
        ) for i in range(17))
        analysis = MarketAnalysis((
            AnalysisRow("T0", "USD", price=102.125, percent=-3.2, reference_price=105.5,
                        start_date="2026-09-05", end_date="2026-10-05", adjustment="split adjusted",
                        market_cap=1234567890123, reference_date="2026-09-16"),
            AnalysisRow("T1", unavailable="missing candle"),
        ), view="drawdown", period="1mo")
        stored = serialize_receipts((
            MarketReceipt(MarketReport(quotes, "overnight"), display="image"), MarketReceipt(analysis),
        ))
        message = self._message(100, stored)
        _, line = await visible_report_context(self.bot, [message], now=NOW)
        payload = line.split("] ", 1)[1]
        expected = json.loads(stored)
        self.assertEqual(expected[0]["rows"][0]["price"], 102.125)
        for report in expected:
            del report["display"]
        self.assertEqual(_expand(payload), expected)
        self.assertNotIn("private", payload)
        self.assertEqual(payload.count('"extended_price"'), 1)
        compact = json.loads(payload)
        self.assertEqual(payload, json.dumps(compact, separators=(",", ":")))
        self.assertLess(len(payload), len(json.dumps(expected)) / 2)
        # Even against minified objects the large basket should more than halve in size.
        basket = json.dumps(compact[0], separators=(",", ":"))
        baseline = json.dumps(expected[0], separators=(",", ":"))
        self.assertLess(len(basket), len(baseline) / 2)

    async def test_prior_price_is_optional_in_storage_and_exact_in_public_rows(self):
        report = MarketReport((
            QuoteRow("AAA", price=125.5, prior_price=123.456789, reference_price=120.0),
            QuoteRow("BBB", price=75.0),
            QuoteRow("CCC", price=10.0, prior_price=0.0),
        ), requested_session="latest")
        stored = serialize_receipts((MarketReceipt(report),))
        rows = json.loads(stored)[0]["rows"]
        self.assertEqual(rows[0]["prior_price"], 123.456789)
        self.assertNotIn("prior_price", rows[1])
        self.assertIsNone(rows[1]["reference_price"])
        self.assertEqual(rows[2]["prior_price"], 0.0)
        _, line = await visible_report_context(self.bot, [self._message(100, stored)], now=NOW)
        self.assertEqual(_expand(line.split("] ", 1)[1])[0]["rows"], rows)

    async def test_legacy_mixed_shapes_preserve_absence_null_order_and_privacy(self):
        rows = [
            {"symbol": "AAA", "price": None, "unavailable": "no quote"},
            {"price": 0, "unavailable": "", "symbol": "BBB"},
            {"symbol": "CCC", "unavailable": "no quote"},
            {"symbol": "DDD", "price": None, "unavailable": "no quote"},
        ]
        stored = json.dumps([{
            "rows": [dict(row, source="private provider", extra="private text") for row in rows],
            "watchlist": ["private default"], "prompt": "private request",
        }])
        _, line = await visible_report_context(self.bot, [self._message(100, stored)], now=NOW)
        payload = line.split("] ", 1)[1]
        self.assertNotIn("private", line)
        self.assertEqual([len(group["rows"]) for group in json.loads(payload)[0]["groups"]], [2, 1, 1])
        self.assertEqual(_expand(payload), [{
            "requested_symbols": ["AAA", "BBB", "CCC", "DDD"], "requested_session": None,
            "view": "quotes", "period": "", "rows": rows,
        }])

    async def test_message_scope_labels_and_basket_limits_survive_compaction(self):
        def message(mid, price):
            return self._message(mid, json.dumps([{
                "requested_symbols": ["private default"], "requested_session": "regular",
                "rows": [{"symbol": f"T{i}", "price": price} for i in range(41)],
            }]))

        current, previous = message(202, 105.75), message(200, 101.25)
        other_guild, other_channel, imitation = message(301, 1), message(302, 2), message(303, 3)
        other_guild.guild.id = other_channel.channel.id = 99
        imitation.author = SimpleNamespace(id=88)
        covered = {}
        lines = await visible_report_context(
            self.bot, [other_guild, other_channel, imitation, previous, current, previous],
            now=NOW, report_baskets=covered,
        )
        self.assertEqual(covered, {200: (), 202: ()})  # Capped previews cannot be copied.
        self.assertEqual(len(lines), 3)
        for line, mid, price in zip(lines[1:], (200, 202), (101.25, 105.75), strict=True):
            prefix, payload = line.split("] ", 1)
            self.assertEqual(prefix, f"[public market report receipt message_id={mid}")
            report, = _expand(payload)
            self.assertEqual(report["requested_symbols"], [f"T{i}" for i in range(40)])
            self.assertEqual(report["requested_session"], "regular")
            self.assertEqual(report["rows"], [{"symbol": f"T{i}", "price": price} for i in range(40)])
