"""Draw the bot's branding: app icon, support server icon, profile banner and
the website's link preview and favicons.

Writes SVGs and PNGs to assets/branding/, and the website's copies to site/img/.
Rendered with headless Chrome (set CHROME to its path if it isn't in
/Applications); the lettering uses macOS's Avenir Next Condensed, like
assets/skus/.

    python scripts/make_branding.py
"""

from __future__ import annotations

import math
import os
import subprocess
import tempfile
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "assets" / "branding"
SITE = ROOT / "site" / "img"
CHROME = os.environ.get("CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")

INK = "#1c1820"
FONT = "font-family='Avenir Next Condensed, Arial Narrow, sans-serif'"
VIOLET = {"bg0": "#3f2f8f", "bg1": "#120e26", "rim0": "#c3b1ff", "rim1": "#8a6bff",
          "face0": "#7552f5", "face1": "#4526b4"}
GREEN = {"bg0": "#1c6b52", "bg1": "#081a15", "rim0": "#a5f3cf", "rim1": "#3fcf97",
         "face0": "#22a674", "face1": "#12694a"}


def hexagon(cx: float, cy: float, r: float) -> str:
    pts = [(cx + r * math.sin(math.radians(a)), cy - r * math.cos(math.radians(a)))
           for a in range(0, 360, 60)]
    return " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)


def defs(c: dict[str, str]) -> str:
    def grad(name, a, b):
        return (f"<linearGradient id='{name}' x2='0' y2='1'><stop offset='0' stop-color='{a}'/>"
                f"<stop offset='1' stop-color='{b}'/></linearGradient>")
    return (
        "<defs><radialGradient id='bg' cx='.5' cy='.45' r='.75'>"
        f"<stop offset='0' stop-color='{c['bg0']}'/><stop offset='1' stop-color='{c['bg1']}'/>"
        "</radialGradient>" + grad("rim", c["rim0"], c["rim1"]) + grad("face", c["face0"], c["face1"])
        + grad("white", "#ffffff", "#e4e2dc") + grad("gold", "#ffdc85", "#f0a91c") + "</defs>"
    )


def backdrop(w: int, h: int, r: float) -> str:
    """The honeycomb behind everything."""
    dx, dy = r * math.sqrt(3), r * 1.5
    cells = [
        f"<polygon points='{hexagon(col * dx + (row % 2) * dx / 2, row * dy, r)}'/>"
        for row in range(int(h / dy) + 2) for col in range(int(w / dx) + 2)
    ]
    return (f"<rect width='{w}' height='{h}' fill='url(#bg)'/><g fill='none' stroke='#fff' "
            f"stroke-opacity='.07' stroke-width='{r * .07:.1f}'>{''.join(cells)}</g>")


def badge(symbol: str) -> str:
    """The hexagon badge, centred on 0,0 with a radius of about 430."""
    return (
        f"<polygon points='{hexagon(0, 0, 400)}' fill='url(#rim)' stroke='{INK}' stroke-width='56' "
        "stroke-linejoin='round'/>"
        f"<polygon points='{hexagon(0, 0, 330)}' fill='url(#face)' stroke='{INK}' stroke-opacity='.35' "
        f"stroke-width='12' stroke-linejoin='round'/>{symbol}"
    )


def bars(scale: float = 1, y: float = 0) -> str:
    """Three rising bars, the tallest in gold."""
    rects = "".join(
        f"<rect x='{x}' y='{170 - h}' width='104' height='{h}' rx='20' fill='url(#{fill})' "
        f"stroke='{INK}' stroke-width='30' paint-order='stroke'/>"
        for x, h, fill in ((-190, 130, "white"), (-52, 225, "white"), (86, 340, "gold"))
    )
    return f"<g transform='translate(0 {y}) scale({scale})'>{rects}</g>"


def bubble() -> str:
    return (
        f"<path d='M-150 -190 H150 Q220 -190 220 -120 V60 Q220 130 150 130 H0 L-100 225 V130 H-150 "
        f"Q-220 130 -220 60 V-120 Q-220 -190 -150 -190 Z' fill='url(#white)' stroke='{INK}' "
        "stroke-width='30' stroke-linejoin='round'/>"
        "<g fill='#157a57'><circle cx='-105' cy='-30' r='34'/><circle cy='-30' r='34'/>"
        "<circle cx='105' cy='-30' r='34'/></g>"
    )


def text(x, y, size, value, *, fill="url(#white)", weight=900, outline=True) -> str:
    edge = (f"stroke='{INK}' stroke-width='{size * .15:.0f}' stroke-linejoin='round' paint-order='stroke'"
            if outline else "")
    return (f"<text x='{x}' y='{y}' {FONT} font-weight='{weight}' font-size='{size}' "
            f"fill='{fill}' {edge}>{value}</text>")


def svg(w: int, h: int, colors: dict[str, str], body: str, cell: float) -> str:
    return (f"<svg xmlns='http://www.w3.org/2000/svg' width='{w}' height='{h}' "
            f"viewBox='0 0 {w} {h}'>{defs(colors)}{backdrop(w, h, cell)}{body}</svg>")


def place(content: str, x: float, y: float, scale: float) -> str:
    return f"<g transform='translate({x} {y}) scale({scale})'>{content}</g>"


def images() -> dict[str, tuple[int, int, str]]:
    bot, help_ = badge(bars()), badge(bubble())
    # Discord crops icons to a circle and lays the avatar over the banner's
    # lower left, so the badge stays clear of corners and the text sits right.
    return {
        "icon": (1024, 1024, svg(1024, 1024, VIOLET, place(bot, 512, 512, 1), 74)),
        "support-server-icon": (1024, 1024, svg(1024, 1024, GREEN, place(help_, 512, 512, 1), 74)),
        "banner": (1360, 480, svg(
            1360, 480, VIOLET,
            text(520, 215, 108, "LASTZ ASSISTANT")
            + text(524, 295, 50, "Screenshots in. Leaderboards out.", weight=600, fill="#d9d0ff", outline=False),
            74)),
        "link-preview": (1200, 630, svg(
            1200, 630, VIOLET,
            place(bot, 235, 315, .42)
            + text(455, 270, 98, "LASTZ ASSISTANT")
            + text(459, 350, 46, "Your alliance's stats, from screenshots", weight=600, fill="#fff", outline=False)
            + text(459, 404, 46, "to leaderboards, in Discord.", weight=600, fill="#fff", outline=False),
            74)),
    }


def render(source: Path, target: Path, w: int, h: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / "page.html"
        page.write_text(f"<style>*{{margin:0}}svg{{display:block}}</style>{source.read_text()}")
        # Taller than the image: headless Chrome's viewport can come up short.
        shot = Path(tmp) / "shot.png"
        subprocess.run(
            [CHROME, "--headless", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
             f"--user-data-dir={tmp}/profile", f"--window-size={w},{h + 200}", f"--screenshot={shot}",
             page.as_uri()],
            check=True, capture_output=True, timeout=60,
        )
        Image.open(shot).convert("RGB").crop((0, 0, w, h)).save(target, optimize=True)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, (w, h, source) in images().items():
        path = OUT / f"{name}.svg"
        path.write_text(source + "\n")
        render(path, path.with_suffix(".png"), w, h)
        print(path.with_suffix(".png").relative_to(ROOT))
    icon = Image.open(OUT / "icon.png")
    for name, size in (("favicon", 48), ("apple-touch-icon", 180)):
        icon.resize((size, size), Image.LANCZOS).save(SITE / f"{name}.png", optimize=True)
    Image.open(OUT / "link-preview.png").save(SITE / "link-preview.png", optimize=True)


if __name__ == "__main__":
    main()
