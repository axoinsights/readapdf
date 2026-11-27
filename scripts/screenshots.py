#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Regenerate the README screenshots in docs/img/ with a real app instance and headless Chromium.

Starts ``app.py`` with the dummy TTS backend on a temporary data dir, uploads a 3-chapter sample PDF through the
public API, waits for the render, and captures the library, the player (desktop and phone, with the read-along
mid-chapter) and the sign-in page. Needs ``pip install playwright pymupdf`` and ``playwright install chromium``.

    python3 scripts/screenshots.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pymupdf
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "img"
PORT = int(os.environ.get("SCREENSHOT_PORT", "5094"))
BASE = f"http://127.0.0.1:{PORT}"

# Sample text: the opening of "Pride and Prejudice" by Jane Austen (1813), in the public domain.
CHAPTERS = [
    (
        "Chapter 1",
        [
            "It is a truth universally acknowledged, that a single man in possession of a good fortune, must be in "
            "want of a wife. However little known the feelings or views of such a man may be on his first entering "
            "a neighbourhood, this truth is so well fixed in the minds of the surrounding families, that he is "
            "considered the rightful property of some one or other of their daughters.",
            "\"My dear Mr. Bennet,\" said his lady to him one day, \"have you heard that Netherfield "
            "Park is let at last?\" Mr. Bennet replied that he had not.",
            "\"But it is,\" returned she; \"for Mrs. Long has just been here, and she told me all about "
            "it.\" Mr. Bennet made no answer.",
        ],
    ),
    (
        "Chapter 2",
        [
            "Mr. Bennet was among the earliest of those who waited on Mr. Bingley. He had always intended to visit "
            "him, though to the last always assuring his wife that he should not go; and till the evening after the "
            "visit was paid she had no knowledge of it. It was then disclosed in the following manner.",
        ],
    ),
    (
        "Chapter 3",
        [
            "Not all that Mrs. Bennet, however, with the assistance of her five daughters, could ask on the "
            "subject, was sufficient to draw from her husband any satisfactory description of Mr. Bingley. They "
            "attacked him in various ways, with barefaced questions, ingenious suppositions, and distant "
            "surmises; but he eluded the skill of them all.",
        ],
    ),
]


def build_pdf(path: Path) -> None:
    doc = pymupdf.open()
    doc.set_metadata({"title": "Pride and Prejudice (sample)"})
    for heading, paragraphs in CHAPTERS:
        page = doc.new_page()
        page.insert_text((72, 90), heading, fontsize=22)
        y = 130.0
        for text in paragraphs:
            rect = pymupdf.Rect(72, y, 523, y + 160)
            page.insert_textbox(rect, text, fontsize=11)
            y += 110
    doc.save(str(path))
    doc.close()


def start_server(data_dir: str, auth: str) -> subprocess.Popen:
    env = dict(
        os.environ,
        PDF2AUDIO_TTS="dummy",
        PDF2AUDIO_AUTH=auth,
        PDF2AUDIO_HOST="127.0.0.1",
        PDF2AUDIO_PORT=str(PORT),
        PDF2AUDIO_DATA=data_dir,
        PYTHONDONTWRITEBYTECODE="1",
    )
    proc = subprocess.Popen([sys.executable, "app.py"], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    for _ in range(100):
        try:
            urllib.request.urlopen(BASE + "/api/v1/health", timeout=2).read()
            return proc
        except OSError:
            if proc.poll() is not None:
                raise RuntimeError("server exited while starting")
            time.sleep(0.2)
    proc.kill()
    raise RuntimeError("server did not start")


def stop_server(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="p2a-shots-") as tmp:
        pdf = Path(tmp) / "pride-and-prejudice-sample.pdf"
        build_pdf(pdf)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            server = start_server(str(Path(tmp) / "data-open"), "off")
            try:
                api = pw.request.new_context(base_url=BASE)
                reply = api.post(
                    "/api/v1/books",
                    multipart={
                        "file": {"name": pdf.name, "mimeType": "application/pdf", "buffer": pdf.read_bytes()},
                        "language": "en",
                    },
                )
                if not reply.ok:
                    raise RuntimeError(f"upload failed: {reply.status} {reply.text()[:200]}")
                book_id = reply.json()["id"]
                for _ in range(120):
                    book = api.get(f"/api/v1/books/{book_id}").json()
                    if book.get("status") == "done":
                        break
                    if book.get("status") == "error":
                        raise RuntimeError(f"render failed: {book.get('error')}")
                    time.sleep(0.5)
                else:
                    raise RuntimeError("render did not finish in 60 s")

                desktop = browser.new_context(viewport={"width": 1280, "height": 800})
                page = desktop.new_page()
                page.goto(BASE + "/")
                page.wait_for_load_state("networkidle")
                page.screenshot(path=str(OUT / "library-desktop.png"), full_page=True)
                page.goto(f"{BASE}/book/{book_id}")
                page.wait_for_load_state("networkidle")
                page.screenshot(path=str(OUT / "player-desktop.png"))
                desktop.close()

                phone = browser.new_context(
                    viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True
                )
                page = phone.new_page()
                page.goto(f"{BASE}/book/{book_id}")
                page.wait_for_load_state("networkidle")
                page.evaluate("document.querySelector('audio').currentTime = 3")
                page.wait_for_selector(".is-lit", timeout=10000)
                page.screenshot(path=str(OUT / "player-phone.png"))
                phone.close()
                api.dispose()
            finally:
                stop_server(server)

            server = start_server(str(Path(tmp) / "data-auth"), "on")
            try:
                ctx = browser.new_context(viewport={"width": 640, "height": 480})
                page = ctx.new_page()
                page.goto(BASE + "/login")
                page.wait_for_load_state("networkidle")
                page.screenshot(path=str(OUT / "login.png"))
                ctx.close()
            finally:
                stop_server(server)
            browser.close()
    for png in sorted(OUT.glob("*.png")):
        print(f"{png.relative_to(ROOT)}  {png.stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
