"""Exact terms common to the confirmation preview, persistence and market checks."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import operator
import re
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from nycti.db.models import MarketWatch

ET = ZoneInfo("America/New_York")
WATCH_KINDS = ("price", "move", "prediction")
OPERATORS = {"above": operator.gt, "below": operator.lt, "at_least": operator.ge,
             "at_most": operator.le, "either": operator.ge}
MAX_USER_WATCHES = 10
_DECIMAL = re.compile(r"-?[0-9]{1,8}(?:\.[0-9]{1,4})?")


def _first_day(kind: str, local: datetime) -> date:
    day = local.date()
    if kind == "prediction":
        if local.time() >= time(9, 30):
            day += timedelta(days=1)
        if day.weekday() >= 5:
            day += timedelta(days=7 - day.weekday())
    return day


@dataclass(frozen=True, slots=True)
class WatchTerms:
    kind: str
    symbol: str
    comparison: str
    target: str
    start_day: date
    through: date

    @classmethod
    def build(cls, kind: str, symbol: str, comparison: str, target: str, through: str | None,
              now: datetime) -> WatchTerms:
        local = now.astimezone(ET)
        start = _first_day(kind, local)
        if kind == "prediction" and not through:
            raise ValueError("Ask for a prediction deadline.")
        if not _DECIMAL.fullmatch(target):
            raise ValueError("Use a decimal threshold with at most four decimal places.")
        value = format(Decimal(target).normalize(), "f")
        end = date.fromisoformat(through) if through else start + timedelta(days=30)
        terms = cls(kind, symbol.strip().upper().removeprefix("$"), comparison, value, start, end)
        terms.validate(now)
        return terms

    def validate(self, now: datetime) -> None:
        if self.kind not in WATCH_KINDS or self.comparison not in OPERATORS:
            raise ValueError("Unknown market condition.")
        if not re.fullmatch(r"[A-Z][A-Z0-9]{0,8}(?:-[A-Z])?", self.symbol):
            raise ValueError("Use a US ticker.")
        if not _DECIMAL.fullmatch(self.target):
            raise ValueError("Invalid target.")
        value = Decimal(self.target)
        if self.kind == "move":
            if not 0 < abs(value) <= 1000 or (self.comparison == "either" and value < 0):
                raise ValueError("Use a nonzero move percentage, positive for either direction.")
        elif self.comparison == "either" or value <= 0:
            raise ValueError("Use a positive USD price and specify the direction.")
        local = now.astimezone(ET)
        expected = _first_day(self.kind, local)
        if self.start_day != expected or not self.start_day <= self.through <= local.date() + timedelta(days=365):
            raise ValueError("Ask again with a valid deadline within one year, after the first eligible session starts.")

    def describe(self) -> str:
        unit = self.target + "%" if self.kind == "move" else "$" + self.target
        comparison = self.comparison.replace("_", " ") if self.comparison != "either" else "up or down at least"
        return f"{self.symbol} {comparison} {unit} through {self.through} ET"

    def preview(self) -> str:
        if self.kind == "prediction":
            return (f"Prediction: {self.describe()}\nRegular-session highs/lows from {self.start_day} ET. "
                    "Locked on confirmation. Result posted here and scored on this channel's leaderboard. No money.")
        basis = "regular session vs previous close" if self.kind == "move" else "latest USD print, including extended"
        return f"One-time alert: {self.describe()}\nPing you here on a matching 5-minute check ({basis})."


def terms_for(row: MarketWatch) -> WatchTerms:
    return WatchTerms(row.kind, row.symbol, row.comparison, row.target, row.start_day, row.through)


async def save_watch(database, terms: WatchTerms, *, guild_id: int, channel_id: int, user_id: int,
                     now: datetime) -> str:
    terms.validate(now)
    row = MarketWatch(guild_id=guild_id, channel_id=channel_id, user_id=user_id, created_at=now,
                      kind=terms.kind, symbol=terms.symbol, comparison=terms.comparison, target=terms.target,
                      start_day=terms.start_day, through=terms.through)
    try:
        async with database.session_factory.begin() as db:
            active = select(func.count()).select_from(MarketWatch).where(
                MarketWatch.guild_id == guild_id, MarketWatch.status == "open")
            if (await db.scalar(active.where(MarketWatch.user_id == user_id)) or 0) >= MAX_USER_WATCHES:
                return f"You already have {MAX_USER_WATCHES} active watches. Check /alerts first."
            if (await db.scalar(active) or 0) >= 40:
                return "This server already has 40 active watches."
            db.add(row)
            await db.flush()
    except IntegrityError:
        return "That condition or a prediction for that ticker is already active. Check /alerts."
    label = "Prediction locked" if terms.kind == "prediction" else "Alert saved"
    return f"{label} #{row.id}: {terms.describe()}."


async def personal_watches(database, *, guild_id: int, channel_id: int, user_id: int,
                           cancel: int | None = None, now: datetime) -> str:
    where = (MarketWatch.guild_id == guild_id, MarketWatch.channel_id == channel_id,
             MarketWatch.user_id == user_id, MarketWatch.status == "open")
    async with database.session_factory.begin() as db:
        if cancel is not None:
            removed = await db.scalar(update(MarketWatch).where(
                *where, MarketWatch.id == cancel, MarketWatch.kind != "prediction",
            ).values(status="cancelled", resolved_at=now).returning(MarketWatch.id))
            return f"Cancelled alert #{removed}." if removed else "No cancellable alert of yours here with that ID."
        rows = (await db.scalars(select(MarketWatch).where(*where).order_by(MarketWatch.id))).all()
    return "\n".join(f"#{r.id} {r.kind}: {terms_for(r).describe()}" for r in rows) or "No active watches here."


async def leaderboard(database, *, guild_id: int, channel_id: int) -> str:
    """Channel scope avoids leaking private-thread predictions into the rest of the guild."""
    wins = func.count().filter(MarketWatch.status == "hit")
    losses = func.count().filter(MarketWatch.status == "miss")
    pending = func.count().filter(MarketWatch.status == "open")
    scope = (MarketWatch.guild_id == guild_id, MarketWatch.channel_id == channel_id,
             MarketWatch.kind == "prediction", MarketWatch.status.in_(("hit", "miss", "open")))
    async with database.session() as db:
        scores = (await db.execute(select(MarketWatch.user_id, wins, losses, pending).where(
            *scope,
        ).group_by(MarketWatch.user_id).order_by((wins - losses).desc(), wins.desc(), MarketWatch.user_id)
            .limit(20))).all()
        recent = (await db.scalars(select(MarketWatch).where(*scope)
                                   .order_by(MarketWatch.id.desc()).limit(5))).all()
    if not scores:
        return "No scored or pending predictions in this channel yet."
    lines = ["**Predictions** | +1 hit / -1 miss"]
    for member, hit, miss, opened in scores:
        lines.append(f"<@{member}>  {hit - miss:+d} pts | {hit}W {miss}L | {opened} open")
    lines.append("\n**Latest calls**")
    for row in recent:
        pick = f"<@{row.user_id}> {terms_for(row).describe()} | {row.status}"
        if sum(map(len, lines)) + len(lines) + len(pick) <= 1950:
            lines.append(pick)
    return "\n".join(lines)
