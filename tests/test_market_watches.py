from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import select

from db_fakes import DatabaseCase
from nycti.db.models import MarketWatch
from nycti.market_monitor import alert_match, check_starting_quote, poll_market_watches
from nycti.market_watches import WatchTerms, leaderboard, personal_watches, save_watch
from nycti.twelvedata.models import TwelveDataTimeSeries, TwelveDataTimeSeriesPoint
from nycti.yahoo.models import YahooMarketSnapshot
from nycti_benchmarks.simulation import simulate_market_watches

NOW = datetime(2026, 7, 9, 13, tzinfo=timezone.utc)
WHO = dict(guild_id=11, channel_id=22, user_id=33)
SNAP = YahooMarketSnapshot("ACME", currency="USD", regular_price=100, regular_previous_close=98,
                            regular_timestamp=int(NOW.timestamp()))


class MarketWatchesTests(DatabaseCase):
    async def test_mock_discord_proposal_owner_limit_resolution_and_dedup(self):
        checks = await simulate_market_watches()
        self.assertTrue(all(checks.values()), checks)

    async def test_reject_invalid_thresholds_dates_and_free_wins(self):
        for kind, comp, threshold, end in (
            ("price", "either", "100", None), ("price", "above", "-3", None),
            ("move", "either", "0", None), ("price", "above", "nan", None),
            ("prediction", "above", "1e20", "2026-07-10"), ("prediction", "above", "111", None),
            ("prediction", "above", "103", "2026-07-08"), ("price", "above", "200", "2034-07-09"),
        ):
            with self.subTest(kind=kind, threshold=threshold, end=end), self.assertRaises(ValueError):
                WatchTerms.build(kind, "ACME", comp, threshold, end, NOW)
        terms = WatchTerms.build("prediction", "ACME", "at_least", "100", "2026-07-09", NOW)
        provider = SimpleNamespace(get_market_snapshot=AsyncMock(return_value=SNAP))
        self.assertIn("already meets", await check_starting_quote(provider, terms, now=NOW))
        with self.assertRaises(ValueError):
            terms.validate(NOW + timedelta(minutes=30))  # the session is already underway

    async def test_fresh_usd_matching_only_with_exact_comparison_and_session(self):
        row = MarketWatch(symbol="ACME", comparison="below", target="100", kind="price",
                          created_at=NOW - timedelta(minutes=1))
        self.assertFalse(alert_match(row, SNAP, NOW))
        row.comparison = "at_most"
        self.assertTrue(alert_match(row, SNAP, NOW))
        for snap in (None, replace(SNAP, currency="EUR"), replace(SNAP, regular_price=float("inf")),
                     replace(SNAP, symbol="OTHER"), replace(SNAP, regular_timestamp=int(NOW.timestamp())-70),
                     replace(SNAP, regular_timestamp=int(NOW.timestamp())+1)):
            self.assertFalse(alert_match(row, snap, NOW))
        self.assertFalse(alert_match(row, SNAP, NOW + timedelta(minutes=11)))
        overnight = replace(SNAP, regular_price=110, extended_timestamp=int(NOW.timestamp())+10,
                            extended_session="overnight", extended_price=90)
        self.assertIn("overnight", alert_match(row, overnight, NOW + timedelta(minutes=1)))
        row.kind, row.target = "move", "-3"
        self.assertFalse(alert_match(row, overnight, NOW + timedelta(minutes=1)))

    async def test_duplicate_cancel_scope_and_no_reads_when_idle(self):
        terms = WatchTerms.build("price", "$acme", "below", "99.00", None, NOW)
        self.assertIn("#1", await save_watch(self.database, terms, now=NOW, **WHO))
        self.assertIn("already active", await save_watch(self.database, replace(terms, target="99"), now=NOW, **WHO))
        for change in (dict(user_id=4), dict(guild_id=12), dict(channel_id=23)):
            self.assertIn("No cancellable", await personal_watches(self.database, now=NOW, cancel=1, **(WHO | change)))
        self.assertIn("Cancelled", await personal_watches(self.database, now=NOW, cancel=1, **WHO))
        actions = SimpleNamespace(database=self.database, yahoo=AsyncMock())
        await poll_market_watches(actions, guild_id=11, now=NOW)
        actions.yahoo.get_market_snapshot.assert_not_awaited()
        actions.yahoo.get_price_history.assert_not_awaited()

    async def test_cancel_during_fetch_and_revoked_channel_never_ping(self):
        async def read(symbol):
            await personal_watches(self.database, now=NOW, cancel=1, **WHO)
            return replace(SNAP, regular_timestamp=int(NOW.timestamp()) + 50)

        for amount in ("95", "97"):
            await save_watch(self.database, WatchTerms.build("price", "ACME", "above", amount, None, NOW),
                             now=NOW, **WHO)
        actions = SimpleNamespace(database=self.database, yahoo=SimpleNamespace(get_market_snapshot=read),
                                  authorized_channel=AsyncMock(return_value=None))
        await poll_market_watches(actions, guild_id=11, now=NOW + timedelta(minutes=1))
        actions.authorized_channel.assert_awaited_once_with(11, 22, 33)
        async with self.database.session() as db:
            self.assertEqual("cancelled", (await db.get(MarketWatch, 1)).status)

    async def test_gap_after_restart_is_never_a_loss_and_outside_window_never_a_hit(self):
        async def history(symbol, **kwargs):
            dates = [8, 9, 10, 13] if symbol == "SPY" else [8, 10, 13]
            points = [TwelveDataTimeSeriesPoint(f"2026-07-{n:02d}", high=140 if n in (8, 13) else 105,
                                               low=99, close=103) for n in dates]
            return TwelveDataTimeSeries(symbol, None, None, None, "USD", "1day", points)

        terms = WatchTerms.build("prediction", "ACME", "at_least", "120", "2026-07-10", NOW)
        await save_watch(self.database, terms, now=NOW, **WHO)
        self.assertIn("No cancellable", await personal_watches(self.database, now=NOW, cancel=1, **WHO))
        channel = SimpleNamespace(send=AsyncMock())
        actions = SimpleNamespace(database=self.database, yahoo=SimpleNamespace(get_price_history=history),
                                  authorized_channel=AsyncMock(return_value=channel))
        await poll_market_watches(actions, guild_id=11, now=NOW + timedelta(days=5))
        self.assertIn("1 open", await leaderboard(self.database, guild_id=11, channel_id=22))
        channel.send.assert_not_awaited()
        await poll_market_watches(actions, guild_id=11, now=NOW + timedelta(days=10))
        async with self.database.session() as db:
            self.assertEqual("void", await db.scalar(select(MarketWatch.status)))
        channel.send.assert_awaited_once()
        self.assertIn("no points", channel.send.await_args.args[0])
