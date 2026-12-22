"""One market read per symbol, no model calls and no database transaction during network I/O."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import logging

import discord
from sqlalchemy import select, update

from nycti.db.models import MarketWatch
from nycti.discord.rate_limits import DISCORD_OUTBOUND_CIRCUIT_BREAKER
from nycti.market_data import extended_row, fetch_quote_inputs, market_batch
from nycti.market_models import finite_number
from nycti.market_watches import ET, OPERATORS, WatchTerms, terms_for
from nycti.yahoo.models import YahooMarketSnapshot

LOGGER = logging.getLogger(__name__)
POLL_SECONDS = 300


def _valid(snapshot: YahooMarketSnapshot | None, symbol: str, now: datetime) -> bool:
    return bool(snapshot and snapshot.symbol.upper() == symbol and snapshot.currency == "USD"
                and snapshot.timezone_name in (None, "America/New_York", "US/Eastern")
                and finite_number(snapshot.regular_price) and snapshot.regular_price > 0
                and finite_number(snapshot.regular_timestamp)
                and 0 <= now.timestamp() - snapshot.regular_timestamp <= 7 * 86400)


async def check_starting_quote(yahoo, terms: WatchTerms, *, now: datetime) -> str:
    data = await fetch_quote_inputs(terms.symbol, primary=None, yahoo=yahoo, timeout=5)
    snap = data.yahoo
    if not snap or not _valid(snap, terms.symbol, now):
        return "Watch not saved: I couldn't verify a recent US dollar quote for that ticker."
    if terms.kind == "prediction" and OPERATORS[terms.comparison](Decimal(str(snap.regular_price)), Decimal(terms.target)):
        return "Prediction not saved: the last regular price already meets that target."
    return ""


def alert_match(watch: MarketWatch, snap: YahooMarketSnapshot | None, now: datetime) -> str:
    if not snap or not _valid(snap, watch.symbol, now):
        return ""
    price, stamp, session = snap.regular_price, snap.regular_timestamp, "regular"
    extended = extended_row(watch.symbol, snap, now)
    if watch.kind == "price" and extended:
        price, stamp, session = extended.price, snap.extended_timestamp, extended.session
    if (not price or not stamp or stamp < watch.created_at.timestamp()
            or not 0 <= now.timestamp() - stamp <= 2 * POLL_SECONDS):
        return ""
    value = Decimal(str(price))
    detail = f"${price:,.4f}".rstrip("0").rstrip(".") + f" ({session})"
    if watch.kind == "move":
        base = snap.regular_previous_close
        if not finite_number(base) or base <= 0:
            return ""
        value = (value / Decimal(str(base)) - 1) * 100
        detail += f" {value:+.2f}% vs previous close"
        if watch.comparison == "either":
            value = abs(value)
    return detail if OPERATORS[watch.comparison](value, Decimal(watch.target)) else ""


async def _alerts(yahoo, watches: list[MarketWatch], now: datetime) -> dict[int, tuple[str, str]]:
    async def read(symbol: str, timeout: float):
        inputs = await fetch_quote_inputs(symbol, primary=None, yahoo=yahoo, timeout=timeout)
        return symbol, inputs.yahoo

    quotes = dict(await market_batch((w.symbol for w in watches), read, concurrency=4, timeout=25,
                                     unavailable=lambda s, _: (s, None)))
    return {w.id: ("hit", detail) for w in watches if (detail := alert_match(w, quotes[w.symbol], now))}


Bars = dict[date, tuple[float, float]]


async def _predictions(yahoo, watches: list[MarketWatch], day: date) -> dict[int, tuple[str, str]]:
    """Re-read the whole eligible interval after restarts; only score completed sessions."""
    if not watches:
        return {}
    start = min(w.start_day for w in watches)

    async def history(symbol: str, _: float) -> tuple[str, Bars]:
        series = await yahoo.get_price_history(symbol, interval="1day", outputsize=400,
                                               start_date=start.isoformat(), end_date=day.isoformat())
        bars: Bars = {}
        if series.symbol != symbol or series.interval != "1day" or series.currency != "USD":
            return symbol, {}
        for point in series.values:
            stamp = date.fromisoformat(point.datetime[:10])
            if (not finite_number(point.low) or not finite_number(point.high)
                    or not 0 < point.low <= point.high or stamp in bars):
                return symbol, {}
            if start <= stamp <= day:
                bars[stamp] = (point.low, point.high)
        return symbol, bars

    series = dict(await market_batch(["SPY", *(w.symbol for w in watches)], history, concurrency=3, timeout=45,
                                     unavailable=lambda s, _: (s, {})))
    results: dict[int, tuple[str, str]] = {}
    for w in watches:
        # A missing ticker bar on a known trading day is not evidence of a miss.
        bars = series[w.symbol]
        sessions = {d for d in series["SPY"] if w.start_day <= d <= w.through}
        high = w.comparison in ("above", "at_least")
        observed = {d for d in bars if w.start_day <= d <= w.through}
        for stamp in sorted(observed):
            value = bars[stamp][1 if high else 0]
            if OPERATORS[w.comparison](Decimal(str(value)), Decimal(w.target)):
                results[w.id] = ("hit", f"{stamp} {'high' if high else 'low'} ${value:,.2f}")
                break
        else:
            if sessions and max(series["SPY"]) >= w.through and sessions == observed:
                results[w.id] = ("miss", "target not reached")
            elif day >= w.through + timedelta(days=7):
                results[w.id] = ("void", "incomplete history; no points")
    return results


async def poll_market_watches(actions, *, guild_id: int | None, now: datetime | None = None) -> None:
    if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open or actions.yahoo is None:
        return
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(ET)
    today = local.date()
    closed = today if local.time() >= time(17) else today - timedelta(days=1)
    query = select(MarketWatch).where(MarketWatch.status == "open")
    if guild_id is not None:
        query = query.where(MarketWatch.guild_id == guild_id)
    async with actions.database.session() as db:
        watches = (await db.scalars(query)).all()
    if not watches:
        return
    regular = local.weekday() < 5 and time(9, 30) <= local.time() <= time(16, 10)
    alerts = [w for w in watches if w.through >= today and (w.kind == "price" or (w.kind == "move" and regular))]
    picks = [w for w in watches if w.kind == "prediction" and w.start_day <= closed
             and (not w.checked_day or w.checked_day < closed)]
    results = {w.id: ("expired", "") for w in watches if w.kind != "prediction" and w.through < today}
    results.update(await _alerts(actions.yahoo, alerts, now))
    results.update(await _predictions(actions.yahoo, picks, closed))

    # Claim each resolution atomically before delivery. A concurrent cancel or
    # second poll wins only once, even if Discord loses the acknowledgement.
    notices: dict[tuple[int, int, int], list[str]] = {}
    if results or picks:
        async with actions.database.session_factory.begin() as db:
            if picks:
                await db.execute(update(MarketWatch).where(
                    MarketWatch.id.in_([w.id for w in picks]), MarketWatch.status == "open",
                ).values(checked_day=closed))
            for w in watches:
                if w.id not in results:
                    continue
                state, detail = results[w.id]
                claimed = await db.scalar(update(MarketWatch).where(
                    MarketWatch.id == w.id, MarketWatch.status == "open",
                ).values(status=state, result=detail, resolved_at=now).returning(MarketWatch.id))
                if claimed and detail:
                    title = f"Prediction {state}" if w.kind == "prediction" else "Alert"
                    notices.setdefault((w.guild_id, w.channel_id, w.user_id), []).append(
                        f"{title} #{w.id}: {terms_for(w).describe()} | {detail}")
    for (guild, channel_id, user), lines in notices.items():
        channel = await actions.authorized_channel(guild, channel_id, user)
        if channel is None or DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
            continue
        try:
            await channel.send(f"<@{user}> " + "\n".join(lines), allowed_mentions=discord.AllowedMentions(
                users=[discord.Object(id=user)], everyone=False, roles=False, replied_user=False))
        except discord.HTTPException as exc:
            DISCORD_OUTBOUND_CIRCUIT_BREAKER.record_exception(exc)
            LOGGER.warning("Market notification delivery unverified; not repeating a possible ping.")
