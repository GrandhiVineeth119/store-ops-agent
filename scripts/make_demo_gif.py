"""Render the scripted demo as an animated terminal GIF.

    python scripts/make_demo_gif.py                 writes docs/demo.gif
    python scripts/make_demo_gif.py --out x.gif

It runs `scripts/demo.py` for real (scripted mode, no API key), captures its
output, and replays it line by line in a scrolling terminal window. Nothing in
the GIF is typed by hand, so it cannot drift from what the demo prints.
Needs Pillow.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent

COLS, ROWS = 100, 30
PAD = 16
BAR = 28

BG = (24, 26, 33)
BAR_BG = (38, 41, 51)
FG = (214, 218, 226)
DIM = (128, 134, 148)
CYAN = (110, 200, 230)
GREEN = (130, 210, 140)
RED = (240, 110, 110)
YELLOW = (235, 200, 110)

FONT_CANDIDATES = [
    "C:/Windows/Fonts/consola.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
]


def load_font(size: int = 15) -> ImageFont.FreeTypeFont:
    for path in FONT_CANDIDATES:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def capture_demo() -> list[str]:
    # demo.py seeds its own world, so there is nothing to prepare first.
    out =subprocess.run([sys.executable, "scripts/demo.py"], cwd=ROOT, check=True,
                         capture_output=True, text=True).stdout
    lines: list[str] = []
    for raw in out.rstrip().splitlines():
        if len(raw) <= COLS:
            lines.append(raw)
            continue
        indent = len(raw) - len(raw.lstrip())
        lines.extend(textwrap.wrap(raw, COLS, subsequent_indent=" " * (indent + 9)))
    # Strip the leading blank line demo.py prints before its first header.
    while lines and not lines[0].strip():
        lines.pop(0)
    return lines


def colour(line: str) -> tuple[int, int, int]:
    s = line.strip()
    if s.startswith("$ "):
        return YELLOW
    if set(s) == {"-"}:
        return DIM
    if "BLOCKED" in s or "DENIED" in s:
        return RED
    if s.isupper() or (s and s.split("  ")[0].isupper() and not s[0].isdigit()):
        return CYAN
    if s.endswith(" clean") or s.endswith("-> ok") or "committed" in s or s.startswith("acted"):
        return GREEN
    return FG


def render(screen: list[str], font, cell_w: int, cell_h: int) -> Image.Image:
    w = PAD * 2 + COLS * cell_w
    h = BAR + PAD * 2 + ROWS * cell_h
    img = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, w, BAR], fill=BAR_BG)
    for i, c in enumerate([(237, 106, 94), (245, 191, 79), (98, 197, 84)]):
        d.ellipse([12 + i * 20, 9, 24 + i * 20, 21], fill=c)
    d.text((w // 2, BAR // 2), "store-ops-agent - python scripts/demo.py",
           fill=DIM, font=font, anchor="mm")
    for row, line in enumerate(screen[-ROWS:]):
        d.text((PAD, BAR + PAD + row * cell_h), line, fill=colour(line), font=font)
    return img


def build(out: Path) -> None:
    font = load_font()
    cell_w = round(font.getlength("M"))
    cell_h = int(font.size * 1.35)
    lines = capture_demo()

    frames: list[Image.Image] = []
    durations: list[int] = []

    def snap(screen: list[str], ms: int) -> None:
        frames.append(render(screen, font, cell_w, cell_h))
        durations.append(ms)

    cmd = "$ python scripts/demo.py"
    snap([], 600)
    for i in range(2, len(cmd) + 1, 2):
        snap([cmd[:i]], 45)
    snap([cmd], 500)

    screen = [cmd, ""]
    for i, line in enumerate(lines):
        screen.append(line)
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        # Pause at the end of each section (a blank line before the next rule).
        if not line.strip() and set(nxt.strip()) == {"-"}:
            snap(screen, 900)
        elif "BLOCKED" in line or "DENIED" in line:
            snap(screen, 1400)
        else:
            snap(screen, 70)
    snap(screen, 5000)

    out.parent.mkdir(parents=True, exist_ok=True)
    pal = [f.convert("P", palette=Image.ADAPTIVE, colors=32) for f in frames]
    pal[0].save(out, save_all=True, append_images=pal[1:], duration=durations,
                loop=0, optimize=True, disposal=1)
    print(f"wrote {out}  ({len(frames)} frames, {out.stat().st_size // 1024} KiB)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=ROOT / "docs" / "demo.gif")
    build(ap.parse_args().out)


if __name__ == "__main__":
    main()
