from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import re
import textwrap
import unicodedata

from PIL import Image, ImageDraw, ImageFont
from nycti.markdown_tables import replace_tables, table_rows

Font = ImageFont.ImageFont | ImageFont.FreeTypeFont


@dataclass(frozen=True, slots=True)
class TableImage:
    filename: str
    data: bytes


@dataclass(frozen=True, slots=True)
class TableImageExtraction:
    text: str
    images: list[TableImage]


MAX_TABLE_IMAGES = 5
MAX_CELL_CHARS = 360
FONT_SIZE = 18
CELL_PADDING_X = 16
CELL_PADDING_Y = 11
LINE_SPACING = 5
MIN_COLUMN_WIDTH = 150
MAX_COLUMN_WIDTH = 500
MAX_IMAGE_WIDTH = 1800
# Long cells get a fixed wrap width instead of their single-line width: (more than N chars, width).
LONG_CELL_WIDTHS = ((120, 380), (60, 320), (32, 240))
HEADER_BG = (230, 235, 243)
ROW_BG = (255, 255, 255)
ALT_ROW_BG = (248, 250, 252)
GRID = (200, 206, 215)
TEXT = (22, 27, 34)
HEADER_TEXT = (12, 17, 23)
# (regular, bold) font files in preference order.
FONT_CANDIDATES = (
    ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    (
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ),
    ("/usr/share/fonts/truetype/freefont/FreeSans.ttf", "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"),
    ("/Library/Fonts/Arial.ttf", "/Library/Fonts/Arial Bold.ttf"),
    ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    ("/System/Library/Fonts/Supplemental/Helvetica.ttf", "/System/Library/Fonts/Supplemental/Helvetica Bold.ttf"),
)
# Keyed by code point so invisible and look-alike characters stay readable in source.
CELL_TEXT_TRANSLATION = str.maketrans(
    {
        **dict.fromkeys((0x00A0, 0x2007, 0x202F), " "),  # no-break / figure / narrow spaces
        **dict.fromkeys((0x2060, 0xFEFF), ""),  # word joiner, BOM
        **dict.fromkeys((0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2212), "-"),  # hyphens, dashes, minus
        **dict.fromkeys((0x00D7, 0x2715, 0x2716), " x "),  # multiplication signs
        **dict.fromkeys((0x22C5, 0x00B7), " * "),  # dot operator, middle dot
        **dict.fromkeys((0x2248, 0x2243, 0x2245), " ~ "),  # approximately equal
        **dict.fromkeys((0x2018, 0x2019), "'"),
        **dict.fromkeys((0x201C, 0x201D), '"'),
        0x00F7: " / ",
        0x2264: "<=",
        0x2265: ">=",
        0x2190: " <- ",
        0x2192: " -> ",
        0x21D2: " => ",
        0x2026: "...",
    }
)
# Model citation markup: U+E200 "cite" U+E202 ... U+E201.
CITATION_RE = re.compile(f"{chr(0xE200)}cite{chr(0xE202)}[^{chr(0xE201)}]+{chr(0xE201)}")
PRIVATE_USE_RE = re.compile(f"[{chr(0xE000)}-{chr(0xF8FF)}]+")
INVISIBLE_RE = re.compile(f"[{chr(0x200B)}-{chr(0x200F)}{chr(0x202A)}-{chr(0x202E)}{chr(0xFFFD)}]+")


def load_font(*, size: int, bold: bool) -> Font:
    for regular, bold_path in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(bold_path if bold else regular, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def encode_png(image: Image.Image, filename: str) -> TableImage:
    output = BytesIO()
    image.save(output, format="PNG", optimize=True)
    return TableImage(filename=filename, data=output.getvalue())


def text_width(draw: ImageDraw.ImageDraw, text: str, font: Font) -> int:
    bbox = draw.textbbox((0, 0), text, font=font)
    return int(bbox[2] - bbox[0])


def extract_markdown_tables_as_images(text: str) -> TableImageExtraction:
    images: list[TableImage] = []

    def render(lines: list[str]) -> str | None:
        if len(images) >= MAX_TABLE_IMAGES:
            return None
        images.append(render_markdown_table_image(lines, filename=f"table-{len(images) + 1}.png"))
        return f"[attached table image: {images[-1].filename}]"

    return TableImageExtraction(text=replace_tables(text, render, skip_fences=True).strip(), images=images)


def render_markdown_table_image(lines: list[str], *, filename: str = "table.png") -> TableImage:
    rows = [[_clean_cell(cell) for cell in row] for row in table_rows(lines, skip_separators=True)]
    if not rows:
        return encode_png(Image.new("RGB", (320, 64), "white"), filename)
    bold_font, font = load_font(size=FONT_SIZE, bold=True), load_font(size=FONT_SIZE, bold=False)
    row_fonts = [bold_font if row_index == 0 else font for row_index in range(len(rows))]
    draw = ImageDraw.Draw(Image.new("RGB", (1, 1), "white"))
    widths = _measure_column_widths(draw, rows, row_fonts)
    wrapped_rows = [
        [_wrap_cell_text(value, max_width=max(width - CELL_PADDING_X * 2, 20), font=row_font, draw=draw)
         for value, width in zip(row, widths)]
        for row, row_font in zip(rows, row_fonts)
    ]
    line_bbox = draw.textbbox((0, 0), "Ag", font=font)
    line_height = max(int(line_bbox[3] - line_bbox[1]), 12)
    row_heights = [
        max(34, count * line_height + (count - 1) * LINE_SPACING + CELL_PADDING_Y * 2)
        for count in (max(len(cell_lines) for cell_lines in row) for row in wrapped_rows)
    ]
    image = Image.new("RGB", (sum(widths) + 1, sum(row_heights) + 1), "white")
    draw = ImageDraw.Draw(image)
    y = 0
    for row_index, (row, row_height, row_font) in enumerate(zip(wrapped_rows, row_heights, row_fonts)):
        bg = HEADER_BG if row_index == 0 else (ALT_ROW_BG if row_index % 2 == 0 else ROW_BG)
        fill = HEADER_TEXT if row_index == 0 else TEXT
        x = 0
        for cell_lines, width in zip(row, widths):
            draw.rectangle((x, y, x + width, y + row_height), fill=bg, outline=GRID)
            for line_index, line in enumerate(cell_lines):
                text_y = y + CELL_PADDING_Y + line_index * (line_height + LINE_SPACING)
                draw.text((x + CELL_PADDING_X, text_y), line, fill=fill, font=row_font)
            x += width
        y += row_height
    return encode_png(image, filename)


def _measure_column_widths(draw: ImageDraw.ImageDraw, rows: list[list[str]], row_fonts: list[Font]) -> list[int]:
    widths: list[int] = []
    for column in zip(*rows):
        natural_width = MIN_COLUMN_WIDTH
        for text, font in zip(column, row_fonts):
            single_line_width = text_width(draw, text, font) + CELL_PADDING_X * 2
            desired_width = next((width for chars, width in LONG_CELL_WIDTHS if len(text) > chars), single_line_width)
            word_width = text_width(draw, max(text.split() or [text], key=len), font) + CELL_PADDING_X * 2
            natural_width = max(natural_width, desired_width, word_width)
        widths.append(min(natural_width, MAX_COLUMN_WIDTH))
    total_width = sum(widths)
    if total_width <= MAX_IMAGE_WIDTH:
        return widths
    scale = MAX_IMAGE_WIDTH / total_width
    minimum = max(90, min(MIN_COLUMN_WIDTH, MAX_IMAGE_WIDTH // max(len(widths), 1)))
    return [max(minimum, int(width * scale)) for width in widths]


def _wrap_cell_text(text: str, *, max_width: int, font: Font, draw: ImageDraw.ImageDraw) -> list[str]:
    """Greedy word wrap of a cleaned single-line cell; words wider than the cell break by character."""
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}" if current else word
        if text_width(draw, candidate, font) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
        current = word if text_width(draw, word, font) <= max_width else ""
        if current:
            continue
        for char in word:
            if current and text_width(draw, current + char, font) > max_width:
                lines.append(current)
                current = ""
            current += char
    if current:
        lines.append(current)
    return lines or [""]


def _clean_cell(text: str) -> str:
    cleaned = unicodedata.normalize("NFKC", text.strip()).translate(CELL_TEXT_TRANSLATION)
    cleaned = CITATION_RE.sub("", cleaned)
    cleaned = PRIVATE_USE_RE.sub(" ", cleaned)
    cleaned = INVISIBLE_RE.sub("", cleaned)
    cleaned = re.sub(r"【[^】]{1,80}】", "", cleaned)
    cleaned = re.sub(r"\[\^[^\]]+\]", "", cleaned)
    cleaned = re.sub(r"\*\*(.*?)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"__(.*?)__", r"\1", cleaned)
    cleaned = re.sub(r"`([^`]*)`", r"\1", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) <= MAX_CELL_CHARS:
        return cleaned
    return textwrap.shorten(cleaned, width=MAX_CELL_CHARS, placeholder="...")
