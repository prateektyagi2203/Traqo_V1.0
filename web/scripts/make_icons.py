"""Generate the Traqo PWA icons from one vector description (redraw of traqo_icon_180.png).

Run from the repo root:  .venv\\Scripts\\python.exe web\\scripts\\make_icons.py
Writes web/public/: traqo-logo.svg, favicon.svg, favicon.ico, pwa-192.png, pwa-512.png, pwa-maskable-512.png,
apple-touch-icon.png (180, square: iOS rounds it) and badge-96.png (white glyph for Android notification badges).
"""
import os

import numpy as np
from PIL import Image, ImageDraw

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "public")
C1, C2 = (0x2C, 0x5E, 0xEA), (0x48, 0x4A, 0xE6)   # gradient top-left -> bottom-right
LINE = (0xA5, 0xC8, 0xFF)
RADIUS = 108                                       # corner radius on the 512 grid

# Glyph on a 512 grid (scaled from the 180 px original).
HOLLOW = {"wick": (176, 122, 318), "body": (142, 176, 210, 293)}
FILLED = {"wick": (336, 108, 313), "body": (301, 162, 370, 259)}
TREND = [(85, 370), (185, 321), (256, 341), (392, 205)]
DOT_R, CANDLE_W, LINE_W = 22, 10, 11


def svg(rounded: bool = True) -> str:
    hx, hy0, hy1 = HOLLOW["wick"]
    fx, fy0, fy1 = FILLED["wick"]
    bx0, by0, bx1, by1 = HOLLOW["body"]
    cx0, cy0, cx1, cy1 = FILLED["body"]
    pts = " ".join(f"{x},{y}" for x, y in TREND)
    rx = RADIUS if rounded else 0
    hexc = lambda c: "#%02X%02X%02X" % c  # noqa: E731
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
    <stop offset="0" stop-color="{hexc(C1)}"/><stop offset="1" stop-color="{hexc(C2)}"/></linearGradient></defs>
  <rect width="512" height="512" rx="{rx}" fill="url(#g)"/>
  <g stroke="#fff" stroke-width="{CANDLE_W}" stroke-linecap="round" fill="none">
    <line x1="{hx}" y1="{hy0}" x2="{hx}" y2="{by0}"/><line x1="{hx}" y1="{by1}" x2="{hx}" y2="{hy1}"/>
    <rect x="{bx0}" y="{by0}" width="{bx1 - bx0}" height="{by1 - by0}"/>
    <line x1="{fx}" y1="{fy0}" x2="{fx}" y2="{fy1}"/>
    <rect x="{cx0}" y="{cy0}" width="{cx1 - cx0}" height="{cy1 - cy0}" fill="#fff"/>
  </g>
  <polyline points="{pts}" fill="none" stroke="{hexc(LINE)}" stroke-width="{LINE_W}" stroke-linecap="round" stroke-linejoin="round"/>
  <circle cx="{TREND[-1][0]}" cy="{TREND[-1][1]}" r="{DOT_R}" fill="{hexc(LINE)}"/>
</svg>
"""


def render(size: int, *, rounded: bool, glyph_scale: float = 1.0, background: bool = True,
           mono: bool = False) -> Image.Image:
    ss = 4
    n = size * ss
    k = n / 512

    def p(x, y):  # glyph point -> canvas, scaled about the centre
        return ((256 + (x - 256) * glyph_scale) * k, (256 + (y - 256) * glyph_scale) * k)

    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    if background:
        t = np.add.outer(np.arange(n), np.arange(n)) / (2 * (n - 1))
        grad = np.stack([C1[i] + (C2[i] - C1[i]) * t for i in range(3)] + [np.full((n, n), 255.0)], -1)
        bg = Image.fromarray(grad.astype(np.uint8), "RGBA")
        mask = Image.new("L", (n, n), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, n - 1, n - 1), radius=RADIUS * k if rounded else 0, fill=255)
        img.paste(bg, (0, 0), mask)
    d = ImageDraw.Draw(img)
    white = (255, 255, 255, 255)
    line_c = white if mono else LINE + (255,)
    cw = max(1, round(CANDLE_W * k * glyph_scale))
    lw = max(1, round(LINE_W * k * glyph_scale))

    def seg(a, b, w, c):
        d.line([a, b], fill=c, width=w)
        for q in (a, b):
            d.ellipse((q[0] - w / 2, q[1] - w / 2, q[0] + w / 2, q[1] + w / 2), fill=c)

    hx, hy0, hy1 = HOLLOW["wick"]
    bx0, by0, bx1, by1 = HOLLOW["body"]
    seg(p(hx, hy0), p(hx, by0), cw, white)
    seg(p(hx, by1), p(hx, hy1), cw, white)
    d.rectangle((*p(bx0 - CANDLE_W / 2, by0 - CANDLE_W / 2), *p(bx1 + CANDLE_W / 2, by1 + CANDLE_W / 2)),
                outline=white, width=cw)
    fx, fy0, fy1 = FILLED["wick"]
    cx0, cy0, cx1, cy1 = FILLED["body"]
    seg(p(fx, fy0), p(fx, fy1), cw, white)
    d.rectangle((*p(cx0 - CANDLE_W / 2, cy0 - CANDLE_W / 2), *p(cx1 + CANDLE_W / 2, cy1 + CANDLE_W / 2)), fill=white)
    pts = [p(x, y) for x, y in TREND]
    for a, b in zip(pts, pts[1:]):
        seg(a, b, lw, line_c)
    r = DOT_R * k * glyph_scale
    x, y = pts[-1]
    d.ellipse((x - r, y - r, x + r, y + r), fill=line_c)
    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "traqo-logo.svg"), "w", encoding="utf-8") as f:
        f.write(svg())
    with open(os.path.join(OUT, "favicon.svg"), "w", encoding="utf-8") as f:
        f.write(svg())
    render(192, rounded=True).save(os.path.join(OUT, "pwa-192.png"))
    render(512, rounded=True).save(os.path.join(OUT, "pwa-512.png"))
    render(512, rounded=False, glyph_scale=0.8).save(os.path.join(OUT, "pwa-maskable-512.png"))
    render(180, rounded=False, glyph_scale=0.9).convert("RGB").save(os.path.join(OUT, "apple-touch-icon.png"))
    render(96, rounded=False, background=False, mono=True).save(os.path.join(OUT, "badge-96.png"))
    render(64, rounded=True).save(os.path.join(OUT, "favicon.ico"), sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
    print("icons written to", OUT)


if __name__ == "__main__":
    main()
