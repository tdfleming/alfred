"""Generate Alfred's app, menu-bar, and HUD images from images/alfred-logo.jpeg.

Run on macOS from the repo root (Pillow comes from the sidecar environment):
    uv run --project sidecar python scripts/generate-icons.py
"""

import math
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
ICONS = ROOT / "apps/desktop/src-tauri/icons"
ASSETS = ROOT / "apps/desktop/src/assets"

# Square around the emblem in the source artwork, ending above the wordmark.
EMBLEM_CENTER = (1343, 614)
EMBLEM_SIDE = 856

# Apple's icon grid: an 824px rounded square centered on a 1024px canvas.
CANVAS, BODY, RADIUS = 1024, 824, 185


def emblem() -> Image.Image:
    cx, cy = EMBLEM_CENTER
    half = EMBLEM_SIDE // 2
    art = Image.open(ROOT / "images/alfred-logo.jpeg").convert("RGB")
    return art.crop((cx - half, cy - half, cx + half, cy + half))


def app_icon(art: Image.Image) -> Image.Image:
    scale = 4
    mask = Image.new("L", (BODY * scale, BODY * scale), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, BODY * scale - 1, BODY * scale - 1), RADIUS * scale, fill=255
    )
    body = art.resize((BODY, BODY), Image.Resampling.LANCZOS).convert("RGBA")
    body.putalpha(mask.resize((BODY, BODY), Image.Resampling.LANCZOS))
    icon = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    margin = (CANVAS - BODY) // 2
    icon.paste(body, (margin, margin))
    return icon


def faded_emblem(art: Image.Image, size: int) -> Image.Image:
    """Fade the emblem's backdrop out so it blends into the HUD."""
    fade = Image.new("L", art.size, 0)
    inset = round(EMBLEM_SIDE * 0.05)
    ImageDraw.Draw(fade).ellipse(
        (inset, inset, EMBLEM_SIDE - inset, EMBLEM_SIDE - inset), fill=255
    )
    fade = fade.filter(ImageFilter.GaussianBlur(EMBLEM_SIDE * 0.025))
    result = art.convert("RGBA")
    result.putalpha(fade)
    return result.resize((size, size), Image.Resampling.LANCZOS)


def tray_icon(size: int = 44) -> Image.Image:
    """Draw the orb and bow tie in one color; macOS tints it for the menu bar."""
    s = 16
    ink = Image.new("L", (size * s, size * s), 0)
    draw = ImageDraw.Draw(ink)

    def pts(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
        return [(x * s, y * s) for x, y in points]

    draw.ellipse((9 * s, 2 * s, 35 * s, 28 * s), outline=255, width=round(3 * s))
    wave = [
        (x / 4, 15 + 4 * math.sin((x / 4 - 13) / 18 * 2 * math.pi)) for x in range(52, 125)
    ]
    draw.line(pts(wave), fill=255, width=round(2.4 * s), joint="curve")
    draw.polygon(pts([(9, 31), (20, 35), (20, 38), (9, 42)]), fill=255)
    draw.polygon(pts([(35, 31), (24, 35), (24, 38), (35, 42)]), fill=255)
    draw.rounded_rectangle((19 * s, 34 * s, 25 * s, 39 * s), 1.5 * s, fill=255)

    alpha = ink.resize((size, size), Image.Resampling.LANCZOS)
    black = Image.new("L", alpha.size, 0)
    return Image.merge("RGBA", (black, black, black, alpha))


def write_icns(icon: Image.Image, target: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "icon.iconset"
        iconset.mkdir()
        for points in (16, 32, 128, 256, 512):
            for factor, suffix in ((1, ""), (2, "@2x")):
                px = points * factor
                icon.resize((px, px), Image.Resampling.LANCZOS).save(
                    iconset / f"icon_{points}x{points}{suffix}.png"
                )
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(target)], check=True)


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    art = emblem()
    icon = app_icon(art)
    for name, px in (("32x32", 32), ("128x128", 128), ("128x128@2x", 256), ("icon", 512)):
        icon.resize((px, px), Image.Resampling.LANCZOS).save(ICONS / f"{name}.png", optimize=True)
    write_icns(icon, ICONS / "icon.icns")
    tray_icon().save(ICONS / "tray.png", optimize=True)
    faded_emblem(art, 384).save(ASSETS / "alfred-emblem.webp", quality=90)


if __name__ == "__main__":
    main()
