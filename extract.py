# SPDX-License-Identifier: AGPL-3.0-or-later
"""PDF text extraction + heuristic chapter detection for pdf2audio.

Public API::

    Extractor().extract(path) -> [{"title": str, "start_page": int, "blocks": [str, ...]}, ...]

``blocks`` are paragraph strings in reading order (top-to-bottom, then
left-to-right for two-column pages).  ``chapter_word_counts(chapters)`` returns
words per chapter.  Always at least one chapter is returned.

Detection strategy
------------------
1. Read every page with pymupdf (``page.get_text("dict")``) and group its spans
   into blocks: text, dominant font size, bounding box.
2. Drop noise: bare page numbers / folios, and text that repeats at the same
   position on >= 50 % of the pages in the page's top/bottom band (running
   headers and footers).
3. Compute the modal *body* font size (most characters).  A block is a heading
   when its dominant size >= body + ``config.HEADING_SIZE_DELTA`` pt, it is
   shorter than ``config.HEADING_MAX_CHARS`` chars and does not end in sentence
   punctuation.  Each heading opens a chapter.
4. No heading anywhere -> fallback: one chapter per
   ``config.FALLBACK_PAGES_PER_CHAPTER`` pages, titled ``"Pages 1-20"`` style.

The class is the pluggable seam for a future OCR extractor (a local OCR
service or Tesseract): subclass and override :meth:`Extractor._load` to return the same
per-page block dicts; everything downstream consumes the chapter dicts above.
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections import Counter
from typing import Any, Iterable

import config

# --- tuning knobs ----------------------------------------------------------

BODY_SIZE_PRECISION = 1  # decimals used when quantising font sizes
EDGE_ZONE_RATIO = 0.14  # top/bottom band of a page where running heads live
MIN_BLOCK_CHARS = 2  # shorter blocks are noise
REPEAT_PAGE_RATIO = 0.5  # same text at the same spot on >=50% of pages -> chrome

SENTENCE_ENDINGS = ".!?:;"
QUOTE_TAILERS = "\"'”’»)]}"

_WS_RE = re.compile(r"\s+")
_ROMAN_RE = re.compile(r"[ivxlcdm]+")

#: any unicode decimal digit counts as a numeral (folios, page numbers)
_DIGIT_CHARS = {ch for ch in map(chr, range(0x00B2, 0x0130)) if unicodedata.category(ch) == "Nd"} | set("0123456789")


# --- small text helpers ----------------------------------------------------


def clean_text(text: str) -> str:
    """Collapse whitespace (and drop soft hyphens) inside extracted text."""
    return _WS_RE.sub(" ", (text or "").replace("\u00ad", "")).strip()


def is_page_number(text: str) -> bool:
    """True for bare folios: ``3``, ``p. 12``, ``- 7 -``, ``xiv``."""
    stripped = clean_text(text).strip(".-–—_ ()[]")
    if not stripped or len(stripped) > 12:
        return False
    if all(ch in _DIGIT_CHARS for ch in stripped):
        return True
    return bool(_ROMAN_RE.fullmatch(stripped.lower()))


def ends_sentence(text: str) -> bool:
    """True when a block looks like running prose (ends with sentence punctuation)."""
    t = clean_text(text)
    if not t:
        return False
    if t[-1] in SENTENCE_ENDINGS:
        return True
    return len(t) > 1 and t[-2] in SENTENCE_ENDINGS and t[-1] in QUOTE_TAILERS


def _position_key(bbox: Iterable[float]) -> tuple[int, int]:
    """Quantised top-left corner of a block, used to spot repeated chrome."""
    x0, y0 = float(bbox[0]), float(bbox[1])
    return (round(x0 / 25.0), round(y0 / 25.0))


def _chrome_key(text: str) -> str:
    """Normalised text used to match repeated headers/footers."""
    return _WS_RE.sub("", clean_text(text)).casefold()[:40]


# --- extractor -------------------------------------------------------------


class Extractor:
    """Seam between a PDF file and the chapter/chunk pipeline."""

    #: pages per chapter when no heading is detected
    fallback_pages = int(config.FALLBACK_PAGES_PER_CHAPTER)
    #: pt above the modal body size required from a heading
    size_delta = float(config.HEADING_SIZE_DELTA)
    #: headings are short
    max_heading_chars = int(config.HEADING_MAX_CHARS)

    # -- public API --------------------------------------------------------

    def extract(self, path) -> list[dict[str, Any]]:
        """Extract ``path`` into chapters (always at least one)."""
        pages = self._clean_pages(self._load(path))
        headings = self._find_headings(pages)
        if headings:
            chapters = self._chapters_from_headings(headings, pages)
        else:
            chapters = self._chapters_from_pages(pages)
        return self._finalise(chapters, pages)

    # -- loading -----------------------------------------------------------

    def _load(self, path) -> list[list[dict[str, Any]]]:
        """Read the PDF with pymupdf -> per-page list of ``{text, size, bbox}``.

        Subclasses (OCR) only have to return that shape and never touch pymupdf.
        """
        import pymupdf  # lazy: keeps module import cheap and test friendly

        pages: list[list[dict[str, Any]]] = []
        doc = pymupdf.open(str(path))
        try:
            for page in doc:
                height = float(page.rect.height or 0.0)
                blocks: list[dict[str, Any]] = []
                for raw in doc.get_page_text(page.number, "dict").get("blocks", []):
                    if int(raw.get("type", 0)) != 0:  # text blocks only
                        continue
                    lines = self._line_texts(raw)
                    text = clean_text(" ".join(lines))
                    if not text:
                        continue
                    bbox = [float(v) for v in (raw.get("bbox") or (0.0, 0.0, 0.0, 0.0))]
                    blocks.append({"text": text, "size": self._dominant_size(raw), "bbox": bbox, "height": height})
                pages.append(blocks)
        finally:
            doc.close()
        return pages

    @staticmethod
    def _line_texts(block: dict[str, Any]) -> list[str]:
        """Non-empty line strings of a pymupdf text block."""
        lines: list[str] = []
        for line in block.get("lines") or []:
            text = "".join(str(span.get("text", "")) for span in line.get("spans") or [])
            text = clean_text(text)
            if text:
                lines.append(text)
        return lines

    @staticmethod
    def _dominant_size(block: dict[str, Any]) -> float:
        """Font size carrying the most characters in the block (0.0 when none)."""
        sizes: Counter[float] = Counter()
        for line in block.get("lines") or []:
            for span in line.get("spans") or []:
                try:
                    size = round(float(span.get("size") or 0.0), BODY_SIZE_PRECISION)
                except (TypeError, ValueError):
                    continue
                n_chars = len(str(span.get("text", "")).strip())
                if size > 0 and n_chars:
                    sizes[size] += n_chars
        if not sizes:
            return 0.0
        top = max(sizes.values())
        # Largest size wins ties, so a heading-only block reports its own size.
        return max(size for size, count in sizes.items() if count == top)

    # -- per-page filtering ------------------------------------------------

    def _clean_pages(self, pages: list[list[dict[str, Any]]]) -> list[list[dict[str, Any]]]:
        """Normalise + filter every page (folios, chrome) and sort reading order."""
        for blocks in pages:
            for block in blocks:
                block["key"] = _position_key(block.get("bbox") or (0.0, 0.0))
                block["chrome"] = _chrome_key(str(block.get("text", "")))
        chrome = self._chrome_keys(pages)
        return [self._clean_page(blocks, chrome) for blocks in pages]

    @staticmethod
    def _chrome_keys(pages: list[list[dict[str, Any]]]) -> set[tuple[Any, ...]]:
        """(text, position) pairs that repeat on >= 50 % of the page edges."""
        n_pages = len(pages)
        if n_pages < 3:
            return set()
        seen: Counter[tuple[Any, ...]] = Counter()
        for blocks in pages:
            for block in blocks:
                if Extractor._in_edge_zone(block) and block["chrome"]:
                    seen[(block["chrome"], block["key"])] += 1
        threshold = max(2, REPEAT_PAGE_RATIO * n_pages)
        return {pair for pair, hits in seen.items() if hits >= threshold}

    @staticmethod
    def _in_edge_zone(block: dict[str, Any]) -> bool:
        """True when a block sits in the top or bottom band of its page."""
        bbox = block.get("bbox") or (0.0, 0.0, 0.0, 0.0)
        height = float(block.get("height") or 0.0) or float(bbox[3])
        if height <= 0:
            return False
        zone = height * EDGE_ZONE_RATIO
        return float(bbox[1]) <= zone or float(bbox[3]) >= height - zone

    def _clean_page(self, blocks: list[dict[str, Any]], chrome: set[tuple[Any, ...]]) -> list[dict[str, Any]]:
        """Drop noise, folios and repeated headers/footers; sort reading order."""
        kept: list[dict[str, Any]] = []
        for block in blocks:
            text = clean_text(str(block.get("text", "")))
            if len(text) < MIN_BLOCK_CHARS or is_page_number(text):
                continue
            if (block["chrome"], block["key"]) in chrome:
                continue
            block["text"] = text
            kept.append(block)
        # top-to-bottom first, then left-to-right for columnised pages
        return sorted(kept, key=lambda b: (round(b["key"][1] / 4.0), b["key"][0]))

    # -- chapter detection -------------------------------------------------

    def _find_headings(self, pages: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
        """Headings in reading order: ``{"title", "page"}`` (``page`` is 1-based)."""
        body_size = self._body_size(pages)
        headings: list[dict[str, Any]] = []
        for page_no, blocks in enumerate(pages):
            for block in blocks:
                if self._is_heading(block, body_size):
                    title = clean_text(str(block.get("text", "")))
                    if headings and headings[-1]["title"] == title:
                        continue  # never split a chapter on a repeated title
                    headings.append({"title": title, "page": page_no + 1})
        return headings

    @staticmethod
    def _body_size(pages: list[list[dict[str, Any]]]) -> float:
        """Modal font size weighted by characters — the "body" size."""
        sizes: Counter[float] = Counter()
        for blocks in pages:
            for block in blocks:
                try:
                    size = round(float(block.get("size") or 0.0), BODY_SIZE_PRECISION)
                except (TypeError, ValueError):
                    continue
                n_chars = len(str(block.get("text", "")))
                if size > 0 and n_chars:
                    sizes[size] += n_chars
        if not sizes:
            return 0.0
        top = max(sizes.values())
        # Ties go to the smallest size (a page of huge titles alone has no body).
        return min(size for size, count in sizes.items() if count == top)

    def _is_heading(self, block: dict[str, Any], body_size: float) -> bool:
        text = clean_text(str(block.get("text", "")))
        if not text or len(text) > self.max_heading_chars or is_page_number(text):
            return False
        size = float(block.get("size") or 0.0)
        if not (body_size <= 0 or size >= body_size + self.size_delta):
            return False
        # A short oversized line that ends a sentence is a caption, not a chapter.
        return not ends_sentence(text)

    # -- assembly ----------------------------------------------------------

    def _chapters_from_headings(self, headings: list[dict[str, Any]], pages: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
        """One chapter per heading, up to the page before the next heading."""
        first_page = int(headings[0]["page"])
        chapters: list[dict[str, Any]] = []
        if first_page > 1:  # keep front matter instead of silently dropping it
            chapters.append({"title": "", "start_page": 1, "blocks": self._collect(pages, 1, first_page - 1)})
        for i, heading in enumerate(headings):
            start = int(heading["page"])
            end = int(headings[i + 1]["page"]) - 1 if i + 1 < len(headings) else None
            chapters.append({"title": str(heading["title"]), "start_page": start, "blocks": self._collect(pages, start, end)})
        return chapters

    def _chapters_from_pages(self, pages: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
        """Fallback: one chapter per ``fallback_pages`` pages."""
        per_chapter = max(1, self.fallback_pages)
        n_pages = len(pages)
        chapters: list[dict[str, Any]] = []
        for start in range(0, n_pages, per_chapter):
            end = min(start + per_chapter - 1, n_pages - 1)
            chapters.append({"title": self._fallback_title(start + 1, end + 1), "start_page": start + 1, "blocks": self._collect(pages, start + 1, end + 1)})
        return chapters

    @staticmethod
    def _collect(pages: list[list[dict[str, Any]]], start_page: int, end_page: int | None) -> list[str]:
        """Block texts between two 1-based pages (inclusive)."""
        first = max(1, int(start_page)) - 1
        last = len(pages) if end_page is None else min(int(end_page), len(pages))
        blocks: list[str] = []
        for page_no in range(first, max(first, last)):
            blocks.extend(str(b["text"]) for b in pages[page_no])
        return blocks

    @staticmethod
    def _fallback_title(start_page: int, end_page: int) -> str:
        if start_page == end_page:
            return f"Page {start_page}"
        return f"Pages {start_page}\u2013{end_page}"

    def _finalise(self, chapters: list[dict[str, Any]], pages: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
        """Guarantee >= 1 chapter with sane keys/types."""
        out: list[dict[str, Any]] = []
        for chapter in chapters or []:
            blocks = [str(b) for b in chapter.get("blocks") or [] if clean_text(str(b))]
            out.append(
                {
                    "title": clean_text(str(chapter.get("title", ""))) or self._fallback_title(1, max(1, len(pages))),
                    "start_page": int(chapter.get("start_page") or 1),
                    "blocks": blocks,
                }
            )
        if out:
            return out
        return [{"title": self._fallback_title(1, max(1, len(pages))), "start_page": 1, "blocks": []}]


# --- other formats ---------------------------------------------------------

#: input formats ``extract()`` dispatches on (by file suffix)
SUPPORTED_EXTS = (".pdf", ".epub", ".txt", ".md")


class EpubExtractor(Extractor):
    """EPUB through pymupdf (it paginates reflowable books like any other document).

    Chapters follow the book's table of contents when it has at least two
    top-level entries; otherwise the PDF heading heuristic runs on the pages.
    """

    def extract(self, path) -> list[dict[str, Any]]:
        pages = self._clean_pages(self._load(path))
        toc = self._toc_headings(path, len(pages))
        if toc:
            chapters = self._chapters_from_headings(toc, pages)
        else:
            headings = self._find_headings(pages)
            chapters = self._chapters_from_headings(headings, pages) if headings else self._chapters_from_pages(pages)
        return self._finalise(chapters, pages)

    @staticmethod
    def _toc_headings(path, n_pages: int) -> list[dict[str, Any]]:
        import pymupdf  # lazy, like _load

        doc = pymupdf.open(str(path))
        try:
            entries = doc.get_toc() or []
        finally:
            doc.close()
        top = [e for e in entries if int(e[0]) == 1]
        if len(top) < 2:
            return []
        headings: list[dict[str, Any]] = []
        for _level, title, page in top:
            page = min(max(int(page), 1), max(n_pages, 1))
            if headings and page <= headings[-1]["page"]:
                continue  # two entries on one page cannot split it
            headings.append({"title": clean_text(str(title)), "page": page})
        return headings if len(headings) >= 2 else []


_MD_HEADING_RE = re.compile(r"^#{1,2}\s+(.+?)\s*#*\s*$")
_CHAPTER_LINE_RE = re.compile(r"^(chapter|cap[ií]tulo)\s+\S+", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MD_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_MD_HEADING_ANY_RE = re.compile(r"^\s*#{1,6}\s+")
PART_WORDS = 5000


def _strip_markdown(line: str) -> str:
    line = _MD_LINK_RE.sub(r"\1", line)
    line = _MD_LIST_RE.sub("", line)
    line = _MD_HEADING_ANY_RE.sub("", line)
    for token in ("**", "__", "`"):
        line = line.replace(token, "")
    return line


class TextExtractor(Extractor):
    """Plain text and Markdown: chapters at ``#``/``##`` or ``Chapter N`` lines."""

    part_words = PART_WORDS

    def extract(self, path) -> list[dict[str, Any]]:
        with open(str(path), "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read().replace("\r\n", "\n").replace("\r", "\n")
        chapters: list[dict[str, Any]] = []
        title = ""
        have_heading = False
        paragraph: list[str] = []
        blocks: list[str] = []

        def flush_paragraph() -> None:
            text = clean_text(" ".join(paragraph))
            paragraph.clear()
            if text:
                blocks.append(text)

        def close_chapter() -> None:
            flush_paragraph()
            if blocks or have_heading:
                chapters.append({"title": title, "start_page": 1, "blocks": list(blocks)})
            blocks.clear()

        for line in raw.split("\n"):
            stripped = line.strip()
            match = _MD_HEADING_RE.match(stripped)
            if match or _CHAPTER_LINE_RE.match(stripped):
                close_chapter()
                title = clean_text(_strip_markdown(match.group(1) if match else stripped))
                have_heading = True
                continue
            if not stripped:
                flush_paragraph()
                continue
            paragraph.append(_strip_markdown(stripped))
        close_chapter()

        if not any(c["title"] for c in chapters):
            chapters = self._split_into_parts([b for c in chapters for b in c["blocks"]])
        else:
            for chapter in chapters:
                chapter["title"] = chapter["title"] or "Introduction"
        return chapters or [{"title": "Part 1", "start_page": 1, "blocks": []}]

    def _split_into_parts(self, blocks: list[str]) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        current: list[str] = []
        words = 0
        for block in blocks:
            current.append(block)
            words += len(block.split())
            if words >= self.part_words:
                parts.append({"title": f"Part {len(parts) + 1}", "start_page": 1, "blocks": current})
                current, words = [], 0
        if current:
            parts.append({"title": f"Part {len(parts) + 1}", "start_page": 1, "blocks": current})
        return parts


# --- module-level helpers --------------------------------------------------


def extract(path) -> list[dict[str, Any]]:
    """Extract ``path`` into chapters, choosing the extractor by file suffix."""
    suffix = os.path.splitext(str(path))[1].lower()
    if suffix == ".epub":
        return EpubExtractor().extract(path)
    if suffix in (".txt", ".md"):
        return TextExtractor().extract(path)
    return Extractor().extract(path)


def chapter_word_counts(chapters: Iterable[dict[str, Any]]) -> list[int]:
    """Words per chapter (whitespace tokenisation, as the aligner does)."""
    return [len(clean_text(" ".join(str(b) for b in chapter.get("blocks") or [])).split()) for chapter in chapters or []]


def total_word_count(chapters: Iterable[dict[str, Any]]) -> int:
    """Sum of :func:`chapter_word_counts`."""
    return sum(chapter_word_counts(chapters))
