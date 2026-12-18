"""Render the app icons: python scripts/make_icons.py"""
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "web" / "static"
BLUE, GREEN, DARK = (91, 143, 245), (110, 231, 168), (11, 14, 18)


def icon(size: int) -> Image.Image:
    scale = size / 512
    stroke = max(1, round(22 * scale))
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    def box(coords, radius, **pen):
        draw.rounded_rectangle([round(value * scale) for value in coords], radius=round(radius * scale), **pen)

    box((0, 0, 511, 511), 112, fill=DARK)
    box((88, 132, 344, 308), 18, outline=BLUE, width=stroke)
    draw.line([164 * scale, 352 * scale, 268 * scale, 352 * scale], fill=BLUE, width=stroke)
    box((318, 204, 436, 400), 22, fill=DARK, outline=GREEN, width=stroke)
    draw.line([360 * scale, 372 * scale, 394 * scale, 372 * scale], fill=GREEN, width=max(1, round(14 * scale)))
    return image


for side in (192, 512):
    icon(side).save(OUT / f"icon-{side}.png")
    print("wrote", OUT / f"icon-{side}.png")
