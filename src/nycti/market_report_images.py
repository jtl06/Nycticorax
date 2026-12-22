"""Deterministic watchlist heatmaps from delivered, typed report receipts."""
from functools import lru_cache
import math
from pathlib import Path
import random
import textwrap

from PIL import Image, ImageDraw

from nycti.chat.contracts import render_reply_text
from nycti.market_analysis import BENCHMARKS
from nycti.market_models import EarningsReport, MarketAnalysis, MarketReport
from nycti.market_reports import DISPLAY_SESSIONS, MarketReceipt, analysis_heading, display_price
from nycti.table_images import TableImage, TableImageExtraction, encode_png, load_font

IMAGE_PREFIX = "nycti-watchlist-"
COLOR_LIMIT_PERCENT = 15.0
STICKER_SIZE = 300
STICKER_OPACITY = 0.40
STICKER_ANGLES = tuple(range(-22, -7)) + tuple(range(8, 23))
ROWS_PER_IMAGE = 20
MAX_IMAGES = 4
MAX_REPORT_ROWS = 40
WIDTH = 720
ROW_HEIGHT = 64
TOP = 104
BACKGROUND = (24, 24, 24)
NEUTRAL = (35, 37, 40)
RED = (155, 42, 53)
GREEN = (25, 119, 76)
TEXT = (244, 245, 247)
MUTED = (168, 175, 185)
COLUMNS = (20, 130, 410, 700)


def extreme_move_sticker(percent: float | None) -> Image.Image | None:
    if percent is None or not math.isfinite(percent) or abs(percent) <= 25:
        return None
    art = _sticker_art(percent > 0)
    tilted = art.rotate(random.choice(STICKER_ANGLES), resample=Image.Resampling.BICUBIC, expand=True)
    tilted.thumbnail((STICKER_SIZE, STICKER_SIZE), Image.Resampling.LANCZOS)
    tilted.putalpha(tilted.getchannel("A").point(lambda value: round(value * STICKER_OPACITY)))
    sticker = Image.new("RGBA", (STICKER_SIZE, STICKER_SIZE))
    sticker.alpha_composite(tilted, ((STICKER_SIZE - tilted.width) // 2, (STICKER_SIZE - tilted.height) // 2))
    return sticker


@lru_cache(maxsize=2)
def _sticker_art(positive: bool) -> Image.Image:
    # Cache only the two bounded base assets, not every random orientation.
    filename = "gigachad.png" if positive else "nuclear-cloud.png"
    with Image.open(Path(__file__).with_name("assets") / filename) as source:
        art = source.convert("RGBA")
    art = art.crop(art.getbbox())
    art.thumbnail((STICKER_SIZE, STICKER_SIZE), Image.Resampling.LANCZOS)
    return art


def change_color(percent: float | None) -> tuple[int, int, int]:
    if percent is None or not math.isfinite(percent):
        return NEUTRAL
    intensity = min(abs(percent) / COLOR_LIMIT_PERCENT, 1.0)
    target = GREEN if percent > 0 else RED
    red, green, blue = (round(base + (value - base) * intensity) for base, value in zip(NEUTRAL, target))
    return red, green, blue


def _draw_text(
    draw: ImageDraw.ImageDraw, text: str, x: int, y: int, width: int, *,
    bold: bool = False, color: tuple[int, int, int] = TEXT, size: int = 23, right_align: bool = False,
) -> None:
    # Fit long tickers, currencies and large prices without changing grid tracks.
    font = load_font(size=size, bold=bold)
    while draw.textbbox((0, 0), text, font=font)[2] > width and size > 6:
        size -= 1
        font = load_font(size=size, bold=bold)
    if right_align:
        x += width - round(draw.textbbox((0, 0), text, font=font)[2])
    draw.text((x, y), text, font=font, fill=color)


def render_market_report_images(report: MarketReport | MarketAnalysis | EarningsReport, *, index: int = 1) -> list[TableImage]:
    if not report.rows or len(report.rows) > MAX_REPORT_ROWS:
        raise ValueError("A watchlist image requires 1-40 rows")
    if isinstance(report, EarningsReport):
        return [_render_earnings(report, filename=f"{IMAGE_PREFIX}{index}-1.png")]
    if isinstance(report, MarketAnalysis):
        if report.view == "relative" and len(report.rows) <= ROWS_PER_IMAGE:
            return [_render_relative(report, filename=f"{IMAGE_PREFIX}{index}-1.png")]
        if report.view not in {"performance", "drawdown"} or len(report.rows) > ROWS_PER_IMAGE:
            raise ValueError("Only single-page performance and drawdown charts are supported")
        return [_render_history(report, filename=f"{IMAGE_PREFIX}{index}-1.png")]
    return [
        _render_page(report, offset, filename=f"{IMAGE_PREFIX}{index}-{page}.png")
        for page, offset in enumerate(range(0, len(report.rows), ROWS_PER_IMAGE), 1)
    ]


def _render_earnings(report: EarningsReport, *, filename: str) -> TableImage:
    row, = report.rows
    outlook = textwrap.wrap(row.guidance, width=59)
    image = Image.new("RGB", (WIDTH, 284 + 26 * len(outlook)), BACKGROUND)
    draw = ImageDraw.Draw(image)
    _draw_text(draw, f"{row.symbol}  /  {row.period}", 24, 16, 485, size=28, bold=True)
    ah = f"AH {row.ah_percent:+.2f}%" if row.ah_percent is not None else "AH N/A"
    draw.rounded_rectangle((520, 15, 696, 55), radius=6, fill=change_color(row.ah_percent))
    _draw_text(draw, ah, 530, 21, 156, bold=True, right_align=True)
    _draw_text(draw, "  |  ".join(filter(None, [row.released, row.source, "USD"])), 24, 57, 660, size=16, color=MUTED)
    for x, title in ((253, "Reported"), (475, "Expected")):
        _draw_text(draw, title, x, 91, 205, size=17, color=MUTED, bold=True, right_align=True)
    for i, (label, actual, expected) in enumerate((
        (f"{row.basis} EPS", row.eps, row.expected_eps), ("Revenue", row.revenue, row.expected_revenue),
    )):
        y = 120 + 54 * i
        draw.rectangle((24, y, WIDTH - 24, y + 50), fill=NEUTRAL)
        _draw_text(draw, label, 38, y + 10, 198, size=21)
        for x, value in ((253, actual), (475, expected)):
            _draw_text(draw, value, x, y + 9, 205, right_align=True, bold=x == 253)
    _draw_text(draw, "Outlook", 24, 239, 200, size=17, bold=True, color=MUTED)
    for i, line in enumerate(outlook):
        _draw_text(draw, line, 24, 265 + i * 26, WIDTH - 48, size=20)
    return encode_png(image, filename)


def _render_relative(report: MarketAnalysis, *, filename: str) -> TableImage:
    title, window = analysis_heading(report)
    h = 50 if window else 68
    image = Image.new("RGB", (WIDTH, TOP + h * len(report.rows) + 16), BACKGROUND)
    draw = ImageDraw.Draw(image)
    _draw_text(draw, title, 24, 16, WIDTH - 48, size=28, bold=True)
    subtitle = f"{window or 'Dates per ticker'}  |  Difference in percentage points, excluding dividends"
    _draw_text(draw, subtitle, 24, 54, WIDTH - 48, size=16, color=MUTED)
    _draw_text(draw, "Ticker", 24, 82, 100, size=16, color=MUTED, bold=True)
    for i, label in enumerate(("Return", *(f"vs {name}" for name in BENCHMARKS))):
        _draw_text(draw, label, 139 + i * 142, 82, 120, size=16, color=MUTED, bold=True, right_align=True)
    for index, row in enumerate(report.rows):
        y = TOP + h * index
        _draw_text(draw, row.symbol, 24, y + 9, 100, bold=True)
        values = [row.percent, *((row.relative_pp or {}).get(name) for name in BENCHMARKS)]
        for i, value in enumerate(values):
            x = 130 + i * 142
            draw.rectangle((x, y, x + 138, y + 47), fill=change_color(value))
            label = "N/A" if value is None else f"{value:+.2f}" + ("%" if not i else " pp")
            _draw_text(draw, label, x + 9, y + 10, 120, size=21, bold=not i, right_align=True)
        if not window and row.end_date:
            _draw_text(draw, f"{row.start_date} to {row.end_date}", 135, y + 48, 480, size=14, color=MUTED)
    return encode_png(image, filename)


def _render_history(report: MarketAnalysis, *, filename: str) -> TableImage:
    """History is bounded to one page. Only returns, not price levels, carry heat."""
    performance = report.view == "performance"
    title, window = analysis_heading(report)
    row_height = 50 if window and performance else ROW_HEIGHT
    height = TOP + len(report.rows) * row_height + 16
    image = Image.new("RGB", (WIDTH, height), BACKGROUND)
    draw = ImageDraw.Draw(image)
    _draw_text(draw, "Watchlist: " + title, 24, 18, WIDTH - 48, size=28, bold=True)
    basis = "Excludes dividends" if performance else "Latest price vs range high"
    _draw_text(draw, f"{window or 'Dates shown per ticker'}  |  {basis}", 24, 55, WIDTH - 48, size=16, color=MUTED)
    columns = (20, 130, 318, 506, 700)
    labels = ("Ticker", "Start close" if performance else "Range high", "Latest", "Return" if performance else "Drawdown")
    for i, label in enumerate(labels):
        _draw_text(draw, label, columns[i] + 4, 82, columns[i + 1] - columns[i] - 22,
                   size=16, color=MUTED, bold=True, right_align=i > 0)
    for i, row in enumerate(report.rows):
        y = TOP + i * row_height
        center = y + (row_height - 30) // 2
        _draw_text(draw, row.symbol, 24, center, 100, bold=True)
        bottom = y + row_height - 3
        draw.rectangle((columns[3], y, columns[4] - 4, bottom), fill=change_color(row.percent))
        if row.percent is None:
            draw.rectangle((columns[1], y, columns[3] - 4, bottom), fill=NEUTRAL)
            _draw_text(draw, "History unavailable", columns[1] + 14, center + 2, 340, size=18, color=MUTED)
        else:
            for col, amount, day in ((1, row.reference_price, row.reference_date or row.start_date),
                                     (2, row.price, row.end_date)):
                draw.rectangle((columns[col], y, columns[col + 1] - 4, bottom), fill=NEUTRAL)
                x, width = columns[col] + 4, columns[col + 1] - columns[col] - 22
                show_date = not window or (not performance and col == 1)
                _draw_text(draw, display_price(amount, row.currency), x, y + 5 if show_date else center,
                           width, right_align=True)
                if show_date:
                    _draw_text(draw, day, x, y + 35, width, size=15, color=MUTED, right_align=True)
        change = f"{row.percent:+.2f}%" if row.percent is not None else "N/A"
        _draw_text(draw, change, columns[3] + 4, center, columns[4] - columns[3] - 22, bold=True, right_align=True)
    return encode_png(image, filename)


def _render_page(report: MarketReport, offset: int, *, filename: str) -> TableImage:
    rows = report.rows[offset:offset + ROWS_PER_IMAGE]
    height = TOP + len(rows) * ROW_HEIGHT + 16
    compare = any(row.since_check is not None for row in report.rows)
    width = WIDTH + 168 if compare else WIDTH
    image = Image.new("RGB", (width, height), BACKGROUND)
    draw = ImageDraw.Draw(image)
    paged = len(report.rows) > ROWS_PER_IMAGE
    title = f"Watchlist ({offset + 1}-{offset + len(rows)} of {len(report.rows)})" if paged else "Watchlist"
    _draw_text(draw, title, 24, 18, WIDTH - 48, size=28, bold=True)
    _draw_text(draw, "Regular vs prev close  |  Extended vs regular close", 24, 55, WIDTH - 48, size=16, color=MUTED)
    for label, left, right in zip(("Ticker", "Last trading day", "AH / Overnight / Pre"), COLUMNS, COLUMNS[1:]):
        _draw_text(draw, label, left, 82, right - left - 18, size=16, color=MUTED, bold=True)
    if compare:
        _draw_text(draw, "Since last check", COLUMNS[-1], 82, 150, size=16, color=MUTED, bold=True)
    stickers = []
    for row_index, row in enumerate(rows):
        y = TOP + row_index * ROW_HEIGHT
        _draw_text(draw, row.symbol, COLUMNS[0] + 4, y + 19, 100, bold=True)
        regular_price, regular_percent = row.regular_price, row.regular_percent
        extended_price, extended_percent = row.extended_price, row.extended_percent
        extended_session = row.extended_session
        # Older receipts have only the selected session; never invent the other return.
        if regular_price is None and row.session in {"regular", "last regular"}:
            regular_price, regular_percent = row.price, row.percent
        if extended_price is None and row.session in {"premarket", "after-hours", "overnight"}:
            extended_price, extended_percent, extended_session = row.price, row.percent, row.session
        for column, price, percent, session in (
            (1, regular_price, regular_percent, "regular" if row.session == "regular" else "close"),
            (2, extended_price, extended_percent, DISPLAY_SESSIONS.get(extended_session, extended_session)),
        ):
            left, right = COLUMNS[column], COLUMNS[column + 1]
            draw.rectangle((left, y, right - 4, y + ROW_HEIGHT - 3), fill=change_color(percent if price is not None else None))
            _draw_text(draw, display_price(price, row.currency), left + 10, y + 6, 148, size=23)
            change = f"{percent:+.2f}%" if price is not None and percent is not None else "N/A"
            _draw_text(draw, change, right - 110, y + 8, 98, size=21, bold=True)
            label = "vs prev close" if column == 1 else (
                f"{session.replace(' market', '')} vs close {display_price(regular_price, row.currency)}" if price is not None else "unavailable")
            _draw_text(draw, label, left + 10, y + 37, right - left - 22, size=14, color=MUTED)
        if compare:
            left, delta = COLUMNS[-1], row.since_check
            draw.rectangle((left, y, width - 24, y + ROW_HEIGHT - 3), fill=change_color(delta))
            _draw_text(draw, f"{delta:+.2f}%" if delta is not None else "N/A", left + 10, y + 7, 142, bold=True)
            if delta is not None:
                _draw_text(draw, f"vs {display_price(row.prior_price, row.currency)}", left + 10, y + 37, 142, size=14, color=MUTED)
        moves = [value for value in (regular_percent, extended_percent) if value is not None and math.isfinite(value)]
        sticker = extreme_move_sticker(max(moves, key=abs) if moves else None)
        if sticker is not None:
            size = min(STICKER_SIZE, height - 24)
            sticker = sticker.resize((size, size), Image.Resampling.LANCZOS)
            stickers.append((sticker, (WIDTH - size - 20, max(8, min(y + ROW_HEIGHT // 2 - size // 2, height - size - 8)))))
    # Deliberately overlap neighboring rows; low opacity keeps values visible.
    for sticker, position in stickers:
        image.paste(sticker, position, sticker)
    return encode_png(image, filename)


def render_receipt_images(answer: str, receipts: tuple[str | MarketReceipt, ...]) -> TableImageExtraction:
    """Select only server receipts for rendering. Never search or edit the model's commentary."""
    remaining: list[str | MarketReceipt] = []
    images: list[TableImage] = []
    for receipt in receipts:
        if (isinstance(receipt, MarketReceipt) and receipt.display == "image"
                and receipt.report.view != "valuation"
                and len(images) + math.ceil(len(receipt.report.rows) / ROWS_PER_IMAGE) <= MAX_IMAGES):
            images.extend(render_market_report_images(receipt.report, index=len(images) + 1))
        else:
            remaining.append(receipt)
    return TableImageExtraction(render_reply_text(answer, tuple(remaining)), images)
