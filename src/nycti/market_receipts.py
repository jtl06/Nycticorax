"""Public report receipts attached to delivered-message diagnostics, not user memory."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from itertools import groupby
import json
import math
from typing import Any

from nycti.market_reports import MarketReceipt

RECEIPTS_KEY = "_market_report_receipts_json"
MAX_RECEIPTS = 3


def report_request(receipt: MarketReceipt) -> dict[str, Any]:
    report = receipt.report
    return {
        "requested_symbols": list(receipt.symbols),
        "requested_session": report.requested_session,
        "view": report.view,
        "period": report.period,
    }


def receipt_payload(receipt: MarketReceipt) -> dict[str, Any]:
    return {
        "display": receipt.display, **report_request(receipt),
        "rows": [{key: (None if isinstance(value, float) and not math.isfinite(value) else value)
                  for key, value in asdict(row).items()
                  if key != "source" and not (key == "prior_price" and value is None)}
                 for row in receipt.report.rows],
    }


def serialize_receipts(receipts: tuple[MarketReceipt, ...]) -> str:
    """Keep the existing bounded snapshot format for replays and previously delivered messages."""
    return json.dumps([receipt_payload(r) for r in receipts[-MAX_RECEIPTS:]], allow_nan=False)


_PUBLIC_ROW_FIELDS = (
    "symbol", "price", "currency", "percent", "session", "basis", "timestamp", "reference_price", "unavailable",
    "regular_price", "regular_percent", "extended_price", "extended_percent", "extended_session", "prior_price",
    "start_date", "end_date", "adjustment", "market_cap", "reference_date",
)


def _public_columns(row: dict) -> list[str]:
    return [key for key in _PUBLIC_ROW_FIELDS if key in row]


def _public_receipts(value: object) -> list[dict]:
    try:
        raw = json.loads(str(value))
    except (TypeError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    receipts = []
    for item in raw[-MAX_RECEIPTS:]:
        if not isinstance(item, dict) or not isinstance(item.get("rows"), list):
            continue
        rows = [row for row in item["rows"][:40] if isinstance(row, dict)]
        # Group only adjacent matching shapes: legacy rows can omit fields rather than store null.
        groups = [
            {"columns": columns, "rows": [[row[key] for key in columns] for row in group]}
            for columns, group in groupby(rows, _public_columns)
        ]
        receipts.append({
            "requested_symbols": [row.get("symbol") for row in rows],
            "requested_session": item.get("requested_session"),
            "view": item.get("view", "quotes"), "period": item.get("period", ""),
            "groups": groups,
        })
    return receipts


async def visible_report_context(bot, messages, *, now: datetime | None = None,
                                 covered_message_ids: set[int] | None = None) -> list[str]:
    """Caller supplies already permission-checked messages, with reply targets first."""
    now = now or datetime.now(timezone.utc)
    bot_id = getattr(getattr(bot, "user", None), "id", None)
    cache = getattr(bot, "diagnostics", None)
    candidates: dict[int, Any] = {}
    for message in messages:
        if bot_id is not None and getattr(message.author, "id", None) == bot_id and message.guild:
            candidates.setdefault(message.id, message)
        if len(candidates) >= 12:
            break
    payloads = {}
    for mid, message in candidates.items():
        snapshot = cache.find(channel_id=message.channel.id, reference_message_id=mid, now=now) if cache else None
        if snapshot is not None and snapshot.guild_id == message.guild.id:
            payloads[mid] = _public_receipts(snapshot.metrics.get(RECEIPTS_KEY, "[]"))
    missing = {mid: (message.guild.id, message.channel.id)
               for mid, message in candidates.items() if mid not in payloads}
    if missing and cache and cache.database is not None and cache.persist_snapshots:
        from nycti.feedback_store import load_report_receipts

        stored = await load_report_receipts(cache.database, scopes=missing, now=now, enabled=True)
        for mid, receipt in stored.items():
            payloads[mid] = _public_receipts(receipt)
    lines = []
    seen = set()
    for mid in candidates:
        if payloads.get(mid):
            payload = json.dumps(payloads[mid], separators=(",", ":"))
            if payload in seen:
                continue
            seen.add(payload)
            lines.append(f"[public market report receipt message_id={mid}] " + payload)
            if covered_message_ids is not None:
                covered_message_ids.add(mid)
        if len(lines) >= MAX_RECEIPTS:
            break
    if lines:
        lines.insert(0, "Report receipts describe already delivered, visible reports, not current quotes. "
                     "Resolve callbacks from the referenced receipt; preserve symbols unless the user changes scope. "
                     "For a fresh update fetch those explicit symbols with the requested session; for a past-answer "
                     "callback reuse the recorded values. Unrelated requests do not inherit report scope. "
                     "If multiple reports are plausible, ask which rather than guessing.")
    return lines
