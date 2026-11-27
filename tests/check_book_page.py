#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Structural check for the book page (templates + player.js + read-along CSS).

A plain script, no pytest and no app import: it reads the three files that make
the read-along player and asserts the seams between them are still wired --
the template renders one ``span`` per word in the same order align.json lists
them, player.js follows that class name and posts the position, and app.css
styles it.  Run: ``python3 tests/check_book_page.py``.
"""

from __future__ import annotations

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC = os.path.join(ROOT, "static")

BOOK_HTML = os.path.join(ROOT, "templates", "book.html")
PLAYER_JS = os.path.join(ROOT, "static", "js", "player.js")
APP_CSS = os.path.join(ROOT, "static", "css", "app.css")


def read(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def strip_css_comments(css: str) -> str:
    """CSS with comments removed (quoted values kept, for url() scanning)."""
    return re.sub(r"/\*.*?\*/", " ", css, flags=re.S)


def css_path(target: str) -> str:
    """Resolve an ``url(...)`` target written from static/css/ to a real path."""
    target = target.strip().strip('"\'').split("?")[0].split("#")[0]
    if not target or target.startswith(("data:", "http:", "https:", "//")):
        return ""
    if target.startswith("/static/"):
        return os.path.join(STATIC, target[len("/static/") :])
    return os.path.normpath(os.path.join(STATIC, "css", target))


def main() -> int:
    failures: list[str] = []

    def check(ok: bool, message: str) -> None:
        if not ok:
            failures.append(message)

    for path in (BOOK_HTML, PLAYER_JS, APP_CSS):
        if not os.path.isfile(path):
            print(f"missing file: {os.path.relpath(path, ROOT)}")
            return 1

    book = read(BOOK_HTML)
    js = read(PLAYER_JS)
    css = read(APP_CSS)
    bare = strip_css_comments(css)

    # (a) the page carries the landmarks, the data island and both actions
    for needle in ("readalong", "data-idx", "application/json", "download", "data-role=\"notice\""):
        check(needle in book, f"book.html: missing {needle!r}")
    check('id="bookdata"' in book, 'book.html: no <script id="bookdata"> data island')
    check('extends "base.html"' in book, "book.html: does not extend base.html")
    check('id="player"' in book, 'book.html: no <aside id="player">')

    # (b) words are server-rendered one span each, inside a Jinja for-loop
    loop = re.search(r"{%\s*for\b[^%]*%}(?:(?!{%\s*endfor).)*class=\"word\".*?{%\s*endfor\s*%}", book, re.S)
    check(loop is not None, 'book.html: no Jinja for-loop emitting class="word" spans')

    # (c) player.js follows the words, seeks and autosaves
    for needle in ("align.json", "is-lit", "api/position", "currentTime"):
        check(needle in js, f"player.js: missing {needle!r}")
    check("timeupdate" in js, "player.js: no timeupdate listener")

    # (d) the stylesheet is well formed and styles the lit word
    check(bare.count("{") == bare.count("}"), "app.css: unbalanced braces")
    check(re.search(r"\.word\.is-lit\s*\{[^}]*\}", bare) is not None, "app.css: no .word.is-lit rule")
    check(re.search(r"\.word\s*\{", bare) is not None, "app.css: no .word rule")

    # (e) nothing referenced by url() points at a file that is not on disk
    for target in set(re.findall(r"url\(\s*([^)]*?)\s*\)", bare)):
        path = css_path(target)
        if path and not os.path.isfile(path):
            failures.append(f"app.css: url({target}) does not exist on disk")

    # reading text stays on the self-hosted face with a plain serif fallback
    check(
        re.search(r'--font-read:[^;]*Georgia[^;]*"Times New Roman"[^;]*serif', css) is not None,
        "app.css: --font-read lacks the Georgia / Times New Roman / serif fallback",
    )

    if failures:
        for message in failures:
            print(message)
        return 1

    print("book page OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
