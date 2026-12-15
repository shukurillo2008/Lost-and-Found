"""Printable QR shelf labels as a PDF (course bonus: "printable QR label (PDF)").

Each label is drawn with Pillow at 300 dpi — QR code on the left, shelf code,
title, category and dates on the right — and the labels are laid out on A4
pages, 3 across and 7 down (62 x 38 mm stickers). Pillow writes the pages
straight to a multi-page PDF, so no extra PDF library is needed.

Text uses DejaVu Sans (installed in the Docker image by ``fonts-dejavu-core``)
so Uzbek and Cyrillic titles print correctly; when that font is missing, e.g.
on a developer machine, Pillow's built-in font is used instead.
"""
import io
from dataclasses import dataclass
from pathlib import Path

import segno
from PIL import Image, ImageDraw, ImageFont

DPI = 300
MM = DPI / 25.4  # pixels per millimetre

PAGE_W, PAGE_H = round(210 * MM), round(297 * MM)  # A4 portrait
LABEL_W, LABEL_H = round(62 * MM), round(38 * MM)
COLUMNS, ROWS = 3, 7
LABELS_PER_PAGE = COLUMNS * ROWS
GAP = round(3 * MM)
PADDING = round(2.5 * MM)
QR_SIZE = LABEL_H - 2 * PADDING

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
)
BOLD_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
)


@dataclass
class LabelData:
    target: str      # URL the QR code opens
    shelf_code: str
    title: str
    category: str
    item_id: int
    received: str    # dd.mm.yyyy
    keep_until_label: str  # translated "Keep until"
    keep_until: str        # dd.mm.yyyy


def _font(candidates, size):
    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size)


def _fit(draw, text, font, width):
    """``text`` shortened with an ellipsis so it fits in ``width`` pixels."""
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text.rstrip() + "…"


def _wrap(draw, text, font, width, max_lines):
    """Greedy word wrap into at most ``max_lines`` lines (last one ellipsised)."""
    lines, current = [], ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if current and draw.textlength(candidate, font=font) > width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = _fit(draw, lines[-1] + " …", font, width)
    return [_fit(draw, line, font, width) for line in lines]


def _qr_image(target):
    buffer = io.BytesIO()
    segno.make(target, error="m").save(buffer, kind="png", scale=10, border=1)
    buffer.seek(0)
    return Image.open(buffer).convert("L").resize((QR_SIZE, QR_SIZE), Image.NEAREST)


def _draw_label(label: LabelData):
    image = Image.new("L", (LABEL_W, LABEL_H), 255)
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, LABEL_W - 1, LABEL_H - 1], outline=0, width=3)
    image.paste(_qr_image(label.target), (PADDING, PADDING))

    left = PADDING * 2 + QR_SIZE
    width = LABEL_W - left - PADDING
    code_font = _font(BOLD_FONT_CANDIDATES, 64)
    title_font = _font(BOLD_FONT_CANDIDATES, 30)
    meta_font = _font(FONT_CANDIDATES, 26)

    y = PADDING
    draw.text((left, y), _fit(draw, label.shelf_code, code_font, width), font=code_font, fill=0)
    y += 80
    for line in _wrap(draw, label.title, title_font, width, max_lines=2):
        draw.text((left, y), line, font=title_font, fill=0)
        y += 36
    y += 6
    for line in (label.category, f"#{label.item_id} · {label.received}", label.keep_until_label):
        draw.text((left, y), _fit(draw, line, meta_font, width), font=meta_font, fill=0)
        y += 32
    draw.text((left, y), label.keep_until, font=title_font, fill=0)
    return image


def build_labels_pdf(labels: list[LabelData]) -> bytes:
    """All labels as one PDF, 21 per A4 page; an empty list gives one blank page."""
    pages = []
    grid_w = COLUMNS * LABEL_W + (COLUMNS - 1) * GAP
    grid_h = ROWS * LABEL_H + (ROWS - 1) * GAP
    origin_x, origin_y = (PAGE_W - grid_w) // 2, (PAGE_H - grid_h) // 2
    for start in range(0, max(len(labels), 1), LABELS_PER_PAGE):
        page = Image.new("L", (PAGE_W, PAGE_H), 255)
        for index, label in enumerate(labels[start:start + LABELS_PER_PAGE]):
            row, column = divmod(index, COLUMNS)
            page.paste(
                _draw_label(label),
                (origin_x + column * (LABEL_W + GAP), origin_y + row * (LABEL_H + GAP)),
            )
        pages.append(page)

    out = io.BytesIO()
    pages[0].save(out, format="PDF", resolution=DPI, save_all=True, append_images=pages[1:])
    return out.getvalue()
