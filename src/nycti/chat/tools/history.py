"""Price-history tool adapter: typed provider retrieval plus model-facing evidence text."""
from dataclasses import dataclass
from nycti.chat.tools.market_page_client import render_market_observation
from nycti.chat.tools.market_pages import STOCKSCAN, market_page_url
from nycti.market_history import HistoryFetch, fetch_price_history
from nycti.twelvedata.formatting import format_price_extrema_message, format_price_history_message


@dataclass(frozen=True)
class HistoryResult:
    content: str
    provider: str = ""

    @property
    def success(self) -> bool:
        return bool(self.provider)


def render_history_fetch(symbol: str, fetched: HistoryFetch) -> str:
    """Render one retrieval outcome exactly as the price-history tool reports it."""
    if not fetched.success:
        return (f"Price history for `{symbol.upper()}` unavailable. "
                f"Primary: {fetched.primary_error}. Alternate: {fetched.fallback_error}.")
    # Successful fetches always carry extrema (extrema mode) or a non-empty validated series.
    if fetched.extrema is not None:
        text = format_price_extrema_message(fetched.extrema)
    elif fetched.series is not None:
        text = format_price_history_message(fetched.series)
    else:
        return f"Price history for `{symbol.upper()}` unavailable. Provider returned no validated history."
    if fetched.provider == "yahoo":
        text += "\nRecovery: primary provider unavailable; used Yahoo history."
    return text


async def execute_history(executor, *, symbol, mode, interval, outputsize, start_date, end_date):
    fetched = await fetch_price_history(
        symbol, primary=executor.market_data_client, yahoo=getattr(executor, "yahoo_finance_client", None),
        mode=mode, interval=interval, outputsize=outputsize, start_date=start_date, end_date=end_date,
    )
    if fetched.success:
        return HistoryResult(render_history_fetch(symbol, fetched), fetched.provider)
    # StockScan reports a peak, not historical closes. Never use it to invent
    # week-start closes or satisfy a bounded date-range extrema request.
    page_client = getattr(executor, "market_page_client", None)
    url = market_page_url("stockscan", symbol)
    if mode == "extrema" and not start_date and not end_date and page_client is not None and url:
        try:
            observation = await page_client.get(url)
            if observation.reported_ath is None:
                raise ValueError("No reported peak on the alternate page")
            return HistoryResult(render_market_observation(observation, STOCKSCAN.notes), "stockscan")
        except (OSError, ValueError, TimeoutError):
            pass
    return HistoryResult(render_history_fetch(symbol, fetched))
