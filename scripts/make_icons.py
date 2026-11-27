#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Regenerate the PWA icons: ``static/icons/icon.svg`` and the three PNGs.

    python3 scripts/make_icons.py

The glyph is an open book with a sound wave over it on ``#2b5f57``.  The PNGs
are rasterized with pymupdf (already a dependency) and committed, so the app
never needs this script at runtime.  The maskable icon keeps the glyph inside
the central safe zone so Android can crop it to any shape.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf

OUT = Path(__file__).resolve().parent.parent / "static" / "icons"
BG = "#2b5f57"


def svg(glyph_scale: float = 1.0) -> str:
    """512x512 icon; ``glyph_scale`` shrinks the glyph around the centre (maskable safe zone)."""
    shift = 256 * (1 - glyph_scale)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512">'
        f'<rect width="512" height="512" fill="{BG}"/>'
        f'<g transform="translate({shift:.2f} {shift + 64 * glyph_scale:.2f}) scale({glyph_scale})" fill="none" stroke="#ffffff" '
        'stroke-width="22" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M96 300c40-24 100-24 160 12 60-36 120-36 160-12v-96c-40-24-100-24-160 12-60-36-120-36-160-12z"/>'
        '<path d="M256 216v96"/>'
        '<path d="M176 128c24-24 56-24 80 0" stroke-width="18"/>'
        '<path d="M336 128c-24-24-56-24-80 0" stroke-width="18"/>'
        '<path d="M140 100c34-40 82-52 116-52s82 12 116 52" stroke-width="14" opacity="0.6"/>'
        "</g></svg>"
    )


def render(markup: str, size: int, target: Path) -> None:
    doc = pymupdf.open(stream=markup.encode("utf-8"), filetype="svg")
    page = doc[0]
    zoom = size / float(page.rect.width)
    page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).save(str(target))
    doc.close()


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "icon.svg").write_text(svg(), encoding="utf-8")
    render(svg(), 192, OUT / "icon-192.png")
    render(svg(), 512, OUT / "icon-512.png")
    render(svg(0.7), 512, OUT / "icon-maskable-512.png")
    print("wrote", ", ".join(sorted(p.name for p in OUT.iterdir())))


if __name__ == "__main__":
    main()
