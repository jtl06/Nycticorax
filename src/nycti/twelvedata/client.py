from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable, Mapping
from typing import TypedDict
from urllib.parse import urlencode

from nycti.market_transport import clean_text, coerce_float, coerce_int, read_json, require_symbol
from nycti.twelvedata.models import (
    TwelveDataAPIKeyMissingError,
    TwelveDataDataError,
    TwelveDataHTTPError,
    TwelveDataRateLimitError,
    TwelveDataQuote,
    TwelveDataTimeSeries,
    TwelveDataTimeSeriesPoint,
    TwelveDataSymbolMatch,
)

TWELVE_DATA_BASE_URL = "https://api.twelvedata.com"
TWELVE_DATA_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0.0.0 Safari/537.36"
)
_YAHOO_FOREX_SYMBOL_RE = re.compile(r"^(?P<pair>[A-Z]{3}(?:[A-Z]{3})?)=X$")
_PRICE_FIELDS = ("open", "high", "low", "close")


class _Identity(TypedDict):
    name: str | None
    exchange: str | None
    instrument_type: str | None
    currency: str | None


class TwelveDataClient:
    def __init__(
        self,
        api_key: str | None,
        *,
        base_url: str = TWELVE_DATA_BASE_URL,
        timeout_seconds: float = 10.0,
        fetch_json: Callable[[str], object] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.api_key = api_key.strip() if api_key and api_key.strip() else None
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._fetch_json = fetch_json or self._fetch_json_sync
        self._clock = clock
        self._cooldown_until = 0.0
        self._request_lock = asyncio.Lock()
        self._inflight: asyncio.Task[object] | None = None

    async def get_market_quote(self, symbol: str) -> TwelveDataQuote:
        normalized_symbol = _normalize_symbol(symbol)
        payload = await self._get_mapping("/quote", {"symbol": normalized_symbol}, "quote")
        return TwelveDataQuote(
            symbol=str(payload.get("symbol", "")).strip() or normalized_symbol,
            **_identity(payload), datetime=clean_text(payload.get("datetime")),
            close=coerce_float(payload.get("close")),
            previous_close=coerce_float(payload.get("previous_close")),
            change=coerce_float(payload.get("change")),
            percent_change=coerce_float(payload.get("percent_change")),
            high=coerce_float(payload.get("high")),
            low=coerce_float(payload.get("low")),
            open=coerce_float(payload.get("open")),
            volume=coerce_int(payload.get("volume")),
            is_market_open=_coerce_bool(payload.get("is_market_open")),
        )

    async def search_symbols(self, symbol: str, *, outputsize: int = 5) -> list[TwelveDataSymbolMatch]:
        payload = await self._get_mapping(
            "/symbol_search", {"symbol": _normalize_symbol(symbol), "outputsize": str(outputsize)}, "symbol search",
        )
        raw_matches = payload.get("data")
        return [
            TwelveDataSymbolMatch(
                symbol=str(item["symbol"]).strip(),
                instrument_name=clean_text(item.get("instrument_name") or item.get("name")),
                exchange=clean_text(item.get("exchange")),
                instrument_type=clean_text(item.get("instrument_type") or item.get("type")),
                country=clean_text(item.get("country")),
            )
            for item in (raw_matches if isinstance(raw_matches, list) else [])
            if isinstance(item, Mapping) and str(item.get("symbol", "")).strip()
        ]

    async def get_price_history(self, symbol: str, *, interval: str = "1day", outputsize: int = 5,
                                start_date: str | None = None, end_date: str | None = None) -> TwelveDataTimeSeries:
        normalized_symbol = _normalize_symbol(symbol)
        normalized_interval = interval.strip() or "1day"
        bounds = (("start_date", start_date), ("end_date", end_date))
        params = {"symbol": normalized_symbol, "interval": normalized_interval, "outputsize": str(outputsize),
                  **{key: value.strip() for key, value in bounds if value and value.strip()}}
        payload = await self._get_mapping("/time_series", params, "time series")
        meta = payload.get("meta")
        meta = meta if isinstance(meta, Mapping) else {}
        raw_values = payload.get("values")
        if raw_values is None:
            raise TwelveDataDataError("Twelve Data time series response did not include values.")
        if not isinstance(raw_values, list):
            raise TwelveDataDataError("Twelve Data time series values had an unexpected shape.")
        values = [
            TwelveDataTimeSeriesPoint(
                datetime=str(clean_text(item.get("datetime"))),
                **{key: coerce_float(item.get(key)) for key in _PRICE_FIELDS},
                volume=coerce_int(item.get("volume")),
            )
            for item in raw_values if isinstance(item, Mapping) and clean_text(item.get("datetime"))
        ]
        return TwelveDataTimeSeries(
            symbol=str(meta.get("symbol", "")).strip() or normalized_symbol, **_identity(meta),
            interval=clean_text(meta.get("interval")) or normalized_interval, values=values,
        )

    async def _get_mapping(self, path: str, params: Mapping[str, str], what: str) -> Mapping[str, object]:
        payload = await self._get_json(path, params)
        if not isinstance(payload, Mapping):
            raise TwelveDataDataError(f"Twelve Data {what} response had an unexpected shape.")
        return payload

    async def _get_json(self, path: str, params: Mapping[str, str]) -> object:
        if self.api_key is None:
            raise TwelveDataAPIKeyMissingError(
                "TWELVE_DATA_API_KEY must be configured before using market quotes."
            )
        query = urlencode({**params, "apikey": self.api_key})
        url = f"{self.base_url}{path}?{query}"
        # Queued reads can be cancelled. Once sent, the HTTP thread outlives its
        # caller: keep the slot until any quota failure has reached the next read.
        await self._request_lock.acquire()
        self._inflight = asyncio.create_task(self._read(url))
        self._inflight.add_done_callback(self._release_slot)
        return await asyncio.shield(self._inflight)

    def _release_slot(self, task: asyncio.Task[object]) -> None:
        self._inflight = None
        self._request_lock.release()
        if not task.cancelled():
            task.exception()  # A report may already have finished on Yahoo.

    async def _read(self, url: str) -> object:
        if self._clock() < self._cooldown_until:
            raise TwelveDataRateLimitError("Twelve Data credit cooldown active; use the alternate provider.")
        try:
            return _raise_status(await asyncio.to_thread(self._fetch_json, url))
        except TwelveDataHTTPError as exc:
            if isinstance(exc, TwelveDataRateLimitError) or _is_credit_limit(str(exc)):
                self._cooldown_until = self._clock() + 60
                raise TwelveDataRateLimitError(str(exc)) from exc
            raise

    def _fetch_json_sync(self, url: str) -> object:
        headers = {"Accept": "application/json, text/plain, */*", "Accept-Language": "en-US,en;q=0.9",
                   "User-Agent": TWELVE_DATA_USER_AGENT}
        return read_json(
            url, headers, timeout=self.timeout_seconds, label="Twelve Data",
            http_error=_http_error, data_error=TwelveDataDataError,
        )


def _identity(payload: Mapping[str, object]) -> _Identity:
    return _Identity(
        name=clean_text(payload.get("name")), exchange=clean_text(payload.get("exchange")),
        instrument_type=clean_text(payload.get("type")), currency=clean_text(payload.get("currency")),
    )


def _http_error(status_code: int | None, detail: str) -> TwelveDataHTTPError:
    if status_code is None:
        return TwelveDataHTTPError(detail)
    error = TwelveDataRateLimitError if status_code == 429 else TwelveDataHTTPError
    return error(_format_http_error_detail(detail, status_code=status_code))


def _raise_status(payload: object) -> object:
    if isinstance(payload, Mapping) and str(payload.get("status", "")).lower() == "error":
        message = str(payload.get("message", "Twelve Data request failed."))
        raise (TwelveDataRateLimitError if str(payload.get("code")) == "429" else TwelveDataHTTPError)(message)
    return payload


def _is_credit_limit(message: str) -> bool:
    text = message.casefold()
    return any(marker in text for marker in ("api credits", "rate limit", "too many requests", "quota exceeded"))


def _normalize_symbol(symbol: str) -> str:
    normalized_symbol = require_symbol(symbol, TwelveDataDataError)
    yahoo_forex_match = _YAHOO_FOREX_SYMBOL_RE.fullmatch(normalized_symbol)
    if yahoo_forex_match is None:
        return normalized_symbol
    pair = yahoo_forex_match.group("pair")
    return f"USD/{pair}" if len(pair) == 3 else f"{pair[:3]}/{pair[3:]}"


def _coerce_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    normalized = value.strip().lower() if isinstance(value, str) else ""
    return True if normalized in {"true", "1", "yes"} else False if normalized in {"false", "0", "no"} else None


def _format_http_error_detail(detail: str, *, status_code: int | None = None) -> str:
    trimmed = detail.strip()
    fallback = f"Twelve Data request failed{f' with HTTP {status_code}' if status_code is not None else ''}."
    try:
        payload = json.loads(trimmed) if trimmed else None
    except json.JSONDecodeError:
        return trimmed
    if not isinstance(payload, Mapping):
        return trimmed or fallback
    title, body, code, message = (clean_text(payload.get(key)) for key in ("title", "detail", "error_code", "message"))
    if title and body:
        return f"{title} ({code}): {body}" if code and code not in title else f"{title}: {body}"
    return message or title or body or fallback
